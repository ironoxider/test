"""Turn email to the help desk mailbox into tickets, and send replies from it.

Every few minutes (and on "Check now") new messages in the mailbox's inbox are read:
- a reply to a ticket's email (same Gmail thread, a reply to one of our messages, or
  "[Ticket #12]" in the subject of older emails) is added to that ticket, reopening it if needed;
- anything else from an allowed address becomes a new ticket, with asset tags and a room
  mentioned in it linked automatically, and an automatic "we got it" reply if that's on.
Processed messages get the Gmail label "Help Desk/Imported" (or "Help Desk/Skipped" for
auto-replies and outside senders) and stay in the mailbox.
"""

import email
import email.policy
import html.parser
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid, parseaddr, parsedate_to_datetime

from flask import current_app

import alerts
import app as core
import attachments as filestore
import emailformat
import sensors
import app_settings
import gmail_api

IMPORTED_LABEL = "Help Desk/Imported"
SKIPPED_LABEL = "Help Desk/Skipped"
TICKET_TAG_RE = re.compile(r"\[Ticket #(\d+)\]", re.I)
# The IT team's emails: "[Help Desk] New ticket #12: …", "… Reply sent on ticket #12: …", "… Closed ticket #12: …"
# Only the team emails' own wording, since requesters see "[Help Desk]" too ("Printer #3 jammed").
TEAM_TAG_RE = re.compile(r"\[Help Desk\] (?:New ticket|Reply on ticket|Reply sent on ticket|Closed ticket) #(\d+)\b",
                         re.I)
MAX_BODY = 20000
DEFAULTS = {"mail_enabled": False, "mail_interval": 2, "mail_auto_reply": True,
            "mail_allowed_domain": "thehudsonschool.org", "mail_from_name": "IT Help Desk",
            # The IT team: who hears about new tickets and replies, and gets the daily digest.
            "mail_team": "", "notify_new": True, "notify_replies": True,
            "digest_enabled": False, "digest_time": "07:30", "digest_weekdays": True,
            # Who gets only the digest (e.g. a supervisor), and what it includes besides open tickets.
            "digest_extra": "", "digest_week": True, "digest_todos": True,
            "mail_link_base": "", "mail_ack_template": "",
            # The email a requester gets when their ticket is closed (blank template = the standard one).
            "mail_close_notify": True, "mail_close_template": "",
            # An IT team member's email reply on a ticket: "requester" (sent on to them) or "note" (internal).
            "team_reply_mode": "requester",
            # Tell the rest of the team when someone in IT replies to a requester, and when a ticket is closed.
            "notify_sent": True, "notify_closed": True}

_check_lock = threading.Lock()


def _hd():
    import helpdesk  # imported late: helpdesk imports this module too
    return helpdesk


# ---------------------------------------------------------------- settings & status


def config():
    data = app_settings.load(current_app.config["SETTINGS_PATH"])
    return {k: data.get(k, v) for k, v in DEFAULTS.items()} | {
        "mailbox": data.get("mail_mailbox"),
        "last_check": data.get("mail_last_check"), "last_error": data.get("mail_last_error"),
        "last_result": data.get("mail_last_result"), "last_digest": data.get("last_digest")}


def team_addresses(cfg):
    return list(dict.fromkeys(a.lower() for a in re.findall(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+",
                                                             cfg.get("mail_team") or "")))


def link_base(cfg=None):
    """The start of links in emails, e.g. http://192.168.1.20:5000 (this computer on the network)."""
    cfg = cfg or config()
    if cfg.get("mail_link_base"):
        return cfg["mail_link_base"].rstrip("/")
    port = current_app.config.get("LISTEN_PORT") or 5000
    addresses = app_settings.lan_addresses()
    return f"http://{addresses[0] if addresses else '127.0.0.1'}:{port}"


def ticket_url(ticket_id, cfg=None):
    return f"{link_base(cfg)}/helpdesk/{ticket_id}"


def data_dir():
    return os.path.dirname(os.path.abspath(current_app.config["DATABASE"]))


def connected():
    return bool(gmail_api.load_secrets(data_dir()).get("refresh_token"))


def get_client():
    """The Gmail client for the help desk mailbox (replaced in tests)."""
    return gmail_api.GmailClient.from_secrets(gmail_api.load_secrets(data_dir()))


def record_status(error=None, result=None):
    changes = {"mail_last_check": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
               "mail_last_error": error}
    if result is not None:
        changes["mail_last_result"] = result
    app_settings.update(current_app.config["SETTINGS_PATH"], **changes)


# ---------------------------------------------------------------- reading an email


class _TextFromHtml(html.parser.HTMLParser):
    BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "blockquote"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self.skip += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(markup):
    parser = _TextFromHtml()
    parser.feed(markup)
    return "".join(parser.parts)


def strip_quoted(text):
    """Drop the quoted earlier conversation from a reply ("On … wrote:" and below)."""
    patterns = [
        r"\n\s*On [^\n]{0,200}?(\n[^\n]{0,200}?)?wrote:\s*\n",       # Gmail, Apple Mail (may wrap)
        r"\n\s*-{2,}\s*Original Message\s*-{2,}",                   # Outlook
        r"\n\s*From: [^\n]+\n\s*Sent: ",                            # Outlook
        r"\n\s*-{2,}\s*Forwarded message\s*-{2,}",
    ]
    cut = len(text)
    for pattern in patterns[:3]:
        m = re.search(pattern, "\n" + text, re.I)
        if m:
            cut = min(cut, max(0, m.start() - 1))
    text = text[:cut]
    lines = text.rstrip().split("\n")
    while lines and lines[-1].lstrip().startswith(">"):
        lines.pop()
    return "\n".join(lines).strip()


def clean_body(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_BODY]


def sent_time(msg):
    """When the email says it was sent, as a stored UTC timestamp; None if it can't be read.

    A time in the future (a sender's clock running fast) counts as now.
    """
    try:
        when = parsedate_to_datetime(str(msg.get("Date", "")))
    except (TypeError, ValueError, IndexError):
        return None
    if when is None or when.year < 2000:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = min(when.astimezone(timezone.utc), datetime.now(timezone.utc))
    return when.strftime("%Y-%m-%d %H:%M:%S")


