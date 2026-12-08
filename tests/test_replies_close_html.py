"""Version 2.8: formatted emails with a signature, team email replies (and #commands), the closing
email, and adding to-dos to Todoist from tickets, devices and the board."""

import email
import email.policy
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_settings  # noqa: E402
import emailformat  # noqa: E402
import gmail_api  # noqa: E402
import mailsync  # noqa: E402
import todoist  # noqa: E402
from test_email import FakeGmail, MAILBOX, check, make_email, text  # noqa: E402
from test_todo_branding import FakeTodoist  # noqa: E402
from app import create_app  # noqa: E402

TEAM = "rafael@thehudsonschool.org, it2@thehudsonschool.org"
RAFAEL = "Rafael Ortiz <rafael@thehudsonschool.org>"


@pytest.fixture
def app(tmp_path):
    todoist.forget()
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.db")})


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def gmail(app, monkeypatch):
    fake = FakeGmail()
    gmail_api.save_secrets(os.path.dirname(app.config["DATABASE"]),
                           {"client_id": "i", "client_secret": "s", "refresh_token": "r"})
    app_settings.update(app.config["SETTINGS_PATH"], mail_mailbox=MAILBOX, mail_enabled=True, mail_team=TEAM,
                        mail_link_base="http://10.0.0.5:5000")
    monkeypatch.setattr(mailsync, "get_client", lambda: fake)
    return fake


def db_for(app):
    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    return db


def parse(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


def to_requester(gmail):
    """Emails sent to the requester (not the team), parsed."""
    return [parse(raw) for raw, _ in gmail.sent if "ghopper@thehudsonschool.org" in str(parse(raw)["To"])]


def plain(msg):
    return msg.get_body(("plain",)).get_content()


def html_part(msg):
    part = msg.get_body(("html",))
    return part.get_content() if part else None


def new_ticket(client, gmail):
    gmail.deliver(make_email())
    check(client)
    return len(to_requester(gmail))


def notice_id(gmail):
    for raw, _ in gmail.sent:
        msg = parse(raw)
        if "rafael@thehudsonschool.org" in str(msg["To"]):
            return msg["Message-ID"]


def team_reply(gmail, body, msg_id="<t1@x>", cc=None):
    headers = {"Cc": cc} if cc else None
    gmail.deliver(make_email(subject="Re: [Help Desk] New ticket #1: Projector", body=body, sender=RAFAEL,
                             msg_id=msg_id, in_reply_to=notice_id(gmail), headers=headers), thread="t-notice")


# ------------------------------------------------------------------ formatting


def test_formatting_marks_become_html_safely():
    html = emailformat.to_html("Hi **Pat**, see *this* and [the guide](https://example.com/a?b=1&c=2).\n"
                               "Line two <script>alert(1)</script>\n\n## Steps\n- Restart\n- Plug in\n\n"
                               "1. One\n2. Two\nhttps://support.google.com/x.")
    assert "<strong>Pat</strong>" in html and "<em>this</em>" in html
    assert '<a href="https://example.com/a?b=1&amp;c=2" style="color:#a71e2f">the guide</a>' in html
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "<br>" in html and "font-weight:bold\">Steps</p>" in html
    assert "<ul" in html and "<li>Restart</li><li>Plug in</li>" in html and "<ol" in html
    assert '<a href="https://support.google.com/x"' in html  # bare link, without the full stop
    assert emailformat.to_text("**Bold** and [guide](https://x.org) and *it*\n## Head") == \
        "Bold and guide (https://x.org) and it\nHead"
    assert emailformat.to_html("2 * 3 * 4 and file_name_here") == '<p style="margin:0 0 12px">2 * 3 * 4 and file_name_here</p>'


def test_reply_is_formatted_with_signature_and_logo(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "Try **restarting** it.\n- Hold power\n- Wait", "author": "Rafael Ortiz"})
    msg = to_requester(gmail)[-1]
    assert msg["Subject"] == "Re: [Help Desk] Projector in W401 won't turn on"
    html = html_part(msg)
    assert "<strong>restarting</strong>" in html and "<li>Hold power</li>" in html
    assert "Rafael Ortiz" in html and "The Hudson School" in html and 'src="cid:hudson-logo"' in html
    logo = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert logo and logo[0]["Content-ID"] == "<hudson-logo>"
    text_body = plain(msg)
    assert text_body.startswith("Try restarting it.\n- Hold power")
    assert "Rafael Ortiz\nIT Help Desk\nThe Hudson School" in text_body
    page = text(client.get("/helpdesk/1"))
    assert "<strong>restarting</strong>" in page and "message-body formatted" in page


