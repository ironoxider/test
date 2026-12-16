"""Version 2.14: importing systems (e.g. access points) from a CSV, and "show on the board only while down"."""

import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import systemimport as si  # noqa: E402
from test_systems import Switch, add, app, client, rounds  # noqa: E402

FIXTURES = (app, client)  # pytest finds these by name
APS = """Name,MAC Address,IP Address,Model,Location
W1-AP-01,aa:bb:cc:00:00:01,10.20.1.11,U6-Pro,Willow 1st fl hallway
W1-AP-02,aa:bb:cc:00:00:02,10.20.1.12,U6-Pro,W104
W2-AP-01,aa:bb:cc:00:00:03,10.20.1.21,U6-LR,Willow 2nd fl
W2-AP-02,aa:bb:cc:00:00:04,,U6-LR,W212 (not adopted)
W3-AP-01,aa:bb:cc:00:00:05,10.20.1.11,U6-Pro,duplicate IP
"""


def monitors(app):
    with app.app_context():
        import app as core
        return [dict(r) for r in core.get_db().execute("SELECT * FROM monitors ORDER BY id")]


def test_guessing_columns():
    headings, rows = si.read(APS.encode())
    assert headings[2] == "IP Address" and len(rows) == 5
    assert si.guess(headings, rows) == {"name": 0, "address": 2}
    # Semicolons, other headings, an address found by its values.
    headings, rows = si.read("Device;Where;Mgmt\nCore switch;Closet;10.0.0.2\n".encode())
    assert si.guess(headings, rows) == {"name": 0, "address": 2}
    planned = si.plan({"10.20.1.12"}, *si.read(APS.encode()), 0, 2, [3, 4], prefix="Willow ")
    assert [p["skip"] for p in planned] == [None, "already on the list", None, "no address", "same address as another row"]
    assert planned[0] == {"name": "Willow W1-AP-01", "target": "10.20.1.11",
                          "notes": "Model: U6-Pro; Location: Willow 1st fl hallway", "skip": None}


def test_import_flow(app, client):
    page = client.post("/helpdesk/systems/import", data={"file": (io.BytesIO(APS.encode()), "aps.csv")},
                       content_type="multipart/form-data").data.decode()
    assert "3 to add, 2 left out" in page and "Left out: no address" in page and "Left out: same address as another row" in page
    assert 'value="2" selected>IP Address' in page and "W1-AP-01" in page
    assert 'name="notes" value="3" checked' in page and 'name="notes" value="4" checked' in page  # model, location
    assert 'name="notes" value="1" checked' in page  # MAC
    resp = client.post("/helpdesk/systems/import", data={
        "step": "preview", "add": "1", "csv": APS, "name": "0", "address": "2", "notes": ["4"], "kind": "ping", "board": "down",
        "failures": "3", "prefix": ""}, follow_redirects=True)
    assert "Added 3 systems (2 rows left out)" in resp.data.decode()
    rows = monitors(app)
    assert [r["name"] for r in rows] == ["W1-AP-01", "W1-AP-02", "W2-AP-01"]
    assert all(r["board"] == "down" and r["critical"] == 0 and r["failures"] == 3 and r["kind"] == "ping" for r in rows)
    assert rows[1]["notes"] == "Location: W104"
    # Importing the same file again adds nothing.
    again = client.post("/helpdesk/systems/import", data={"step": "preview", "add": "1", "csv": APS, "name": "0", "address": "2"},
                        follow_redirects=True).data.decode()
    assert "Nothing to add" in again and len(monitors(app)) == 3


def test_port_check_and_bad_files(app, client):
    client.post("/helpdesk/systems/import", data={"step": "preview", "add": "1", "csv": APS, "name": "0", "address": "2",
                                                  "kind": "tcp", "port": "443", "critical": "1", "board": "always"})
    rows = monitors(app)
    assert len(rows) == 3 and all(r["port"] == 443 and r["critical"] == 1 and r["board"] == "always" for r in rows)
    bad = client.post("/helpdesk/systems/import", data={"file": (io.BytesIO(b"just one line"), "x.csv")},
                      content_type="multipart/form-data")
    assert bad.status_code == 400 and "headings" in bad.data.decode()
    assert client.get("/helpdesk/systems/import", environ_base={"REMOTE_ADDR": "10.9.9.9"}).status_code == 403


def test_board_only_while_down(app, client):
    add(client, name="Core switch", target="10.0.0.2")
    client.post("/helpdesk/systems/import", data={"step": "preview", "add": "1", "csv": APS, "name": "0", "address": "2", "board": "down"})
    switch = Switch()
    rounds(app, switch)
    live = client.get("/helpdesk/board/live").data.decode()
    assert "Core switch" in live and "W1-AP-01" not in live
    assert "4 of 4 systems up" in live  # still counted
    switch.up["W1-AP-01"] = False
    rounds(app, switch, n=3)
    live = client.get("/helpdesk/board/live").data.decode()
    assert "W1-AP-01" in live and "W1-AP-02" not in live
    # The edit form offers the choice.
    form = client.get(f"/helpdesk/systems/{monitors(app)[1]['id']}/edit").data.decode()
    assert "Only while it&#39;s down" in form or "Only while it's down" in form