def parse_message(raw):
    """The parts of an email the help desk uses."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, address = parseaddr(str(msg.get("From", "")))
    plain = html_body = None
    attachments, files = [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        found = filestore.from_part(part, len(files) + 1)
        if found:
            files.append(found)
            attachments.append(found["name"])
            continue
        if part.get_content_maintype() == "image":
            continue  # a tiny picture, e.g. a logo in someone's signature
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            continue
        if ctype == "text/plain" and plain is None and isinstance(content, str):
            plain = content
        elif ctype == "text/html" and html_body is None and isinstance(content, str):
            html_body = content
    body = plain if plain is not None else html_to_text(html_body or "")
    refs = " ".join(str(msg.get(h, "")) for h in ("In-Reply-To", "References"))
    subject = " ".join(str(msg.get("Subject", "")).split()) or "(no subject)"
    # Marked important in the mail app, or "urgent"/"ASAP"/"emergency" in the subject.
    important = str(msg.get("X-Priority", "")).strip()[:1] in ("1", "2") \
        or str(msg.get("Importance", "")).lower() == "high" \
        or str(msg.get("Priority", "")).lower() == "urgent" \
        or bool(re.search(r"\b(urgent|asap|emergency)\b", subject, re.I))
    auto = str(msg.get("Auto-Submitted", "no")).lower() not in ("", "no") \
        or str(msg.get("Precedence", "")).lower() in ("bulk", "junk", "auto_reply", "list") \
        or bool(msg.get("X-Autoreply") or msg.get("X-Autorespond")) \
        or bool(re.match(r"(mailer-daemon|postmaster|no-?reply|do-?not-?reply)@", address, re.I))
    return {
        "from_name": name.strip() or None,
        "from_email": address.strip().lower() or None,
        "to": [a.lower() for _, a in getaddresses([str(msg.get("To", "")), str(msg.get("Cc", ""))]) if a],
        "subject": subject,
        "important": important,
        "message_id": str(msg.get("Message-ID", "")).strip() or None,
        "references": re.findall(r"<[^<>\s]+>", refs),
        "body": clean_body(strip_quoted(clean_body(body))),
        "attachments": attachments,  # names
        "files": files,              # {"name", "type", "data"} to keep on the ticket
        "automatic": auto,
        "sent_at": sent_time(msg),
        # Gmail's checks of who really sent it (for alerts from monitoring services, see sensors.py).
        "auth": " ".join(str(h) for name in ("Authentication-Results", "ARC-Authentication-Results")
                         for h in (msg.get_all(name) or [])),
    }


# ---------------------------------------------------------------- processing


def find_ticket(db, parsed, thread_id):
    """The ticket an incoming email belongs to, if any."""
    for pattern in (TICKET_TAG_RE, TEAM_TAG_RE):
        m = pattern.search(parsed["subject"])
        if m:
            row = db.execute("SELECT * FROM tickets WHERE id = ?", (int(m.group(1)),)).fetchone()
            if row:
                return row
    if thread_id:
        row = db.execute("SELECT * FROM tickets WHERE gmail_thread_id = ?", (thread_id,)).fetchone()
        if row:
            return row
        # A conversation one of our emails started (e.g. a team notification, which is its own thread).
        row = db.execute("SELECT t.* FROM ticket_messages m JOIN tickets t ON t.id = m.ticket_id"
                         " WHERE m.gmail_thread_id = ? ORDER BY m.id DESC LIMIT 1", (thread_id,)).fetchone()
        if row:
            return row
    for ref in parsed["references"]:
        row = db.execute("SELECT t.* FROM ticket_messages m JOIN tickets t ON t.id = m.ticket_id "
                         "WHERE m.message_id = ?", (ref,)).fetchone()
        if row:
            return row
    return None


def body_with_attachments(parsed):
    """The message text (the files are kept with it and shown on the ticket)."""
    return parsed["body"] or ("(no text; see the attached files)" if parsed.get("files") else "(no text)")


def keep_files(db, ticket_id, message_row_id, parsed):
    """Save an email's files with the ticket message; note any too big to keep."""
    too_big = filestore.save(db, ticket_id, message_row_id, parsed.get("files"))
    if too_big:
        _hd().add_message(db, ticket_id, "event", "Too big to keep here (still in Gmail): " + ", ".join(too_big) + ".")


def skip_reason(parsed, cfg, mailbox):
    sender = parsed["from_email"] or ""
    if not sender:
        return "no sender address"
    if sender == (mailbox or "").lower():
        return "sent by the help desk itself"
    if parsed["automatic"]:
        return "automatic message (auto-reply, bounce or mailing list)"
    domain = (cfg["mail_allowed_domain"] or "").strip().lower().lstrip("@")
    if domain and not sender.endswith("@" + domain):
        return f"not from an @{domain} address"
    return None


