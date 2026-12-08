"""Version 2.9.3: files that come with help desk email are kept and shown on the ticket."""

import os
import sys
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import attachments  # noqa: E402
from test_email import MAILBOX, check  # noqa: E402
from test_replies_close_html import (app, client, gmail, db_for, notice_id, parse, plain,  # noqa: E402
                                     to_requester, RAFAEL)

FIXTURES = (app, client, gmail)  # pytest finds these by name
PHOTO = b"\x89PNG\r\n\x1a\n" + b"p" * 20000       # a pasted photo (big enough not to be a signature logo)
LOGO = b"\x89PNG\r\n\x1a\n" + b"l" * 500          # a tiny picture in someone's signature
PDF = b"%PDF-1.4 quote"


def email_with_files(subject="Projector in W401 won't turn on", body="See the photo.",
                     sender="Grace Hopper <ghopper@thehudsonschool.org>", msg_id="<f1@x>", in_reply_to=None,
                     files=(("quote.pdf", "application", "pdf", PDF),), photo=True, logo=True):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = sender, MAILBOX, subject, msg_id
    if in_reply_to:
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg.set_content(body)
    msg.add_alternative(f"<p>{body}</p><img src='cid:photo1'><img src='cid:logo1'>", subtype="html")
    html = msg.get_payload()[1]
    if photo:
        html.add_related(PHOTO, maintype="image", subtype="png", cid="<photo1>")
    if logo:
        html.add_related(LOGO, maintype="image", subtype="png", cid="<logo1>")
    for name, maintype, subtype, data in files:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


def files_of(app):
    return db_for(app).execute("SELECT * FROM ticket_attachments ORDER BY id").fetchall()


def test_files_are_kept_and_shown_on_the_ticket(app, client, gmail):
    gmail.deliver(email_with_files())
    check(client)
    rows = files_of(app)
    assert [(r["filename"], r["content_type"]) for r in rows] == [("picture-1.png", "image/png"),
                                                                   ("quote.pdf", "application/pdf")]
    with app.app_context():
        assert open(attachments.path_of(rows[0]), "rb").read() == PHOTO
    page = client.get("/helpdesk/1").data.decode()
    assert "See the photo." in page and "Open it in Gmail" not in page
    assert f'<img src="/helpdesk/1/files/{rows[0]["id"]}"' in page and "quote.pdf" in page and "Original in Gmail" in page
    photo = client.get(f"/helpdesk/1/files/{rows[0]['id']}")
    assert photo.status_code == 200 and photo.data == PHOTO and photo.mimetype == "image/png"
    assert "attachment" not in photo.headers.get("Content-Disposition", "") and "sandbox" in photo.headers["Content-Security-Policy"]
    pdf = client.get(f"/helpdesk/1/files/{rows[1]['id']}")
    assert pdf.mimetype == "application/pdf" and pdf.data == PDF
    download = client.get(f"/helpdesk/1/files/{rows[1]['id']}?download=1")
    assert "attachment" in download.headers["Content-Disposition"]
    assert client.get(f"/helpdesk/2/files/{rows[0]['id']}").status_code == 404
    for r in (photo, pdf, download):
        r.close()