def test_plain_text_only_and_custom_or_no_signature(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "mail_signature": "<p>{name} · <b>Hudson IT</b></p>",
                                         "mail_signature_on": "1"})
    cfg = app_settings.load(app.config["SETTINGS_PATH"])
    assert cfg["mail_html"] is False and cfg["mail_signature"].startswith("<p>{name}")
    client.post("/helpdesk/1/reply", data={"body": "Fixed it.", "author": "Rafael Ortiz"})
    msg = to_requester(gmail)[-1]
    assert html_part(msg) is None and plain(msg).strip() == "Fixed it.\n\nRafael Ortiz · Hudson IT"
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "mail_signature": "x", "mail_html": "1"})
    client.post("/helpdesk/1/reply", data={"body": "Again."})
    msg = to_requester(gmail)[-1]
    assert plain(msg).strip() == "Again." and "Hudson" not in html_part(msg)
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "mail_signature": "x", "signature_reset": "1",
                                         "mail_html": "1", "mail_signature_on": "1"})
    assert app_settings.load(app.config["SETTINGS_PATH"])["mail_signature"] == ""


def test_preview_endpoint(app, client, gmail):
    data = client.post("/helpdesk/email/preview", data={"kind": "ack", "text": "Hi {first_name}, **#{ticket}**"}).get_json()
    assert data["html_on"] and "Hi Pat, <strong>#123</strong>" in data["html"] and "/static/email-logo.png" in data["html"]
    data = client.post("/helpdesk/email/preview", data={"kind": "close", "text": ""}).get_json()
    assert "marked your request" in data["text"] and "Projector in W401" in data["text"]
    data = client.post("/helpdesk/email/preview", data={"kind": "reply", "text": "Done", "name": "Rafael Ortiz",
                                                        "signature": "<i>{name}</i>", "signature_on": "1"}).get_json()
    assert data["html_on"] is False and data["text"] == "Done\n\nRafael Ortiz"
    assert "<i>Rafael Ortiz</i>" in data["html"]


# ------------------------------------------------------------------ closing email


def test_closing_sends_the_closing_email(app, client, gmail):
    new_ticket(client, gmail)
    page = text(client.get("/helpdesk/1"))
    assert 'name="notify_close"' in page and "that it's closed" in page
    resp = client.post("/helpdesk/1/update", data={"status": "Closed", "notify_close_shown": "1", "notify_close": "1"},
                       follow_redirects=True)
    assert "and emailed ghopper@thehudsonschool.org" in text(resp)
    msg = to_requester(gmail)[-1]
    assert "We've marked your request about Projector in W401 won't turn on as done." in plain(msg) and "#1" not in plain(msg)
    assert "<strong>Projector in W401 won&#x27;t turn on</strong>" in html_part(msg)
    kinds = [r["kind"] for r in db_for(app).execute("SELECT kind FROM ticket_messages ORDER BY id")]
    assert kinds[-2:] == ["closing", "notify"]  # then the team heard
    assert "closing email sent" in text(client.get("/helpdesk/1"))


def test_closing_email_can_be_skipped_or_turned_off(app, client, gmail):
    sent = new_ticket(client, gmail)
    client.post("/helpdesk/1/update", data={"status": "Closed", "notify_close_shown": "1"})  # box unticked
    assert len(to_requester(gmail)) == sent
    client.post("/helpdesk/1/update", data={"status": "Open"})
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "mail_close_template": "Bye {first_name}"})
    assert app_settings.load(app.config["SETTINGS_PATH"])["mail_close_notify"] is False
    client.post("/helpdesk/1/update", data={"status": "Closed"})
    assert len(to_requester(gmail)) == sent
    client.post("/helpdesk/1/update", data={"status": "Open"})
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "mail_close_template": "Bye {first_name}",
                                         "mail_close_notify": "1"})
    client.post("/helpdesk/1/note", data={"body": "Swapped the lamp.", "close": "1"})  # from the note form
    assert plain(to_requester(gmail)[-1]).startswith("Bye Grace")


def test_reply_that_closes_sends_only_the_reply(app, client, gmail):
    sent = new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "All set.", "then": "Closed"})
    assert len(to_requester(gmail)) == sent + 1
    assert db_for(app).execute("SELECT status FROM tickets").fetchone()[0] == "Closed"


def test_closing_without_email_or_when_sending_fails(app, client, gmail):
    client.post("/helpdesk/new", data={"subject": "Typed in by IT"})
    client.post("/helpdesk/1/update", data={"status": "Closed"})
    assert not to_requester(gmail)
    new_ticket(client, gmail)
    gmail.fail_send = True
    resp = client.post("/helpdesk/2/update", data={"status": "Closed"}, follow_redirects=True)
    assert "Closed ticket #2." in text(resp) and "closing email couldn&#39;t be sent" in text(resp)
    assert db_for(app).execute("SELECT status FROM tickets WHERE id = 2").fetchone()[0] == "Closed"


