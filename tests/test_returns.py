"""Version 2.16: collections, e.g. the end-of-year Chromebook return."""

import csv
import email
import email.policy
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_replies_close_html import app, client, db_for, gmail  # noqa: E402

FIXTURES = (app, client, gmail)


def seed(app):
    db = db_for(app)
    db.executescript("""
        INSERT INTO locations (name) VALUES ('Room 204'), ('Tech Office');
        INSERT INTO devices (asset_tag, name, category, serial_number, status, assigned_to, location_id)
            VALUES ('CB-1', 'Chromebook', 'Chromebook', 'SN0001AA', 'In Service', 'Ana Student', 1),
                   ('CB-2', 'Chromebook', 'Chromebook', 'SN0002BB', 'In Service', 'Ben Student', 1),
                   ('CB-3', 'Chromebook', 'Chromebook', 'SN0003CC', 'In Storage', NULL, 2),
                   ('LT-1', 'Teacher laptop', 'Laptop', 'SN0004DD', 'In Service', 'Ms. Teacher', 1),
                   ('CB-4', 'Chromebook', 'Chromebook', 'SN0005EE', 'Lost', 'Cal Student', 1);
    """)
    db.commit()


def start(client, **form):
    data = {"name": "End of year 2027", "category": "Chromebook", "good_status": "In Storage",
            "damaged_status": "In Repair", "location_id": "2"}
    data.update(form)
    r = client.post("/collections/new", data=data)
    assert r.status_code == 302
    return r.headers["Location"].rsplit("/", 1)[1]


def scan(client, cid, code):
    r = client.post(f"/collections/{cid}/scan", data={"code": code, "view": "out"})
    assert r.status_code == 302
    return r.headers["Location"]


def device(app, tag):
    return db_for(app).execute("SELECT * FROM devices WHERE asset_tag = ?", (tag,)).fetchone()


def test_start_lists_assigned_chromebooks_only(app, client):
    seed(app)
    cid = start(client)
    page = client.get(f"/collections/{cid}").get_data(as_text=True)
    assert "Ana Student" in page and "Ben Student" in page
    assert "Ms. Teacher" not in page and "Cal Student" not in page  # a laptop, and a lost Chromebook
    assert "End of year" in client.get("/collections/").get_data(as_text=True)
    assert "Collect devices back" in client.get("/scan").get_data(as_text=True)


def test_scan_returns_device_to_the_pool(app, client):
    seed(app)
    cid = start(client)
    assert "result=returned" in scan(client, cid, "cb1")
    d = device(app, "CB-1")
    assert d["assigned_to"] is None and d["status"] == "In Storage" and d["location_id"] == 2
    history = [r["new_value"] for r in db_for(app).execute("SELECT * FROM device_history WHERE device_id = ?", (d["id"],))]
    assert "Returned by Ana Student · End of year 2027" in history
    page = client.get(f"/collections/{cid}?view=out&result=returned&last={d['id']}").get_data(as_text=True)
    assert "returned" in page and "Ana Student" in page and "Damaged? Mark it here" in page
    assert ">1</strong><span>Still out" in page
    view = client.get(f"/devices/{d['id']}").get_data(as_text=True)
    assert "Returned by Ana Student · End of year 2027" in view


def test_scanned_twice_and_not_on_the_list(app, client):
    seed(app)
    cid = start(client)
    scan(client, cid, "CB-1")
    assert "result=again" in scan(client, cid, "CB-1")
    assert "result=unexpected" in scan(client, cid, "CB-3")  # a spare: still put away, flagged
    assert "result=missing" in scan(client, cid, "ZZ-9")
    counts = client.get(f"/collections/{cid}").get_data(as_text=True)
    assert "1 more not on the list" in counts


def damage(client, cid, device_id, kinds, note=""):
    r = client.post(f"/collections/{cid}/items/{device_id}/damage", data={"damage": kinds, "note": note})
    assert r.status_code == 302


def test_damaged_is_noted_without_a_ticket(app, client):
    seed(app)
    cid = start(client)
    scan(client, cid, "CB-2")
    d = device(app, "CB-2")
    damage(client, cid, d["id"], ["Cracked screen", "Keyboard or trackpad"], "Corner hit")
    db = db_for(app)
    assert db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0  # no ticket per device
    assert device(app, "CB-2")["status"] == "In Repair"
    assert "Damaged at return: Cracked screen, Keyboard or trackpad (Corner hit) · End of year 2027" in \
        client.get(f"/devices/{d['id']}").get_data(as_text=True)
    page = client.get(f"/collections/{cid}?view=damaged").get_data(as_text=True)
    assert "Corner hit" in page and "Cracked screen" in page
    # Not damaged after all: back to In Storage.
    client.post(f"/collections/{cid}/items/{d['id']}/good", data={})
    assert device(app, "CB-2")["status"] == "In Storage"


