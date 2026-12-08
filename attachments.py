"""Files that come with help desk email (attachments and pictures pasted into the message).

They're saved next to the inventory in "attachments/<ticket number>/" and shown on the ticket, so
nobody has to open the help desk mailbox in Gmail to see them. They're not in backups (Gmail keeps
the originals). Deleting a ticket deletes its files.
"""

import mimetypes
import os
import re
import shutil

from flask import current_app

MAX_FILE = 25 * 1024 * 1024        # Gmail's own limit for one email
# Attach to the emails we send only up to this much in total: Gmail allows 25 MB per email, and files
# grow by a third when they're put in an email.
FORWARD_LIMIT = 17 * 1024 * 1024
SMALL_INLINE_IMAGE = 8 * 1024      # smaller pasted pictures are usually logos in email signatures
# Shown in the browser; anything else (HTML, SVG, documents...) is downloaded, never opened as a page here.
VIEW_IN_BROWSER = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def folder(ticket_id=None):
    base = os.path.join(os.path.dirname(os.path.abspath(current_app.config["DATABASE"])), "attachments")
    return os.path.join(base, str(int(ticket_id))) if ticket_id is not None else base


def safe_name(name):
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = re.sub(r"[^\w.\- ()]+", "_", name)[:120].strip(" .")
    return name or "file"


def from_part(part, index):
    """A file from one email part, or None (not a file, or a tiny pasted signature logo)."""
    disposition = part.get_content_disposition()
    filename = part.get_filename()
    is_file = disposition == "attachment" or (filename and disposition != "inline")
    pasted_picture = part.get_content_maintype() == "image" and not is_file
    if not (is_file or pasted_picture):
        return None
    try:
        data = part.get_payload(decode=True) or b""
    except (LookupError, ValueError):
        data = b""
    if pasted_picture and len(data) < SMALL_INLINE_IMAGE:
        return None
    ctype = part.get_content_type()
    if not filename:
        filename = f"picture-{index}{mimetypes.guess_extension(ctype) or '.bin'}"
    return {"name": filename, "type": ctype, "data": data}


def save(db, ticket_id, message_row_id, files):
    """Keep `files` with a ticket message. Returns the names of any too big to keep."""
    too_big = []
    for i, f in enumerate(files or [], 1):
        if len(f["data"]) > MAX_FILE:
            too_big.append(f["name"])
            continue
        os.makedirs(folder(ticket_id), exist_ok=True)
        stored = f"{message_row_id}-{i}-{safe_name(f['name'])}"
        with open(os.path.join(folder(ticket_id), stored), "wb") as out:
            out.write(f["data"])
        db.execute("INSERT INTO ticket_attachments (ticket_id, message_id, filename, content_type, size, stored_name)"
                   " VALUES (?, ?, ?, ?, ?, ?)",
                   (ticket_id, message_row_id, f["name"], f["type"] or "application/octet-stream", len(f["data"]), stored))
    return too_big


def for_ticket(db, ticket_id):
    """{message row id: [attachment rows]} for a ticket page."""
    found = {}
    for row in db.execute("SELECT * FROM ticket_attachments WHERE ticket_id = ? ORDER BY id", (ticket_id,)):
        found.setdefault(row["message_id"], []).append(row)
    return found


def path_of(row):
    return os.path.join(folder(row["ticket_id"]), row["stored_name"])


def forget_ticket(db, ticket_id):
    db.execute("DELETE FROM ticket_attachments WHERE ticket_id = ?", (ticket_id,))
    shutil.rmtree(folder(ticket_id), ignore_errors=True)


def split(files, limit=None):
    """(files that fit in one email, names of those that don't), keeping the email under `limit`."""
    limit = FORWARD_LIMIT if limit is None else limit
    fit, left_off, total = [], [], 0
    for f in files or []:
        if total + len(f["data"]) > limit:
            left_off.append(f["name"])
        else:
            fit.append(f)
            total += len(f["data"])
    return fit, left_off


def add_to_email(msg, files, limit=None):
    """Attach files to an outgoing EmailMessage, up to `limit` bytes in all.

    Returns the names left off because they'd make the email too big.
    """
    fit, left_off = split(files, limit)
    for f in fit:
        maintype, _, subtype = (f["type"] or "application/octet-stream").partition("/")
        msg.add_attachment(f["data"], maintype=maintype, subtype=subtype or "octet-stream", filename=f["name"])
    return left_off


def size_text(size):
    for unit in ("bytes", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
