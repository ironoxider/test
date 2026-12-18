"""Version 2.15: scan a device's barcode (or type its tag) and land on its page with its tickets."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_replies_close_html import app, client, db_for  # noqa: E402

FIXTURES = (app, client)


def seed(app):
    db = db_for(app)
    db.executescript("""
        INSERT INTO devices (asset_tag, name, serial_number) VALUES ('CB-494', 'Chromebook', 'NXH-QSA-0041');
        INSERT INTO devices (asset_tag, name, serial_number) VALUES ('LT-12', 'Teacher laptop', 'PF2ABC34');
        INSERT INTO devices (asset_tag, name, serial_number) VALUES ('LT-13', 'Spare laptop', NULL);
        INSERT INTO tickets (subject, status) VALUES ('Keys missing', 'Open');
        INSERT INTO tickets (subject, status) VALUES ('Cracked screen', 'Closed');
        INSERT INTO ticket_devices (ticket_id, device_id) VALUES (1, 1), (2, 1);
    """)
    db.commit()


def lands_on(client, code):
    r = client.get("/scan", query_string={"code": code})
    assert r.status_code == 302, code
    return r.headers["Location"]


def test_scan_page_opens(client):
    html = client.get("/scan").get_data(as_text=True)
    assert 'name="code"' in html and "autofocus" in html and "scan.js" in html
    assert 'href="/scan"' in client.get("/").get_data(as_text=True)  # in the top bar


def test_tag_found_loosely_and_open_tickets_shown(app, client):
    seed(app)
    for code in ("CB-494", "cb494", "cb 494", "Asset tag: CB-494"):
        assert lands_on(client, code).endswith("/devices/1")
    page = client.get("/devices/1").get_data(as_text=True)
    assert "Scanned" in page and "1 open ticket." in page and "Keys missing" in page


def test_serial_numbers_match(app, client):
    seed(app)
    assert lands_on(client, "NXHQSA0041").endswith("/devices/1")
    assert lands_on(client, "S/N: pf2abc34").endswith("/devices/2")
    assert lands_on(client, "1S20XWS0ABCDPF2ABC34").endswith("/devices/2")  # a label that holds more than the serial


def test_qr_link_to_a_device_page(app, client):
    seed(app)
    assert lands_on(client, "http://10.0.0.5:5000/devices/3").endswith("/devices/3")
    assert lands_on(client, "https://support.example.com/check?serial=PF2ABC34").endswith("/devices/2")


def test_not_found_offers_to_add_it(app, client):
    seed(app)
    html = client.get("/scan", query_string={"code": "ZZ-77"}).get_data(as_text=True)
    assert "Nothing in the inventory" in html and "/devices/new?asset_tag=ZZ-77" in html
    html = client.get("/scan", query_string={"code": "5CG1234XYZ"}).get_data(as_text=True)
    assert "/devices/new?serial_number=5CG1234XYZ" in html
    form = client.get("/devices/new?asset_tag=ZZ-77").get_data(as_text=True)
    assert 'value="ZZ-77"' in form


def test_several_matches_are_listed(app, client):
    seed(app)
    db = db_for(app)
    db.execute("INSERT INTO devices (asset_tag, name, serial_number) VALUES ('CB-495', 'Chromebook', 'nxh-qsa-0041')")
    db.commit()
    html = client.get("/scan", query_string={"code": "NXH-QSA-0041"}).get_data(as_text=True)
    assert "2 devices match" in html and "/devices/1" in html and "/devices/4" in html