# ------------------------------------------------------------------ the IT team's email replies


def test_team_reply_goes_to_the_requester(app, client, gmail):
    new_ticket(client, gmail)
    team_reply(gmail, "Hi Grace, I'll be there at **10**.")
    sent = len(to_requester(gmail))
    check(client)
    msg = to_requester(gmail)[-1]
    assert len(to_requester(gmail)) == sent + 1
    assert msg["Subject"] == "Re: [Help Desk] Projector in W401 won't turn on"
    assert plain(msg).startswith("Hi Grace, I'll be there at 10.") and "Rafael Ortiz\nIT Help Desk" in plain(msg)
    assert msg["From"] == f"IT Help Desk <{MAILBOX}>"
    db = db_for(app)
    assert db.execute("SELECT status FROM tickets").fetchone()[0] == "Open"
    rows = db.execute("SELECT kind, author, body FROM ticket_messages ORDER BY id").fetchall()
    assert ("reply", "Rafael Ortiz") in [(r["kind"], r["author"]) for r in rows]
    assert any("sent on to ghopper@thehudsonschool.org" in r["body"] for r in rows)
    check(client)  # not imported twice
    assert len(to_requester(gmail)) == sent + 1


def test_close_command_alone_sends_the_closing_email(app, client, gmail):
    new_ticket(client, gmail)
    team_reply(gmail, "#close")
    check(client)
    db = db_for(app)
    assert db.execute("SELECT status FROM tickets").fetchone()[0] == "Closed"
    msg = to_requester(gmail)[-1]
    assert "We've marked your request about Projector" in plain(msg)
    events = [r[0] for r in db.execute("SELECT body FROM ticket_messages WHERE kind = 'event'")]
    assert "Status: New → Closed (by email from Rafael Ortiz)" in events


def test_reply_with_close_command_sends_reply_only(app, client, gmail):
    new_ticket(client, gmail)
    team_reply(gmail, "Replaced the bulb, it works now.\n\n#close")
    sent = len(to_requester(gmail))
    check(client)
    assert len(to_requester(gmail)) == sent + 1
    body = plain(to_requester(gmail)[-1])
    assert body.startswith("Replaced the bulb, it works now.\n\nRafael") and "#close" not in body
    assert db_for(app).execute("SELECT status FROM tickets").fetchone()[0] == "Closed"


def test_note_and_waiting_commands_and_note_mode(app, client, gmail):
    new_ticket(client, gmail)
    sent = len(to_requester(gmail))
    team_reply(gmail, "Ordered a new lamp. #note #waiting")
    check(client)
    db = db_for(app)
    assert len(to_requester(gmail)) == sent
    assert db.execute("SELECT status FROM tickets").fetchone()[0] == "Waiting"
    note = db.execute("SELECT body FROM ticket_messages WHERE kind = 'note'").fetchone()[0]
    assert note == "Ordered a new lamp."
    # With team replies set to notes, #reply sends one on.
    app_settings.update(app.config["SETTINGS_PATH"], team_reply_mode="note")
    team_reply(gmail, "Internal only.", msg_id="<t2@x>")
    team_reply(gmail, "#reply The lamp arrives Friday.", msg_id="<t3@x>")
    check(client)
    assert len(to_requester(gmail)) == sent + 1 and plain(to_requester(gmail)[-1]).startswith("The lamp arrives Friday.")


def test_reply_all_is_only_recorded_and_failures_become_notes(app, client, gmail):
    new_ticket(client, gmail)
    sent = len(to_requester(gmail))
    team_reply(gmail, "Coming now.", cc="Grace Hopper <ghopper@thehudsonschool.org>")
    check(client)
    assert len(to_requester(gmail)) == sent
    row = db_for(app).execute("SELECT kind, body FROM ticket_messages WHERE body = 'Coming now.'").fetchone()
    assert row["kind"] == "reply"
    gmail.fail_send = True
    team_reply(gmail, "Second try.", msg_id="<t4@x>")
    check(client)
    db = db_for(app)
    assert db.execute("SELECT kind FROM ticket_messages WHERE body = 'Second try.'").fetchone()[0] == "note"
    assert db.execute("SELECT COUNT(*) FROM ticket_messages WHERE body LIKE '%couldn''t be sent to the requester%'"
                      ).fetchone()[0] == 1