def test_web_pages_in_email_are_downloaded_not_opened(app, client, gmail):
    gmail.deliver(email_with_files(files=(("invoice.html", "text", "html", b"<script>alert(1)</script>"),),
                                   photo=False, logo=False))
    check(client)
    row = files_of(app)[0]
    resp = client.get(f"/helpdesk/1/files/{row['id']}")
    assert resp.mimetype == "application/octet-stream" and "attachment" in resp.headers["Content-Disposition"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    resp.close()


def test_replies_keep_their_files_and_the_team_gets_them(app, client, gmail):
    from test_email import make_email
    import app_settings
    app_settings.update(app.config["SETTINGS_PATH"], mail_team="rafael@thehudsonschool.org")
    gmail.deliver(make_email())
    check(client)
    gmail.deliver(email_with_files(subject="Re: Projector", body="Here's the quote.", msg_id="<f2@x>", photo=False),
                  thread="t1")
    check(client)
    db = db_for(app)
    msg_id = db.execute("SELECT message_id FROM ticket_attachments").fetchone()[0]
    assert db.execute("SELECT kind FROM ticket_messages WHERE id = ?", (msg_id,)).fetchone()[0] == "incoming"
    notice = [parse(raw) for raw, _ in gmail.sent if "Reply on ticket #1" in str(parse(raw)["Subject"])][0]
    attached = [p.get_filename() for p in notice.iter_attachments()]
    assert attached == ["quote.pdf"] and "Attached: quote.pdf" in plain(notice)


def test_team_reply_files_go_on_to_the_requester(app, client, gmail):
    from test_email import make_email
    gmail.deliver(make_email())
    check(client)
    gmail.deliver(email_with_files(subject="Re: [Help Desk] New ticket #1: Projector", body="Here's the manual.",
                                   sender=RAFAEL, msg_id="<f3@x>", in_reply_to=notice_id(gmail), photo=False,
                                   files=(("manual.pdf", "application", "pdf", PDF),)), thread="t-notice")
    check(client)
    msg = to_requester(gmail)[-1]
    assert plain(msg).startswith("Here's the manual.")
    assert [p.get_filename() for p in msg.iter_attachments() if p.get_filename()] == ["manual.pdf"]
    row = db_for(app).execute("SELECT m.kind FROM ticket_attachments a JOIN ticket_messages m ON m.id = a.message_id"
                              " WHERE a.filename = 'manual.pdf'").fetchone()
    assert row[0] == "reply"


def test_big_files_stay_on_the_ticket_only(app, client, gmail, monkeypatch):
    from test_email import make_email
    monkeypatch.setattr(attachments, "FORWARD_LIMIT", 10)
    gmail.deliver(make_email())
    check(client)
    gmail.deliver(email_with_files(subject="Re: [Help Desk] New ticket #1: Projector", body="Big file.",
                                   sender=RAFAEL, msg_id="<f4@x>", in_reply_to=notice_id(gmail), photo=False,
                                   files=(("scan.pdf", "application", "pdf", PDF * 10),)), thread="t-notice")
    check(client)
    msg = to_requester(gmail)[-1]
    assert plain(msg).startswith("Big file.") and not [p for p in msg.iter_attachments() if p.get_filename()]
    page = client.get("/helpdesk/1").data.decode()
    assert "scan.pdf" in page and "Too big to send on by email (they&#39;re on the ticket): scan.pdf." in page


def test_deleting_a_ticket_deletes_its_files(app, client, gmail):
    gmail.deliver(email_with_files())
    check(client)
    with app.app_context():
        folder = attachments.folder(1)
    assert os.listdir(folder)
    client.post("/helpdesk/1/delete")
    assert not os.path.exists(folder) and not files_of(app)


def test_files_of_older_emails_can_be_fetched_from_gmail(app, client, gmail):
    gmail.deliver(email_with_files())
    check(client)
    db = db_for(app)
    # As 2.9.2 and earlier left it: the files' names in the text, nothing kept.
    db.execute("DELETE FROM ticket_attachments")
    db.execute("UPDATE ticket_messages SET body = body || ? WHERE kind = 'description'",
               ("\n\n[Attached to the email: quote.pdf. Open it in Gmail to see them.]",))
    db.commit()
    page = client.get("/helpdesk/1").data.decode()
    assert "Get the files from Gmail" in page
    resp = client.post("/helpdesk/1/files/fetch", follow_redirects=True).data.decode()
    assert "Got 2 files from Gmail." in resp and "Get the files from Gmail" not in resp
    assert "Open it in Gmail" not in resp and "quote.pdf" in resp
    assert db_for(app).execute("SELECT body FROM ticket_messages WHERE kind = 'description'").fetchone()[0] == "See the photo."


# ------------------------------------------------------------------ 2.9.4


def test_team_reply_with_only_a_photo_goes_to_the_requester(app, client, gmail):
    from test_email import make_email
    gmail.deliver(make_email())
    check(client)
    big_photo = b"\xff\xd8\xff\xe0" + b"j" * (5 * 1024 * 1024)  # a 5 MB phone photo
    gmail.deliver(email_with_files(subject="Re: [Help Desk] New ticket #1: Projector", body="", sender=RAFAEL,
                                   msg_id="<f5@x>", in_reply_to=notice_id(gmail), photo=False, logo=False,
                                   files=(("IMG_0412.jpg", "image", "jpeg", big_photo),)), thread="t-notice")
    check(client)
    msg = to_requester(gmail)[-1]
    assert plain(msg).startswith("See the attached file.")
    sent = [p for p in msg.iter_attachments() if p.get_filename()]
    assert [p.get_filename() for p in sent] == ["IMG_0412.jpg"] and sent[0].get_content() == big_photo


def test_big_emails_use_gmails_upload_address(monkeypatch):
    import gmail_api
    calls = []

    def fake_request(url, data=None, headers=None, method=None, timeout=30):
        calls.append((url, data, headers or {}))
        return {"id": "m1", "threadId": "t7"}
    monkeypatch.setattr(gmail_api, "_request", fake_request)
    client = gmail_api.GmailClient.__new__(gmail_api.GmailClient)
    monkeypatch.setattr(client, "_access_token", lambda: "tok", raising=False)
    monkeypatch.setattr(client, "_call", lambda path, data=None, method=None, params=None:
                        fake_request(gmail_api.API + path, data, {"Content-Type": "application/json"}), raising=False)
    small = b"Subject: hi\r\n\r\nhello"
    assert client.send(small, "t7") == ("m1", "t7")
    assert calls[-1][0].endswith("/messages/send") and calls[-1][1]["threadId"] == "t7"
    big = b"Subject: photo\r\n\r\n" + b"x" * (gmail_api.SMALL_EMAIL + 10)
    assert client.send(big, "t7") == ("m1", "t7")
    url, body, headers = calls[-1]
    assert url == gmail_api.UPLOAD_SEND and headers["Content-Type"].startswith("multipart/related; boundary=")
    assert b'{"threadId": "t7"}' in body and big in body and body.count(b"Content-Type: message/rfc822") == 1


def test_requester_reply_without_a_ticket_number_finds_its_ticket(app, client, gmail):
    from test_email import make_email
    gmail.deliver(make_email())
    check(client)
    ack = parse(gmail.sent[0][0])
    assert str(ack["Subject"]) == "Re: [Help Desk] Projector in W401 won't turn on"
    # Their reply lands in another Gmail conversation, with only the headers to go on.
    gmail.deliver(make_email(subject="Re: Projector in W401 won't turn on", body="Still broken.", msg_id="<r9@x>",
                             in_reply_to=ack["Message-ID"]), thread="t-elsewhere")
    check(client)
    db = db_for(app)
    assert db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM ticket_messages WHERE kind = 'incoming'").fetchone()[0] == 1


def test_requester_subjects_say_help_desk_without_a_number():
    import mailsync
    assert mailsync.requester_subject("Projector") == "Re: [Help Desk] Projector"
    assert mailsync.requester_subject("RE: Fwd: [Help Desk] Projector") == "Re: [Help Desk] Projector"
    assert mailsync.requester_subject("") == "Re: [Help Desk] Your request"
    # A requester's own "#3" isn't taken for a ticket number; the team emails' wording is.
    assert not mailsync.TEAM_TAG_RE.search("Re: [Help Desk] Printer #3 jammed")
    assert mailsync.TEAM_TAG_RE.search("Re: [Help Desk] New ticket #12: Printer").group(1) == "12"
    assert mailsync.TEAM_TAG_RE.search("RE: [Help Desk] Closed ticket #7: x").group(1) == "7"