def test_finish_sends_one_report(app, client, gmail):
    seed(app)
    cid = start(client)
    scan(client, cid, "CB-1")
    scan(client, cid, "CB-2")
    damage(client, cid, device(app, "CB-2")["id"], ["Cracked screen"], "Corner hit")
    r = client.post(f"/collections/{cid}/finish", data={}, follow_redirects=True)
    assert "Report emailed to the IT team" in r.get_data(as_text=True)
    db = db_for(app)
    tickets = db.execute("SELECT * FROM tickets").fetchall()
    assert len(tickets) == 1
    t = tickets[0]
    assert t["subject"] == "Return report: End of year 2027" and t["requester_email"] is None
    assert t["category"] == "Return damage" and t["source"] == "collection"
    linked = [r[0] for r in db.execute("SELECT d.asset_tag FROM ticket_devices td JOIN devices d ON d.id = td.device_id")]
    assert linked == ["CB-2"]
    description = db.execute("SELECT body FROM ticket_messages WHERE kind = 'description'").fetchone()[0]
    assert "1 returned" not in description and "2 returned, 1 damaged, 0 still out" in description
    assert "CB-2 · Ben Student · Cracked screen (Corner hit)" in description
    # One email, to the team only, with the CSV attached.
    assert len(gmail.sent) == 1
    msg = email.message_from_bytes(gmail.sent[0][0], policy=email.policy.default)
    assert "Return report: End of year 2027" in msg["Subject"] and "1 damaged" in msg["Subject"]
    assert "student" not in msg["To"].lower() and "rafael@thehudsonschool.org" in msg["To"]
    files = [p for p in msg.iter_attachments()]
    assert len(files) == 1 and files[0].get_filename() == "end-of-year-2027.csv"
    content = files[0].get_content()
    assert "Ben Student" in (content if isinstance(content, str) else content.decode("utf-8-sig"))
    html = msg.get_body(("html",)).get_content()
    assert "Ben Student" in html and "Still out (0)" in html
    # Sending it again updates the same ticket (a note), no second ticket.
    client.post(f"/collections/{cid}/report", data={})
    assert db_for(app).execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1
    assert len(gmail.sent) == 2


def test_report_without_email_still_saves_the_ticket(app, client):
    seed(app)
    cid = start(client)
    r = client.post(f"/collections/{cid}/report", data={}, follow_redirects=True)
    assert "the email wasn&#39;t sent" in r.get_data(as_text=True)
    assert db_for(app).execute("SELECT subject FROM tickets").fetchone()[0] == "Return report: End of year 2027"


def test_undo_puts_it_back(app, client):
    seed(app)
    cid = start(client)
    scan(client, cid, "CB-1")
    d = device(app, "CB-1")
    client.post(f"/collections/{cid}/items/{d['id']}/undo", data={})
    d = device(app, "CB-1")
    assert d["assigned_to"] == "Ana Student" and d["status"] == "In Service" and d["location_id"] == 1
    assert ">2</strong><span>Still out" in client.get(f"/collections/{cid}").get_data(as_text=True)


def test_csv_and_finish(app, client):
    seed(app)
    db = db_for(app)
    db.execute("UPDATE devices SET assigned_to = '=HYPERLINK(1)' WHERE asset_tag = 'CB-2'")
    db.commit()
    cid = start(client)
    scan(client, cid, "CB-1")
    rows = list(csv.reader(io.StringIO(client.get(f"/collections/{cid}/export.csv?view=all").get_data(as_text=True))))
    assert rows[0][:6] == ["\ufeffAsset tag", "Name", "Model", "Serial number", "Assigned to", "Result"]
    by_tag = {r[0]: r for r in rows[1:]}
    assert by_tag["CB-1"][5] == "Returned" and by_tag["CB-2"][5] == "Still out"
    assert by_tag["CB-2"][4] == "'=HYPERLINK(1)"  # not run as a formula
    client.post(f"/collections/{cid}/finish", data={})  # no mailbox here: the report is just a ticket
    assert "Finished" in client.get(f"/collections/{cid}").get_data(as_text=True)
    scan(client, cid, "CB-2")
    assert device(app, "CB-2")["assigned_to"] == "=HYPERLINK(1)"  # finished: scans change nothing