def test_email_commands_parsing():
    text_, found = mailsync.email_commands("Done! #Close\nTicket #12 and C# are fine. #note")
    assert found == {"close", "note"} and text_ == "Done! \nTicket #12 and C# are fine.".replace(" \n", "\n")


def test_email_setup_saves_team_and_closing_settings(app, client, gmail):
    client.post("/helpdesk/email", data={"mail_mailbox": MAILBOX, "team_reply_mode": "note",
                                         "mail_close_template": mailsync.DEFAULT_CLOSE, "mail_close_notify": "1"})
    cfg = app_settings.load(app.config["SETTINGS_PATH"])
    assert cfg["team_reply_mode"] == "note" and cfg["mail_close_template"] == "" and cfg["mail_close_notify"]
    page = text(client.get("/helpdesk/email"))
    assert "#close" in page and 'data-compose="close"' in page and 'name="mail_signature"' in page


# ------------------------------------------------------------------ adding to Todoist


@pytest.fixture
def fake_todoist(app, monkeypatch):
    fake = FakeTodoist()
    added = []

    def handler(token, method, path, params=None, body=None):
        if method == "POST" and path == "/tasks":
            if fake.fail:
                raise todoist.TodoistError(fake.fail)
            added.append(body)
            return {"id": f"n{len(added)}", "content": body["content"], "priority": body["priority"],
                    "due": {"date": "2026-12-02"} if body.get("due_string") else None}
        return fake(token, method, path, params)
    monkeypatch.setattr(todoist, "_request", handler)
    fake.added = added
    app_settings.update(app.config["SETTINGS_PATH"], todoist_token="good-token", todoist_enabled=True,
                        todoist_project="p1", todoist_project_name="IT")
    return fake


def test_add_todo_from_a_ticket(app, client, gmail, fake_todoist):
    client.post("/devices/new", data={"asset_tag": "CB-494", "name": "Chromebook", "status": "In Service"})
    new_ticket(client, gmail)
    page = text(client.get("/helpdesk/1"))
    assert "Add to Todoist" in page and "Goes to IT" in page and 'value="#1 Projector in W401' in page
    resp = client.post("/helpdesk/todo/add", data={"content": "#1 Projector in W401", "due": "tomorrow",
                                                   "priority": "1", "ticket_id": "1", "next": "/helpdesk/1#todoist"})
    assert resp.headers["Location"].endswith("/helpdesk/1#todoist")
    body = fake_todoist.added[0]
    assert body["priority"] == 4 and body["due_string"] == "tomorrow" and body["project_id"] == "p1"
    assert "[Help desk ticket #1](http://10.0.0.5:5000/helpdesk/1)" in body["description"]
    assert "Grace Hopper" in body["description"] and "CB-494" in body["description"]
    assert "Added to Todoist: #1 Projector in W401" in text(client.get("/helpdesk/1"))


def test_add_todo_from_a_device_and_the_board(app, client, fake_todoist):
    client.post("/devices/new", data={"asset_tag": "AC-115", "name": "Printer", "status": "In Service",
                                      "serial_number": "XJ9"})
    page = text(client.get("/devices/1"))
    assert "Add a to-do for this device in Todoist" in page
    client.post("/helpdesk/todo/add", data={"content": "AC-115: replace toner", "device_id": "1", "priority": "4"})
    body = fake_todoist.added[0]
    assert body["priority"] == 1 and "due_string" not in body and "Serial XJ9" in body["description"]
    assert "Added to Todoist: AC-115: replace toner" in text(client.get("/devices/1"))
    live = text(client.get("/helpdesk/board/live"))
    assert 'class="todo-quick"' in live
    resp = client.post("/helpdesk/todo/add", data={"content": "Check the UPS", "due": "today", "js": "1"})
    assert resp.get_json()["task"]["content"] == "Check the UPS"
    fake_todoist.fail = "Couldn't reach Todoist (no internet)."
    resp = client.post("/helpdesk/todo/add", data={"content": "x", "js": "1"})
    assert resp.status_code == 502 and "Couldn't reach Todoist" in resp.get_json()["error"]
    resp = client.post("/helpdesk/todo/add", data={"content": "x", "next": "https://evil.example/"})
    assert resp.headers["Location"].endswith("/helpdesk/board")


def test_no_todoist_box_without_a_token(app, client, gmail):
    new_ticket(client, gmail)
    assert "Add to Todoist" not in text(client.get("/helpdesk/1"))
    resp = client.post("/helpdesk/todo/add", data={"content": "x", "js": "1"})
    assert resp.status_code == 502 and "isn't connected" in resp.get_json()["error"]