def process_mailbox(client, db, cfg, mailbox):
    """Import new mail. Returns counts of what happened."""
    imported = client.label_id(IMPORTED_LABEL)
    skipped_label = client.label_id(SKIPPED_LABEL)
    counts = {"new": 0, "replies": 0, "skipped": 0, "notes": 0}
    query = f'in:inbox -label:"{IMPORTED_LABEL}" -label:"{SKIPPED_LABEL}"'
    for gmail_id in client.list_ids(query):
        db.execute("INSERT OR IGNORE INTO mail_seen (gmail_id) VALUES (?)", (gmail_id,))
        if db.execute("SELECT 1 FROM ticket_messages WHERE gmail_id = ?", (gmail_id,)).fetchone():
            client.add_label(gmail_id, imported)  # imported before, label didn't stick
            continue
        raw, thread_id = client.get_raw(gmail_id)
        parsed = parse_message(raw)
        if sensors.is_frigga(parsed):
            # An alarm from a Frigga temperature sensor: the systems monitor, not a ticket.
            if sensors.verified(parsed):
                sensors.handle(db, parsed)
                counts["sensors"] = counts.get("sensors", 0) + 1
                db.commit()
                client.add_label(gmail_id, imported)
            else:
                client.add_label(gmail_id, skipped_label)
                counts["skipped"] += 1
            continue
        ticket = find_ticket(db, parsed, thread_id)
        reason = skip_reason(parsed, cfg, mailbox)
        if reason and not (ticket and parsed["from_email"] and not parsed["automatic"]
                           and parsed["from_email"] != (mailbox or "").lower()):
            client.add_label(gmail_id, skipped_label)
            counts["skipped"] += 1
            continue
        team = team_addresses(cfg)
        if not ticket and DIGEST_RE.search(parsed["subject"]):
            # A reply to the daily digest (e.g. from a supervisor): not a help desk request.
            client.add_label(gmail_id, skipped_label)
            counts["skipped"] += 1
            continue
        if not ticket and parsed["from_email"] in team and TEAM_TAG_RE.search(parsed["subject"]):
            # A team member answering a help desk email whose ticket is gone: not a new ticket.
            client.add_label(gmail_id, skipped_label)
            counts["skipped"] += 1
            continue
        if ticket and parsed["from_email"] in team and parsed["from_email"] != (ticket["requester_email"] or "").lower():
            # An IT team member replying (usually to a notification): sent on to the requester, or a note.
            what = team_email(client, db, ticket, parsed, gmail_id, cfg, mailbox)
            counts["notes" if what == "note" else "team"] = counts.get("notes" if what == "note" else "team", 0) + 1
        elif ticket:
            add_incoming(db, ticket, parsed, gmail_id)
            counts["replies"] += 1
            db.commit()
            if cfg["notify_replies"]:
                notify_team(client, db, ticket["id"], "reply", cfg, mailbox, parsed)
        else:
            ticket_id = create_from_email(db, parsed, gmail_id, thread_id)
            counts["new"] += 1
            db.commit()
            if cfg["mail_auto_reply"]:
                try:
                    send_acknowledgement(client, db, ticket_id, parsed, cfg, mailbox)
                except gmail_api.GmailError as e:
                    _hd().add_message(db, ticket_id, "event", f"The automatic reply couldn't be sent: {e}")
            if cfg["notify_new"]:
                notify_team(client, db, ticket_id, "new", cfg, mailbox, parsed)
        db.commit()
        client.add_label(gmail_id, imported)
    db.commit()
    counts["elsewhere"] = imported_elsewhere(client, db)
    return counts


def imported_elsewhere(client, db):
    """How many recent emails in the mailbox were imported by a different copy of Device Inventory.

    Each copy labels what it imports, and this copy remembers what it took (mail_seen). Mail it
    never took but that's labelled "Imported" was taken by another copy: that copy makes its own
    tickets and sends its own replies, and this one never sees them.
    """
    path = current_app.config["SETTINGS_PATH"]
    since = app_settings.load(path).get("mail_seen_since")
    if not since:
        app_settings.update(path, mail_seen_since=int(time.time()))  # only mail from now on counts
        return 0
    try:
        # The last day only, so the warning clears once the other copy is stopped.
        after = max(int(since), int(time.time()) - 86400)
        ids = client.list_ids(f'label:"{IMPORTED_LABEL}" after:{after}', 25)
    except gmail_api.GmailError:
        return 0
    return sum(1 for i in ids if not db.execute("SELECT 1 FROM mail_seen WHERE gmail_id = ?", (i,)).fetchone())


COMMAND_RE = re.compile(r"(?<![\w#&/])#(close|closed|waiting|wait|open|reopen|note|internal|reply)\b", re.I)
COMMANDS = {"close": "close", "closed": "close", "waiting": "waiting", "wait": "waiting", "open": "open",
            "reopen": "open", "note": "note", "internal": "note", "reply": "reply"}


def email_commands(text):
    """#close, #waiting, #open, #note and #reply in a team member's email: (the text without them, commands)."""
    found = {COMMANDS[m.group(1).lower()] for m in COMMAND_RE.finditer(text or "")}
    rest = COMMAND_RE.sub("", text or "")
    rest = "\n".join(line.rstrip() for line in rest.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", rest).strip(), found


def team_email(client, db, ticket, parsed, gmail_id, cfg, mailbox):
    """An IT team member emailed about a ticket (usually a reply to a notification).

    By default what they wrote goes on to the requester as a reply from the help desk; #note keeps
    it internal (or the other way round with "Team replies" set to notes, and #reply). #close,
    #waiting and #open change the status; closing sends the closing email unless a reply just went out.
    Returns "note", "reply" or "status".
    """
    hd = _hd()
    text, commands = email_commands(parsed["body"])
    files = parsed.get("files") or []
    if not text and files:  # only a file (a photo, a form): that's the reply
        text = "See the attached file." if len(files) == 1 else "See the attached files."
    who = parsed["from_name"] or parsed["from_email"]
    internal = "note" in commands or (cfg.get("team_reply_mode") == "note" and "reply" not in commands)
    outcome, replied = "status", False
    record = [gmail_id]  # this email's Gmail id goes on exactly one row, so it's only imported once

    def event(body):
        db.execute("INSERT INTO ticket_messages (ticket_id, kind, body, gmail_id) VALUES (?, 'event', ?, ?)",
                   (ticket["id"], body, record.pop() if record else None))

    if text and internal:
        add_team_note(db, ticket, dict(parsed, body=text), gmail_id)
        record.clear()
        outcome = "note"
    elif text and (ticket["requester_email"] or "").lower() in parsed["to"]:
        # They wrote to the requester directly (reply all): just keep a copy.
        cur = db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id,"
                         " gmail_id, created_at) VALUES (?, 'reply', ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
                         (ticket["id"], who, parsed["from_email"], text, parsed["message_id"], gmail_id,
                          parsed["sent_at"]))
        keep_files(db, ticket["id"], cur.lastrowid, parsed)
        record.clear()
        outcome, replied = "reply", True
    elif text:
        try:
            left_off = send_on_ticket(client, db, ticket["id"], text, cfg, mailbox, "reply", who, signer=who,
                                      files=parsed.get("files"))
            event(f"{who} replied by email; sent on to {ticket['requester_email']}.")
            if left_off:
                event("Too big to send on by email (they're on the ticket): " + ", ".join(left_off) + ".")
            outcome, replied = "reply", True
        except gmail_api.GmailError as e:
            add_team_note(db, ticket, dict(parsed, body=text), gmail_id)
            record.clear()
            hd.add_message(db, ticket["id"], "event",
                           f"{who}'s email reply couldn't be sent to the requester ({e}); it's kept as a note.")
            outcome = "note"
    reply_text = text if replied else None
    new_status = next((s for c, s in (("close", "Closed"), ("waiting", "Waiting"), ("open", "Open"))
                       if c in commands), None)
    if new_status is None and replied and ticket["status"] == "New":
        new_status = "Open"
    if new_status and new_status != ticket["status"]:
        db.execute("UPDATE tickets SET status = ?, closed_at = " +
                   ("datetime('now')" if new_status == "Closed" else "NULL") + " WHERE id = ?",
                   (new_status, ticket["id"]))
        event(f"Status: {ticket['status']} → {new_status} (by email from {who})")
        if new_status == "Closed":
            emailed = False if replied else hd.closing_email(db, ticket["id"], client=client)
            team_heads_up(db, ticket["id"], "closed", who, parsed["from_email"],
                          hd.closing_summary(db, ticket["id"], emailed, reply=reply_text), client, parsed["to"])
            reply_text = None  # the closing notice includes it
    if reply_text:
        team_heads_up(db, ticket["id"], "sent", who, parsed["from_email"], emailformat.to_text(reply_text),
                      client, parsed["to"])
    if record:  # only commands, nothing changed
        event(f"{who} emailed " + (" ".join("#" + c for c in sorted(commands)) or "about this ticket") + ".")
    db.execute("UPDATE tickets SET updated_at = datetime('now') WHERE id = ?", (ticket["id"],))
    return outcome


