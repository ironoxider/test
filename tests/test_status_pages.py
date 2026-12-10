"""Version 2.10: status pages for staff, on an address that shows nothing else."""

import os
import re
import sys

from werkzeug.test import Client

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_settings  # noqa: E402
import statuspages  # noqa: E402
from test_email import check, make_email  # noqa: E402
from test_replies_close_html import app, client, gmail, db_for, plain, to_requester  # noqa: E402

FIXTURES = (app, client, gmail)  # pytest finds these by name
STAFF = {"REMOTE_ADDR": "10.20.30.40"}  # a teacher's laptop on the school Wi-Fi


def turn_on(app, **more):
    app_settings.update(app.config["SETTINGS_PATH"], status_enabled=True, status_address="10.0.9.5",
                        status_port=8080, **more)


def status_link(gmail):
    found = re.search(r"\((http://10\.0\.9\.5:8080/status/[\w-]+)\)|(http://10\.0\.9\.5:8080/status/[\w-]+)",
                      plain(to_requester(gmail)[0]))
    return found.group(1) or found.group(2)


def test_confirmation_has_a_private_status_link(app, client, gmail):
    turn_on(app)
    gmail.deliver(make_email())
    check(client)
    link = status_link(gmail)
    token = link.rsplit("/", 1)[1]
    assert len(token) >= 20
    assert db_for(app).execute("SELECT status_token FROM tickets").fetchone()[0] == token
    html = to_requester(gmail)[0].get_body(("html",)).get_content()
    assert f'href="{link}"' in html and "see where it stands" in html


def test_status_page_shows_only_what_the_requester_knows(app, client, gmail):
    turn_on(app)
    app_settings.update(app.config["SETTINGS_PATH"], mail_team="rafael@thehudsonschool.org")
    gmail.deliver(make_email())
    check(client)
    path = "/status/" + status_link(gmail).rsplit("/", 1)[1]
    client.post("/helpdesk/1/note", data={"body": "Lamp is dead; spare in closet B.", "author": "Rafael Ortiz"})
    client.post("/helpdesk/1/update", data={"assigned_to": "Rafael Ortiz", "status": "Open"})
    page = client.get(path, environ_base=STAFF)  # from another computer, with phone access off
    assert page.status_code == 200
    text = page.data.decode()
    assert "Projector in W401 won&#39;t turn on" in text and "We're working on it." in text
    assert 'class="current"' in text or "current" in text
    for secret in ("Rafael", "spare in closet", "CB-494", "#1", "Grace", "ghopper", "Help Desk</a>", "Settings"):
        assert secret not in text, secret
    assert page.headers["Cache-Control"] == "no-store" and page.headers["X-Robots-Tag"] == "noindex"
    client.post("/helpdesk/1/reply", data={"body": "Swapped the lamp.", "then": "Closed"})
    text = client.get(path, environ_base=STAFF).data.decode()
    assert "Done." in text and "We replied by email" in text and "Swapped the lamp" not in text


def test_wrong_or_missing_links_and_switched_off(app, client, gmail):
    turn_on(app)
    gmail.deliver(make_email())
    check(client)
    path = "/status/" + status_link(gmail).rsplit("/", 1)[1]
    assert client.get("/status/not-a-real-token-at-all", environ_base=STAFF).status_code == 404
    assert client.get("/status/x", environ_base=STAFF).status_code == 404
    app_settings.update(app.config["SETTINGS_PATH"], status_enabled=False)
    assert client.get(path, environ_base=STAFF).status_code == 404


def test_status_address_serves_nothing_else(app, client, gmail):
    turn_on(app)
    gmail.deliver(make_email())
    check(client)
    path = "/status/" + status_link(gmail).rsplit("/", 1)[1]
    door = Client(statuspages.StatusOnly(app))
    resp = door.get(path, environ_base=STAFF)
    assert resp.status_code == 200 and b"Your request" in resp.data
    assert door.get("/static/style.css", environ_base=STAFF).status_code == 200
    for other in ("/", "/helpdesk/", "/helpdesk/1", "/settings", "/backup/download", "/helpdesk/board/live",
                  "/devices/1", "/helpdesk/1/files/1"):
        resp = door.get(other, environ_base=STAFF)
        assert resp.status_code == 404 and b"only shows help desk request status pages" in resp.data, other
    # Even with phone access on, the status door doesn't open the app.
    app_settings.update(app.config["SETTINGS_PATH"], allow_network=True)
    assert door.get("/helpdesk/", environ_base=STAFF).status_code == 404
    # The IT side still turns other computers away while phone access is off.
    app_settings.update(app.config["SETTINGS_PATH"], allow_network=False)
    assert client.get("/helpdesk/", environ_base=STAFF).status_code == 403


def test_status_setup_page(app, client):
    resp = client.post("/helpdesk/status-pages", data={"status_enabled": "1", "status_in_ack": "1",
                                                       "status_address": "10.0.9.5", "status_port": "8080",
                                                       "it_address": "10.0.1.5"}, follow_redirects=True)
    assert "open it again" in resp.data.decode()
    cfg = app_settings.load(app.config["SETTINGS_PATH"])
    assert cfg["status_address"] == "10.0.9.5" and cfg["it_address"] == "10.0.1.5" and cfg["status_enabled"]
    bad = client.post("/helpdesk/status-pages", data={"status_address": "wifi"}, follow_redirects=True).data.decode()
    assert "isn&#39;t an IP address" in bad
    same = client.post("/helpdesk/status-pages", data={"status_address": "10.0.9.5", "it_address": "10.0.9.5"},
                       follow_redirects=True).data.decode()
    assert "two different addresses" in same
    assert client.get("/helpdesk/status-pages", environ_base=STAFF).status_code == 403
    page = client.get("/helpdesk/status-pages").data.decode()
    assert "http://10.0.9.5:8080/status/" in page and "Status pages" in client.get("/helpdesk/").data.decode()


def test_link_base_override_and_placeholder(app, client, gmail):
    turn_on(app, status_link_base="https://helpdesk.thehudsonschool.org/")
    client.post("/helpdesk/email", data={"mail_mailbox": "helpdesk-test@thehudsonschool.org", "mail_auto_reply": "1",
                                         "mail_ack_template": "Got it, {first_name}. Status: {status_link}"})
    gmail.deliver(make_email())
    check(client)
    body = plain(to_requester(gmail)[0])
    assert body.startswith("Got it, Grace. Status: https://helpdesk.thehudsonschool.org/status/")
    assert body.count("/status/") == 1  # not added a second time
