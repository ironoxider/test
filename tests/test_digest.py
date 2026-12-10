"""Version 2.9.6: the daily digest has this week so far and the to-do list, and can go to people
(e.g. a supervisor) who get nothing else."""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_settings  # noqa: E402
import mailsync  # noqa: E402
import todoist  # noqa: E402
from test_email import check, make_email  # noqa: E402
from test_replies_close_html import app, client, gmail, db_for, parse, plain  # noqa: E402
from test_todo_branding import FakeTodoist  # noqa: E402

FIXTURES = (app, client, gmail)  # pytest finds these by name
BOSS = "supervisor@thehudsonschool.org"


def utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def digests(gmail, address=BOSS):
    return [parse(raw) for raw, _ in gmail.sent
            if address in str(parse(raw)["To"]) and "Daily digest" in str(parse(raw)["Subject"])]


def setup_digest(client, extra=BOSS, **more):
    return client.post("/helpdesk/email", data={
        "mail_mailbox": "helpdesk-test@thehudsonschool.org", "mail_team": "rafael@thehudsonschool.org, it2@thehudsonschool.org",
        "notify_new": "1", "notify_replies": "1", "notify_sent": "1", "notify_closed": "1", "digest_enabled": "1",
        "digest_time": "07:30", "digest_extra": extra, **more}, follow_redirects=True)


def test_supervisor_gets_only_the_digest(app, client, gmail):
    setup_digest(client)
    cfg = app_settings.load(app.config["SETTINGS_PATH"])
    assert cfg["digest_extra"] == BOSS and cfg["digest_week"] is False and cfg["digest_todos"] is False
    gmail.deliver(make_email())
    check(client)
    client.post("/helpdesk/1/reply", data={"body": "On it."})
    client.post("/helpdesk/1/update", data={"status": "Closed"})
    assert not [raw for raw, _ in gmail.sent if BOSS in str(parse(raw)["To"])]  # no ticket emails
    client.post("/helpdesk/email/digest")
    digest = digests(gmail)[0]
    assert "rafael@thehudsonschool.org" in str(digest["To"]) and BOSS in str(digest["To"])
    assert str(digest["Subject"]).startswith("[Help Desk] Daily digest, ")
    assert "Replies to this email aren't read" in plain(digest)


def test_bad_digest_address_is_refused(app, client, gmail):
    page = setup_digest(client, extra="boss@").data.decode()
    assert "These digest addresses don" in page
    assert not app_settings.load(app.config["SETTINGS_PATH"]).get("digest_extra")


def test_digest_has_this_week_so_far(app, client, gmail):
    setup_digest(client, digest_week="1")
    db = db_for(app)
    now = datetime.now().astimezone()
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [  # subject, assigned, created, closed
        ("Projector lamp", "Rafael Ortiz", monday + timedelta(minutes=5), monday + timedelta(hours=3, minutes=5)),
        ("New staff account", "Rafael Ortiz", monday - timedelta(days=2), monday + timedelta(minutes=30)),
        ("Wifi in W401", None, monday + timedelta(minutes=10), None),
        ("Last week's printer", "IT Two", monday - timedelta(days=5), monday - timedelta(days=4)),
    ]
    for subject, who, created, closed in rows:
        db.execute("INSERT INTO tickets (subject, requester_name, assigned_to, status, created_at, closed_at)"
                   " VALUES (?, 'Grace Hopper', ?, ?, ?, ?)",
                   (subject, who, "Closed" if closed else "Open", utc(created), utc(closed) if closed else None))
    db.commit()
    client.post("/helpdesk/email/digest")
    text = plain(digests(gmail)[0])
    assert "2 opened and 2 closed since Monday" in text and "Closed by: Rafael Ortiz 2." in text
    assert "Projector lamp - Grace Hopper - Rafael Ortiz - took 3.0 hr" in text
    assert "New staff account" in text and "Last week's printer" not in text
    assert "OPEN TICKETS (1)" in text and "Wifi in W401" in text
    html = digests(gmail)[0].get_body(("html",)).get_content()
    assert "This week so far" in html and "Closed this week" in html


def test_digest_lists_the_todos(app, client, gmail, monkeypatch):
    setup_digest(client, digest_todos="1")
    monkeypatch.setattr(todoist, "_request", FakeTodoist())
    app_settings.update(app.config["SETTINGS_PATH"], todoist_token="good-token", todoist_project="p1",
                        todoist_show="today", todoist_limit=10)
    client.post("/helpdesk/email/digest")
    text = plain(digests(gmail)[0])
    assert "TO-DO LIST (3)" in text
    assert "[ ] Order Chromebook chargers (3 days overdue)" in text and "[ ] Replace toner in AC-115 printer (Today)" in text
    assert "Summer imaging plan" not in text and "Groceries" not in text
    # Turned off, or Todoist not set up: no to-do section.
    setup_digest(client)
    client.post("/helpdesk/email/digest")
    assert "TO-DO LIST" not in plain(digests(gmail)[-1])


def test_todoist_trouble_is_mentioned_not_fatal(app, client, gmail, monkeypatch):
    setup_digest(client, digest_todos="1")
    fake = FakeTodoist()
    fake.fail = "Couldn't reach Todoist (no internet)."
    monkeypatch.setattr(todoist, "_request", fake)
    app_settings.update(app.config["SETTINGS_PATH"], todoist_token="good-token")
    client.post("/helpdesk/email/digest")
    assert "Todoist couldn't be read: Couldn't reach Todoist (no internet)." in plain(digests(gmail)[0])


def test_replies_to_the_digest_are_not_tickets(app, client, gmail):
    setup_digest(client)
    client.post("/helpdesk/email/digest")
    gmail.deliver(make_email(subject="Re: [Help Desk] Daily digest, Thursday, December 10: 0 open, 0 new",
                             body="Thanks, looks good.", sender=f"Boss <{BOSS}>", msg_id="<d1@x>"), thread="t-digest")
    check(client)
    assert db_for(app).execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0


def test_duration_text():
    assert mailsync.duration_text(0.2) == "12 min" and mailsync.duration_text(5) == "5.0 hr"
    assert mailsync.duration_text(30) == "30 hr" and mailsync.duration_text(96) == "4 days"