def add_team_note(db, ticket, parsed, gmail_id):
    cur = db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id, gmail_id,"
               " created_at) VALUES (?, 'note', ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
               (ticket["id"], parsed["from_name"] or parsed["from_email"], parsed["from_email"],
                body_with_attachments(parsed), parsed["message_id"], gmail_id, parsed["sent_at"]))
    keep_files(db, ticket["id"], cur.lastrowid, parsed)
    db.execute("UPDATE tickets SET updated_at = datetime('now') WHERE id = ?", (ticket["id"],))


def add_incoming(db, ticket, parsed, gmail_id):
    hd = _hd()
    cur = db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id, gmail_id,"
               " created_at) VALUES (?, 'incoming', ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
               (ticket["id"], parsed["from_name"] or parsed["from_email"], parsed["from_email"],
                body_with_attachments(parsed), parsed["message_id"], gmail_id, parsed["sent_at"]))
    keep_files(db, ticket["id"], cur.lastrowid, parsed)
    db.execute("UPDATE tickets SET updated_at = datetime('now'), unread = 1 WHERE id = ?", (ticket["id"],))
    if ticket["status"] in ("Closed", "Waiting"):
        db.execute("UPDATE tickets SET status = 'Open', closed_at = NULL WHERE id = ?", (ticket["id"],))
        hd.add_message(db, ticket["id"], "event", f"Status: {ticket['status']} → Open (the requester replied)")
    hd.auto_link(db, ticket["id"], parsed["body"], "a reply")
    alerts.raise_alert(db, ticket["id"], "reply")


def pickup_delay(sent_at):
    """A sentence saying when the email was sent, if it was picked up 10+ minutes later."""
    when = core.parse_utc(sent_at)
    if when is None or (datetime.now(timezone.utc) - when).total_seconds() < 600:
        return ""
    return (f" The email was sent {core.local_time(sent_at)} and picked up "
            f"{core.time_ago(sent_at).replace(' ago', '')} later (Device Inventory wasn't checking mail).")


def create_from_email(db, parsed, gmail_id, thread_id):
    hd = _hd()
    subject = re.sub(r"\[Help Desk\]\s*", "", TICKET_TAG_RE.sub("", parsed["subject"]), flags=re.I).strip() or "(no subject)"
    cur = db.execute(
        "INSERT INTO tickets (subject, requester_name, requester_email, status, priority, source, gmail_thread_id,"
        " unread, created_at) VALUES (?, ?, ?, 'New', ?, 'email', ?, 1, COALESCE(?, datetime('now')))",
        (subject, parsed["from_name"], parsed["from_email"], "High" if parsed.get("important") else "Normal",
         thread_id, parsed["sent_at"]))
    ticket_id = cur.lastrowid
    cur = db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id, gmail_id,"
               " created_at) VALUES (?, 'description', ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))",
               (ticket_id, parsed["from_name"] or parsed["from_email"], parsed["from_email"],
                body_with_attachments(parsed), parsed["message_id"], gmail_id, parsed["sent_at"]))
    keep_files(db, ticket_id, cur.lastrowid, parsed)
    hd.add_message(db, ticket_id, "event", "Ticket created from an email." + pickup_delay(parsed["sent_at"]))
    # Link the devices (asset tags or serial numbers) and room the email mentions.
    hd.auto_link(db, ticket_id, f"{subject}\n{parsed['body']}", "the email")
    if parsed.get("important"):
        hd.add_message(db, ticket_id, "event", "Priority: High (the email was marked urgent or important)")
    alerts.raise_alert(db, ticket_id, "new", *(["urgent"] if parsed.get("important") else []))
    return ticket_id


# ---------------------------------------------------------------- sending


def build_email(cfg, mailbox, ticket, to, body, in_reply_to=None, references=(), html=None):
    msg = EmailMessage()
    msg["From"] = f'{cfg["mail_from_name"]} <{mailbox}>' if cfg["mail_from_name"] else mailbox
    msg["To"] = to
    # A reply in the requester's own conversation; replies are matched by conversation and headers,
    # so the requester doesn't need (or see) the ticket number.
    msg["Subject"] = requester_subject(ticket["subject"])
    msg["Message-ID"] = make_msgid(domain=mailbox.split("@")[-1])
    msg["X-Device-Inventory"] = sender_tag()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = " ".join(list(references) + [in_reply_to])
    msg.set_content(body)
    if html:
        emailformat.add_html(msg, html)
    return msg


def sent_message_id(client, gmail_id, ours):
    """The Message-ID an email we sent really has: Gmail replaces ours with its own, and replies
    refer to Gmail's. Falls back to ours if Gmail can't be asked."""
    try:
        return client.header(gmail_id, "Message-ID") or ours
    except (gmail_api.GmailError, AttributeError):
        return ours


def sender_tag():
    """Which copy sent an email (Gmail: ⋮ → Show original), e.g. "2.9.2 on IT-VM"."""
    import socket
    return f"{app_settings.APP_VERSION} on {socket.gethostname() or 'this computer'}"


