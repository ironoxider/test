"""Version 2.9: the team hears about IT's replies to requesters and about closed tickets; the seal in
the signature is an inline picture."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_settings  # noqa: E402
from test_email import check, make_email  # noqa: E402
from test_replies_close_html import (app, client, gmail, db_for, new_ticket, parse, plain,  # noqa: E402
                                     team_reply, to_requester)

FIXTURES = (app, client, gmail)  # pytest finds these by name

IT2 = "it2@thehudsonschool.org"


def team_mail(gmail, address=IT2, label=None):
    """Emails to one team member (optionally only those whose subject has `label`)."""
    found = [parse(raw) for raw, _ in gmail.sent if address in str(parse(raw)["To"])]
    return [m for m in found if label is None or label in str(m["Subject"])]


def test_seal_is_an_inline_picture(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "On my way."})
    logo = [p for p in to_requester(gmail)[-1].walk() if p.get_content_type() == "image/png"][0]
    assert logo.get_content_disposition() == "inline" and logo["Content-ID"] == "<hudson-logo>"


def test_reply_from_the_ticket_page_is_copied_to_the_team(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "Swapping the **lamp** at 2.", "author": "Rafael Ortiz"})
    for address in ("rafael@thehudsonschool.org", IT2):  # from the page only the name is known
        copy = team_mail(gmail, address, "Reply sent on ticket #1")
        assert len(copy) == 1
    body = plain(copy[0])
    assert "Rafael Ortiz replied to Grace Hopper: #1 Projector in W401 won't turn on" in body
    assert "Swapping the lamp at 2." in body and "**" not in body
    kinds = [r[0] for r in db_for(app).execute("SELECT kind FROM ticket_messages ORDER BY id")]
    assert kinds[-1] == "notify" and "reply" in kinds


def test_team_email_reply_is_copied_to_the_others_only(app, client, gmail):
    new_ticket(client, gmail)
    team_reply(gmail, "I'll swap it today.")
    check(client)
    assert plain(to_requester(gmail)[-1]).startswith("I'll swap it today.")
    assert len(team_mail(gmail, IT2, "Reply sent")) == 1
    assert not team_mail(gmail, "rafael@thehudsonschool.org", "Reply sent")  # he wrote it


def test_requester_reply_still_goes_to_the_team(app, client, gmail):
    new_ticket(client, gmail)
    gmail.deliver(make_email(subject="Re: Projector", body="Still dark.", msg_id="<a2@x>"))
    check(client)
    for address in ("rafael@thehudsonschool.org", IT2):
        assert "Still dark." in plain(team_mail(gmail, address, "Reply on ticket #1")[0])


def test_closing_tells_the_team_what_the_requester_was_told(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/update", data={"status": "Closed"})
    closed = team_mail(gmail, IT2, "Closed ticket #1")
    assert len(closed) == 1
    body = plain(closed[0])
    assert "Ticket closed" not in body and "Someone in IT closed the ticket: #1" in body
    assert "The requester was emailed:" in body and "We've closed ticket #1" in body


def test_close_with_a_note_or_without_email(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/note", data={"body": "Lamp replaced.", "author": "Rafael Ortiz", "close": "1",
                                          "notify_close_shown": "1"})  # closing email unticked
    body = plain(team_mail(gmail, IT2, "Closed ticket #1")[0])
    assert "Rafael Ortiz closed the ticket" in body and "Note: Lamp replaced." in body
    assert "The requester wasn't emailed." in body


def test_reply_that_closes_sends_the_team_one_email(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "Fixed, closing this.", "then": "Closed"})
    assert not team_mail(gmail, IT2, "Reply sent")
    body = plain(team_mail(gmail, IT2, "Closed ticket #1")[0])
    assert "Their last reply to the requester:\n\nFixed, closing this." in body


def test_close_command_by_email(app, client, gmail):
    new_ticket(client, gmail)
    team_reply(gmail, "Done. #close")
    check(client)
    assert len(team_mail(gmail, IT2, "Closed ticket #1")) == 1
    assert not team_mail(gmail, IT2, "Reply sent")  # the closing notice includes the reply
    assert not team_mail(gmail, "rafael@thehudsonschool.org", "Closed")
    assert "Their last reply to the requester:\n\nDone." in plain(team_mail(gmail, IT2, "Closed")[0])


def test_team_copies_can_be_turned_off(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/email", data={"mail_mailbox": "helpdesk-test@thehudsonschool.org",
                                         "mail_team": "rafael@thehudsonschool.org, it2@thehudsonschool.org",
                                         "notify_new": "1", "notify_replies": "1", "digest_time": "07:30"})
    cfg = app_settings.load(app.config["SETTINGS_PATH"])
    assert cfg["notify_sent"] is False and cfg["notify_closed"] is False
    client.post("/helpdesk/1/reply", data={"body": "Hi."})
    client.post("/helpdesk/1/update", data={"status": "Closed"})
    assert not team_mail(gmail, IT2, "Reply sent") and not team_mail(gmail, IT2, "Closed")


def test_replying_to_a_copy_still_works(app, client, gmail):
    new_ticket(client, gmail)
    client.post("/helpdesk/1/reply", data={"body": "Swapping it."})
    copy_id = team_mail(gmail, IT2, "Reply sent")[0]["Message-ID"]
    gmail.deliver(make_email(subject="Re: [Help Desk] Reply sent on ticket #1", body="Thanks, I'll help. #note",
                             sender="IT Two <it2@thehudsonschool.org>", msg_id="<c1@x>", in_reply_to=copy_id),
                  thread="t-copy")
    check(client)
    note = db_for(app).execute("SELECT author, body FROM ticket_messages WHERE kind = 'note'").fetchone()
    assert tuple(note) == ("IT Two", "Thanks, I'll help.")