def requester_subject(subject):
    """ "Re: [Help Desk] Projector in W401 won't turn on": marked as the help desk, no ticket number."""
    base = re.sub(r"^\s*(?:(?:re|aw|sv|fwd?)\s*:\s*|\[help desk\]\s*)+", "", subject or "", flags=re.I).strip()
    return f"Re: [Help Desk] {base or 'Your request'}"


def thread_headers(db, ticket_id):
    """In-Reply-To and References for the next email on a ticket, so mail apps thread it."""
    ids = [r["message_id"] for r in db.execute(
        "SELECT message_id FROM ticket_messages WHERE ticket_id = ? AND message_id IS NOT NULL"
        " AND kind NOT IN ('notify', 'note') ORDER BY id",  # the requester's conversation only
        (ticket_id,))]
    return (ids[-1] if ids else None), ids[:-1][-10:]


def send_on_ticket(client, db, ticket_id, body, cfg, mailbox, kind, author=None, signer=None, files=None):
    """Email `body` (with simple formatting) and the signature to the ticket's requester; record it.

    `signer` is the name in the signature (whoever is replying); automatic emails have none.
    """
    hd = _hd()
    ticket = hd.get_ticket(db, ticket_id)
    if not ticket["requester_email"]:
        raise gmail_api.GmailError("This ticket has no requester email address to reply to.")
    text, markup = emailformat.compose(body, cfg, signer)
    in_reply_to, references = thread_headers(db, ticket_id)
    msg = build_email(cfg, mailbox, ticket, ticket["requester_email"], text, in_reply_to, references, markup)
    left_off = filestore.add_to_email(msg, files) if files else []
    gmail_id, thread_id = client.send(msg.as_bytes(), ticket["gmail_thread_id"])
    message_id = sent_message_id(client, gmail_id, msg["Message-ID"])
    # Kept as typed (formatting marks and all) plus the signature's text, as the ticket shows it.
    signature = text[len(emailformat.to_text(body)):].strip()
    stored = body.strip() + (f"\n\n{signature}" if signature else "")
    cur = db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id, gmail_id,"
                     " gmail_thread_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (ticket_id, kind, author, mailbox, stored, message_id, gmail_id, thread_id))
    if files:
        filestore.save(db, ticket_id, cur.lastrowid, files)
    if thread_id and not ticket["gmail_thread_id"]:
        db.execute("UPDATE tickets SET gmail_thread_id = ? WHERE id = ?", (thread_id, ticket_id))
    db.execute("UPDATE tickets SET updated_at = datetime('now') WHERE id = ?", (ticket_id,))
    return left_off  # files too big to attach (they're kept on the ticket)


# The automatic reply to a new ticket; editable on Help Desk → Email setup (blank there = this).
DEFAULT_ACK = ("Hi {first_name},\n\n"
               "Thanks, we've received your request about **{subject}**.\n\n"
               "To add details or photos, reply to this email.")
# The email sent when a ticket is closed; editable there too.
DEFAULT_CLOSE = ("Hi {first_name},\n\n"
                 "We've marked your request about **{subject}** as done.\n\n"
                 "If it isn't fixed, or something else comes up, just reply to this email and the ticket "
                 "will reopen.")
ACK_PLACEHOLDERS = {
    "first_name": "the requester's first name (or \"there\")", "name": "their full name",
    "email": "their email address", "subject": "the email's subject",
    "ticket": "the ticket number (only IT uses it; the standard emails leave it out)",
    "team": "the name on emails sent", "school": "The Hudson School",
    "date": "today's date", "weekday": "today's day, e.g. Friday",
    "status_link": "the link to their request's status page (when status pages are on)",
}


def ack_text(template, values, default=None):
    """Fill {placeholders} in an automatic email; anything else in braces is left as typed."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
                  (template or "").strip() or default or DEFAULT_ACK)


def ack_values(ticket_id, subject, from_name, from_email, cfg, today=None):
    today = today or datetime.now()
    first = from_name.split()[0] if (from_name or "").split() else "there"
    return {"first_name": first, "name": from_name or from_email or "there", "email": from_email or "",
            "ticket": ticket_id, "subject": subject, "team": cfg.get("mail_from_name") or "IT Help Desk",
            "school": app_settings.SCHOOL_NAME, "date": f"{today:%B} {today.day}, {today.year}",
            "weekday": f"{today:%A}"}


def send_acknowledgement(client, db, ticket_id, parsed, cfg, mailbox):
    import statuspages
    ticket = _hd().get_ticket(db, ticket_id)
    values = ack_values(ticket_id, ticket["subject"], parsed.get("from_name"), parsed.get("from_email"), cfg)
    status = statuspages.config()
    if status["status_enabled"]:
        values["status_link"] = statuspages.status_url(db, ticket_id, status)
    body = ack_text(cfg.get("mail_ack_template"), values)
    if status["status_enabled"] and status["status_in_ack"] and values["status_link"] not in body:
        body += f"\n\nYou can check on this request anytime: [see where it stands]({values['status_link']})"
    send_on_ticket(client, db, ticket_id, body, cfg, mailbox, "auto", cfg["mail_from_name"])
    db.commit()


def send_closing(client, db, ticket_id, cfg, mailbox):
    """Tell the requester their ticket is closed (the closing email)."""
    ticket = _hd().get_ticket(db, ticket_id)
    body = ack_text(cfg.get("mail_close_template"),
                    ack_values(ticket_id, ticket["subject"], ticket["requester_name"], ticket["requester_email"], cfg),
                    DEFAULT_CLOSE)
    send_on_ticket(client, db, ticket_id, body, cfg, mailbox, "closing", cfg["mail_from_name"])


# ---------------------------------------------------------------- the IT team


def build_team_email(cfg, mailbox, to, subject, text, html=None):
    msg = EmailMessage()
    msg["From"] = f'{cfg["mail_from_name"]} <{mailbox}>' if cfg["mail_from_name"] else mailbox
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=mailbox.split("@")[-1])
    msg["X-Device-Inventory"] = sender_tag()
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


TEAM_NOTICES = {  # what: (subject label, heading)
    "new": ("New ticket", "New ticket from {who}"),
    "reply": ("Reply on ticket", "{who} replied"),
    "sent": ("Reply sent on ticket", "{who} replied to {requester}"),
    "closed": ("Closed ticket", "{who} closed the ticket"),
}


def notify_team(client, db, ticket_id, what, cfg, mailbox, parsed, also_skip=()):
    """Email the IT team about a ticket: "new", a requester's "reply", IT's reply "sent" to the
    requester, or "closed". `parsed` gives who (from_name/from_email, who isn't emailed) and the body.

    Its Message-ID is kept on the ticket, so a team member's reply to it is handled (team_email).
    """
    hd = _hd()
    skip = {parsed.get("from_email") or ""} | {a.lower() for a in also_skip}
    team = [a for a in team_addresses(cfg) if a not in skip]
    if not team:
        return
    ticket = hd.get_ticket(db, ticket_id)
    devices = ", ".join(core.device_label(d) for d in hd.linked_devices(db, ticket_id))
    who = parsed.get("from_name") or parsed.get("from_email") or ("Someone in IT" if what in ("sent", "closed") else "Someone")
    label, heading = TEAM_NOTICES[what]
    heading = heading.format(who=who, requester=ticket["requester_name"] or ticket["requester_email"] or "the requester")
    details = [("Requester", f"{ticket['requester_name'] or ''} <{ticket['requester_email'] or ''}>".strip()),
               ("Location", ticket["location"]), ("Devices", devices), ("Priority", ticket["priority"]),
               ("Assigned to", ticket["assigned_to"] or "nobody yet")]
    fit, left_off = filestore.split(parsed.get("files"))
    files_note = (("\n\nAttached: " + ", ".join(f["name"] for f in fit) if fit else "")
                  + ("\nOn the ticket only (too big to attach): " + ", ".join(left_off) if left_off else ""))
    text = (f"{heading}: #{ticket_id} {ticket['subject']}\n\n{parsed.get('body') or ''}{files_note}\n\n"
            + "\n".join(f"{k}: {v}" for k, v in details if v) +
            f"\n\nOpen the ticket: {ticket_url(ticket_id, cfg)}\n\n" + (
                "Reply to this email to add an internal note (add #reply to send it to the requester)."
                if cfg.get("team_reply_mode") == "note" else
                "Reply to this email to answer the requester from the help desk (add #note to keep it internal).")
            + " #close closes the ticket; #waiting and #open set the status.")
    msg = build_team_email(cfg, mailbox, team, f"[Help Desk] {label} #{ticket_id}: {ticket['subject']}", text)
    filestore.add_to_email(msg, fit)
    try:
        gmail_id, thread_id = client.send(msg.as_bytes())
    except gmail_api.GmailError as e:
        hd.add_message(db, ticket_id, "event", f"Couldn't email the IT team: {e}")
        return
    # Kept so a team member's reply is matched to the ticket (by conversation or Message-ID).
    db.execute("INSERT INTO ticket_messages (ticket_id, kind, author, author_email, body, message_id, gmail_id,"
               " gmail_thread_id) VALUES (?, 'notify', ?, ?, ?, ?, ?, ?)",
               (ticket_id, cfg["mail_from_name"], mailbox, f"Emailed the IT team ({', '.join(team)}).",
                sent_message_id(client, gmail_id, msg["Message-ID"]), gmail_id, thread_id))


def team_heads_up(db, ticket_id, what, who=None, who_email=None, body="", client=None, also_skip=()):
    """Tell the rest of the IT team that someone replied to the requester ("sent") or closed the
    ticket ("closed"), if that's switched on. `who_email` (when known) and `also_skip` aren't emailed."""
    cfg = config()
    if not cfg.get("notify_sent" if what == "sent" else "notify_closed"):
        return
    if not team_addresses(cfg) or not cfg["mailbox"] or not connected():
        return
    notify_team(client or get_client(), db, ticket_id, what, cfg, cfg["mailbox"],
                {"from_name": who, "from_email": (who_email or "").lower(), "body": body}, also_skip)


def open_tickets_for_digest(db):
    return db.execute(
        "SELECT t.*, l.name AS location,"
        " (SELECT GROUP_CONCAT(COALESCE(d.asset_tag, d.name), ', ') FROM ticket_devices td"
        "  JOIN devices d ON d.id = td.device_id WHERE td.ticket_id = t.id) AS devices"
        " FROM tickets t LEFT JOIN locations l ON l.id = t.location_id WHERE t.status != 'Closed'"
        " ORDER BY CASE t.priority WHEN 'Urgent' THEN 0 WHEN 'High' THEN 1 WHEN 'Normal' THEN 2 ELSE 3 END,"
        " t.created_at LIMIT 200").fetchall()


DIGEST_RE = re.compile(r"\[Help Desk\] Daily digest", re.I)
CELL = 'style="padding:4px 8px;border-bottom:1px solid #ddd;vertical-align:top"'
HEAD = 'style="text-align:left;padding:4px 8px;border-bottom:2px solid #999"'


def digest_addresses(cfg):
    """Everyone who gets the digest: the IT team, then those who get only the digest (e.g. a supervisor)."""
    extra = team_addresses({"mail_team": cfg.get("digest_extra") or ""})
    return list(dict.fromkeys(team_addresses(cfg) + extra))


def week_start(now=None):
    """Monday 00:00 this week (local time), as the UTC text the database uses."""
    now = (now or datetime.now()).astimezone()
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def duration_text(hours):
    if hours is None:
        return ""
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{hours:.0f} hr" if hours >= 10 else f"{hours:.1f} hr"
    return f"{hours / 24:.0f} days"


def week_summary(db, now=None):
    since = week_start(now)
    opened = db.execute("SELECT COUNT(*) FROM tickets WHERE created_at >= ?", (since,)).fetchone()[0]
    closed = db.execute(
        "SELECT t.*, (julianday(t.closed_at) - julianday(t.created_at)) * 24 AS hours FROM tickets t"
        " WHERE t.status = 'Closed' AND t.closed_at >= ? ORDER BY t.closed_at DESC", (since,)).fetchall()
    hours = [t["hours"] for t in closed if t["hours"] is not None]
    return {"opened": opened, "closed": closed, "average": (sum(hours) / len(hours)) if hours else None}


def to_utc_text(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def period_range(period, start=None, end=None, now=None):
    """(since, until, label) for "week", "month", "year" (school year, from August 1), "all" or "custom"
    (`start`/`end` as YYYY-MM-DD, end included). since/until are UTC text, or None for no limit."""
    now = (now or datetime.now()).astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        return week_start(now), None, "this week (since Monday)"
    if period == "month":
        return to_utc_text(midnight.replace(day=1)), None, f"{now:%B %Y}"
    if period == "year":
        first = midnight.replace(year=now.year if now.month >= 8 else now.year - 1, month=8, day=1)
        return to_utc_text(first), None, f"this school year (since August 1, {first.year})"
    if period == "custom":
        try:
            a = datetime.strptime(start, "%Y-%m-%d").astimezone() if start else None
            b = datetime.strptime(end, "%Y-%m-%d").astimezone() + timedelta(days=1) if end else None
        except (TypeError, ValueError):
            a = b = None
        if a or b:
            label = f"{a:%b} {a.day}, {a.year}" if a else "the start"
            label += " to " + (f"{b - timedelta(days=1):%b} {(b - timedelta(days=1)).day}, {(b - timedelta(days=1)).year}" if b else "now")
            return (to_utc_text(a) if a else None), (to_utc_text(b) if b else None), label
    return None, None, "all time"


def top_requesters(db, since=None, until=None, limit=None):
    """Who put in the most tickets (created between since and until): name, email, tickets, open now, last."""
    sql = ("SELECT LOWER(COALESCE(NULLIF(requester_email, ''), requester_name)) AS who, MAX(requester_name) AS name,"
           " LOWER(MAX(requester_email)) AS email, COUNT(*) AS tickets, SUM(status != 'Closed') AS open_now,"
           " MAX(created_at) AS last_at FROM tickets"
           " WHERE COALESCE(NULLIF(requester_email, ''), NULLIF(requester_name, '')) IS NOT NULL")
    params = []
    if since:
        sql += " AND created_at >= ?"
        params.append(since)
    if until:
        sql += " AND created_at < ?"
        params.append(until)
    sql += " GROUP BY who ORDER BY tickets DESC, MAX(created_at) DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return db.execute(sql, params).fetchall()


def digest_todos(cfg):
    """(to-dos, error) for the digest, using the To-do list settings; ([], None) if Todoist isn't set up."""
    import todoist
    tcfg = todoist.config()
    if not cfg.get("digest_todos", True) or not tcfg["token"]:
        return [], None
    try:
        return todoist.fetch(tcfg)[:max(1, int(tcfg["todoist_limit"] or 50))], None
    except todoist.TodoistError as e:
        return [], str(e)


def digest_email(db, cfg, mailbox, to, now=None):
    """The daily summary: open tickets, this week so far, and the to-do list (plain text and HTML)."""
    from html import escape
    now = now or datetime.now()
    tickets = open_tickets_for_digest(db)
    closed_day = db.execute("SELECT COUNT(*) FROM tickets WHERE closed_at >= datetime('now', '-1 day')").fetchone()[0]
    counts = {
        "open": len(tickets), "new": sum(t["status"] == "New" for t in tickets),
        "unassigned": sum(not t["assigned_to"] for t in tickets),
        "urgent": sum(t["priority"] in ("High", "Urgent") for t in tickets),
    }
    summary = (f"{counts['open']} open ticket{'s' if counts['open'] != 1 else ''}: {counts['new']} new, "
               f"{counts['unassigned']} unassigned, {counts['urgent']} high or urgent. "
               f"{closed_day} closed in the last 24 hours.")
    text, html = [summary, ""], []

    def heading(title):
        text.extend(["", title.upper(), ""])
        html.append(f'<h3 style="font-family:sans-serif;margin:18px 0 6px;color:#a71e2f;'
                    f'border-bottom:2px solid #f4b81c;padding-bottom:3px">{escape(title)}</h3>')

    def table(headers, rows):
        if rows:
            html.append('<table style="border-collapse:collapse;font-family:sans-serif;font-size:14px"><tr>'
                        + "".join(f"<th {HEAD}>{h}</th>" for h in headers) + "</tr>"
                        + "".join("<tr>" + "".join(f"<td {CELL}>{c}</td>" for c in r) + "</tr>" for r in rows)
                        + "</table>")

    def link(t, label):
        return f'<a href="{escape(ticket_url(t["id"], cfg))}">{escape(label)}</a>'

    # This week
    if cfg.get("digest_week", True):
        week = week_summary(db, now)
        heading("This week so far")
        line = (f"{week['opened']} opened and {len(week['closed'])} closed since Monday"
                + (f"; closed tickets took {duration_text(week['average'])} on average" if week["average"] is not None else "")
                + ".")
        text.append(line)
        html.append(f'<p style="font-family:sans-serif;margin:0 0 8px">{escape(line)}</p>')
        for t in week["closed"][:30]:
            text.append(f"  #{t['id']} {t['subject']} - {t['requester_name'] or t['requester_email'] or ''} - "
                        f"took {duration_text(t['hours'])}")
        table(("#", "Closed this week", "Requester", "Took"),
              [(link(t, f"#{t['id']}"), link(t, t["subject"]), escape(t["requester_name"] or t["requester_email"] or ""),
                escape(duration_text(t["hours"]))) for t in week["closed"][:30]])
        if len(week["closed"]) > 30:
            text.append(f"  …and {len(week['closed']) - 30} more")

    # Open tickets
    heading(f"Open tickets ({counts['open']})")
    rows = []
    for t in tickets:
        age = core.time_ago(t["created_at"]).replace(" ago", "")
        text.append(f"#{t['id']} [{t['priority']}, {t['status']}] {t['subject']} - "
                    f"{t['requester_name'] or t['requester_email'] or ''}"
                    f"{' - ' + t['location'] if t['location'] else ''} - "
                    f"{t['assigned_to'] or 'unassigned'} - open {age}\n  {ticket_url(t['id'], cfg)}")
        rows.append((link(t, f"#{t['id']}"), link(t, t["subject"]),
                     escape(t["requester_name"] or t["requester_email"] or ""), escape(t["location"] or ""),
                     escape(t["devices"] or ""), escape(t["priority"]), escape(t["status"]),
                     escape(t["assigned_to"] or "unassigned"), escape(age)))
    if not tickets:
        text.append("No open tickets.")
        html.append('<p style="font-family:sans-serif">No open tickets.</p>')
    table(("#", "Subject", "Requester", "Location", "Devices", "Priority", "Status", "Assigned", "Open for"), rows)

    # To-do list
    todos, todo_error = digest_todos(cfg)
    if todos or todo_error:
        heading(f"To-do list ({len(todos)})" if todos else "To-do list")
        if todo_error:
            text.append(f"Todoist couldn't be read: {todo_error}")
            html.append(f'<p style="font-family:sans-serif;color:#c62828">Todoist couldn\'t be read: {escape(todo_error)}</p>')
        flags = {4: "#d1453b", 3: "#eb8909", 2: "#246fe0"}
        items = []
        for t in todos:
            when = (t["due_text"] + (f" {t['time']}" if t["time"] else "")) if t["due_text"] else ""
            text.append(f"[ ] {t['content']}" + (f" ({when})" if when else ""))
            color = flags.get(t["priority"], "#999")
            items.append(f'<li style="margin:3px 0"><span style="color:{color}">&#9679;</span> {escape(t["content"])}'
                         + (f' <span style="color:{"#c62828" if t["overdue"] else "#777"}">· {escape(when)}</span>' if when else "")
                         + "</li>")
        if items:
            html.append('<ul style="font-family:sans-serif;font-size:14px;list-style:none;padding-left:4px;margin:0">'
                        + "".join(items) + "</ul>")

    text += ["", f"Help Desk: {link_base(cfg)}/helpdesk/", "(Replies to this email aren't read by the help desk.)"]
    school = escape(app_settings.SCHOOL_NAME)
    html_body = (f'<div style="font-family:sans-serif;background:#121212;color:#fff;padding:10px 14px;'
                 f'border-bottom:4px solid #a71e2f"><span style="color:#f4b81c;font-weight:bold;letter-spacing:1px;'
                 f'text-transform:uppercase;font-size:12px">{school}</span><br>'
                 f'<strong style="font-size:18px">IT Help Desk daily digest</strong></div>'
                 f'<p style="font-family:sans-serif">{escape(summary)}</p>' + "".join(html)
                 + f'<p style="font-family:sans-serif;margin-top:18px"><a href="{escape(link_base(cfg))}/helpdesk/">Open the Help Desk</a>'
                 f' <span style="color:#777">· Replies to this email aren\'t read by the help desk.</span></p>')
    subject = f"[Help Desk] Daily digest, {now:%A, %B} {now.day}: {counts['open']} open, {counts['new']} new"
    return build_team_email(cfg, mailbox, to, subject, "\n".join(text), html_body)


def send_digest(client=None):
    """Send the daily digest now. Returns an error message, or None."""
    cfg = config()
    to = digest_addresses(cfg)
    if not to:
        return "Add the IT team's email addresses (or the digest-only addresses) first."
    if not connected() or not cfg["mailbox"]:
        return "The help desk mailbox isn't connected."
    try:
        msg = digest_email(core.get_db(), cfg, cfg["mailbox"], to)
        (client or get_client()).send(msg.as_bytes())
    except gmail_api.GmailError as e:
        return str(e)
    app_settings.update(current_app.config["SETTINGS_PATH"], last_digest=datetime.now().strftime("%Y-%m-%d"))
    return None


def digest_due(cfg, now=None):
    """Whether today's digest should go out now (after the set time, once a day)."""
    now = now or datetime.now()
    if not cfg["digest_enabled"] or cfg.get("last_digest") == now.strftime("%Y-%m-%d"):
        return False
    if cfg["digest_weekdays"] and now.weekday() >= 5:
        return False
    try:
        hour, minute = (int(x) for x in str(cfg["digest_time"]).split(":"))
    except ValueError:
        hour, minute = 7, 30
    return (now.hour, now.minute) >= (hour, minute)


def send_attachment(to, subject, text, filename, data, client=None):
    """Email a file (e.g. the daily backup) from the help desk mailbox."""
    cfg = config()
    if not connected() or not cfg["mailbox"]:
        raise gmail_api.GmailError("the help desk mailbox isn't connected (Help Desk → Email setup)")
    msg = build_team_email(cfg, cfg["mailbox"], [to], subject, text)
    maintype, subtype = ("application", "zip") if filename.endswith(".zip") else ("application", "octet-stream")
    msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    (client or get_client()).send(msg.as_bytes())


# ---------------------------------------------------------------- checking


def check_now():
    """Check the mailbox once (inside an app context). Returns (counts or None, error or None)."""
    cfg = config()
    if not connected() or not cfg["mailbox"]:
        return None, "The help desk mailbox isn't connected."
    if not _check_lock.acquire(blocking=False):
        return None, "A check is already running."
    try:
        counts = process_mailbox(get_client(), core.get_db(), cfg, cfg["mailbox"])
        record_status(result=counts)
        return counts, None
    except gmail_api.GmailError as e:
        core.get_db().rollback()
        record_status(error=str(e))
        return None, str(e)
    finally:
        _check_lock.release()


def start_background(app):
    """Background jobs while the app runs (started by the launcher): checking the mailbox every
    few minutes, the daily digest, and the automatic daily backup."""
    def loop():
        last = 0.0
        while True:
            time.sleep(15)
            try:
                with app.app_context():
                    cfg = config()
                    if cfg["mail_enabled"] and time.time() - last >= max(1, int(cfg["mail_interval"])) * 60:
                        last = time.time()
                        check_now()
                    if digest_due(cfg) and connected():
                        error = send_digest()
                        if error:
                            print(f"Help desk daily digest wasn't sent: {error}", flush=True)
                            # Don't retry every 15 seconds; try again tomorrow (or use Send now).
                            app_settings.update(current_app.config["SETTINGS_PATH"],
                                                last_digest=datetime.now().strftime("%Y-%m-%d"),
                                                mail_last_error=f"Daily digest wasn't sent: {error}")
            except Exception as e:  # keep checking even if one round fails unexpectedly
                print(f"Help desk email check failed: {e}", flush=True)
            try:
                with app.app_context():
                    import autobackup
                    autobackup.tick()
            except Exception as e:
                print(f"Automatic backup failed: {e}", flush=True)
    threading.Thread(target=loop, name="helpdesk-mail", daemon=True).start()
