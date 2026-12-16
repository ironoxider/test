"""The systems monitor (monitor.py): checks, going down and coming back, the light, emails and the board."""

import email
import http.server
import os
import socket
import struct
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app_settings  # noqa: E402
import gmail_api  # noqa: E402
import mailsync  # noqa: E402
import monitor  # noqa: E402
from app import create_app  # noqa: E402
from test_email import FakeGmail, MAILBOX  # noqa: E402

PHONE = {"REMOTE_ADDR": "192.0.2.50"}
TEAM = "rafael@thehudsonschool.org"


@pytest.fixture
def app(tmp_path):
    return create_app({"TESTING": True, "DATABASE": str(tmp_path / "t.db")})


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def gmail(app, monkeypatch):
    fake = FakeGmail()
    gmail_api.save_secrets(os.path.dirname(app.config["DATABASE"]),
                           {"client_id": "i", "client_secret": "s", "refresh_token": "r"})
    app_settings.update(app.config["SETTINGS_PATH"], mail_mailbox=MAILBOX, mail_team=TEAM)
    monkeypatch.setattr(mailsync, "get_client", lambda: fake)
    return fake


class Switch:
    """A checker that answers whatever the test says, per system name."""

    def __init__(self):
        self.up = {}

    def __call__(self, m, want_cert=False):
        if self.up.get(m["name"], True):
            return monitor._result(True, 12.0)
        return monitor._result(False, error="no answer within 5 s")


def add(client, **form):
    data = {"name": "File server", "kind": "tcp", "target": "10.0.0.5", "port": "445", "interval_s": "60",
            "timeout_s": "5", "failures": "2", "critical": "1", "enabled": "1"} | form
    return client.post("/helpdesk/systems/new", data=data)


def rounds(app, switch, n=1, **kw):
    out = []
    with app.app_context():
        for _ in range(n):
            out += monitor.run_due(force=True, checker=switch, **kw)
    return out


def light(client):
    return client.get("/helpdesk/light/status").get_json()


def row(app, name="File server"):
    with app.app_context():
        import app as core
        return dict(core.get_db().execute("SELECT * FROM monitors WHERE name = ?", (name,)).fetchone())


@pytest.fixture
def quiet_checks(monkeypatch):
    """Saving a system checks it at once; keep that off the network in these tests."""
    monkeypatch.setattr(monitor, "run_check", lambda m, want_cert=False: monitor._result(True, 1.0))
    real = monitor.run_due

    def run_due(force=False, only=None, checker=None):
        return real(force, only, checker or Switch())
    monkeypatch.setattr(monitor, "run_due", run_due)
    return real


# ------------------------------------------------------------------ going down and coming back


def test_down_after_failures_in_a_row_then_back_up(app, client, gmail, quiet_checks):
    add(client)
    switch = Switch()
    rounds(app, switch)
    assert row(app)["status"] == "up"
    switch.up["File server"] = False
    assert rounds(app, switch) == []                     # one failure: not down yet
    assert row(app)["status"] == "up"
    changes = rounds(app, switch)
    assert [(m["name"], s) for m, s, _ in changes] == [("File server", "down")]
    r = row(app)
    assert r["status"] == "down" and r["alerted_at"] and "no answer" in r["last_error"]
    assert len(gmail.sent) == 1
    msg = email.message_from_bytes(gmail.sent[0][0] if isinstance(gmail.sent[0], tuple) else gmail.sent[0])
    assert msg["Subject"] == "[Help Desk] DOWN: File server" and msg["To"] == TEAM
    assert "10.0.0.5 port 445" in msg.get_payload(decode=True).decode()

    switch.up["File server"] = True
    changes = rounds(app, switch)
    assert [(m["name"], s) for m, s, _ in changes] == [("File server", "up")]
    assert changes[0][2].startswith("down for ")
    assert row(app)["status"] == "up" and row(app)["alerted_at"] is None
    assert len(gmail.sent) == 2
    raw = gmail.sent[1][0] if isinstance(gmail.sent[1], tuple) else gmail.sent[1]
    assert email.message_from_bytes(raw)["Subject"] == "[Help Desk] Back up: File server"


def test_several_down_at_once_is_one_email(app, client, gmail, quiet_checks):
    add(client)
    add(client, name="Domain controller", target="10.0.0.2", port="389")
    switch = Switch()
    rounds(app, switch)
    switch.up = {"File server": False, "Domain controller": False}
    rounds(app, switch, n=2)
    assert len(gmail.sent) == 1
    raw = gmail.sent[0][0] if isinstance(gmail.sent[0], tuple) else gmail.sent[0]
    assert "Domain controller" in email.message_from_bytes(raw)["Subject"]
    assert "File server" in email.message_from_bytes(raw)["Subject"]


def test_emails_can_be_turned_off(app, client, gmail, quiet_checks):
    add(client, failures="1")
    client.post("/helpdesk/systems/settings", data={"light_monitor": "1", "monitor_cert_days": "14"})
    switch = Switch()
    rounds(app, switch)
    switch.up["File server"] = False
    rounds(app, switch)
    assert row(app)["status"] == "down" and gmail.sent == []


def test_first_check_failing_reports_down_without_a_back_up(app, client, gmail, quiet_checks):
    add(client, failures="1")
    switch = Switch()
    switch.up["File server"] = False
    rounds(app, switch)
    assert row(app)["status"] == "down"


# ------------------------------------------------------------------ the office light and the board


def test_light_comes_on_for_critical_systems_and_silence_turns_it_off(app, client, quiet_checks):
    add(client, failures="1")
    add(client, name="Printer", target="10.0.0.30", port="9100", failures="1", critical="")
    switch = Switch()
    rounds(app, switch)
    assert light(client)["light"] is False
    switch.up["Printer"] = False
    rounds(app, switch)
    state = light(client)
    assert state["light"] is False and state["systems_down"] == ["Printer"]   # not critical
    switch.up["File server"] = False
    rounds(app, switch)
    state = light(client)
    assert state["light"] is True and state["reason"] == "system" and state["systems"] == ["File server"]
    assert state["reason_text"] == "System down"
    assert client.post("/helpdesk/light/ack").get_json()["light"] is False
    app_settings.update(app.config["SETTINGS_PATH"], light_ack_at="2000-01-01 00:00:00")  # silenced a while ago
    # Back up, then down again: the light comes on again.
    switch.up["File server"] = True
    rounds(app, switch)
    switch.up["File server"] = False
    rounds(app, switch)
    assert light(client)["light"] is True


def test_light_option_off(app, client, quiet_checks):
    add(client, failures="1")
    app_settings.update(app.config["SETTINGS_PATH"], light_monitor=False)
    switch = Switch()
    switch.up["File server"] = False
    rounds(app, switch, n=2)
    assert light(client)["light"] is False and light(client)["systems_down"] == ["File server"]


def test_board_shows_systems_and_the_down_banner(app, client, quiet_checks):
    add(client, failures="1")
    add(client, name="Internet", kind="http", target="https://www.google.com", port="")
    switch = Switch()
    rounds(app, switch)
    page = client.get("/helpdesk/board/live").data.decode()
    assert 'class="board-systems"' in page and "Internet" in page and "12 ms" in page
    assert "board-down" not in page and 'data-down=""' in page
    switch.up["File server"] = False
    rounds(app, switch)
    page = client.get("/helpdesk/board/live").data.decode()
    fs_id = row(app)["id"]
    assert "1 system down" in page and f'data-down="{fs_id}"' in page and "no answer within 5 s" in page
    assert "System down" in page     # the light's line, with Silence
    # The nav shows it on every page.
    assert "1 down" in client.get("/helpdesk/systems/").data.decode()
    # And it's in the JSON.
    data = client.get("/helpdesk/systems/status.json").get_json()
    assert data["down"] == ["File server"]


def test_board_without_systems_shows_no_strip(client):
    page = client.get("/helpdesk/board/live").data.decode()
    assert "board-systems" not in page and "board-down" not in page


# ------------------------------------------------------------------ the pages


def test_add_validates_and_edit_resets_state(app, client, quiet_checks):
    resp = add(client, kind="tcp", port="")
    assert resp.status_code == 400 and "needs a port" in resp.data.decode()
    resp = add(client, kind="http", target="ftp://x")
    assert resp.status_code == 400
    assert add(client, failures="1").status_code == 302
    switch = Switch()
    switch.up["File server"] = False
    rounds(app, switch)
    assert row(app)["status"] == "down"
    r = row(app)
    # Pointing it somewhere else starts over.
    client.post(f"/helpdesk/systems/{r['id']}/edit", data={
        "name": "File server", "kind": "tcp", "target": "10.0.0.6", "port": "445", "failures": "1",
        "critical": "1", "enabled": "1"})
    assert row(app)["target"] == "10.0.0.6" and row(app)["status"] == "up"  # checked once on save (quiet_checks)


def test_http_address_without_scheme_gets_one(app, client, quiet_checks):
    add(client, name="Wiki", kind="http", target="wiki.local/home", port="")
    assert row(app, "Wiki")["target"] == "http://wiki.local/home" and row(app, "Wiki")["port"] is None


def test_pause_and_delete(app, client, quiet_checks):
    add(client, failures="1")
    r = row(app)
    switch = Switch()
    switch.up["File server"] = False
    rounds(app, switch)
    client.post(f"/helpdesk/systems/{r['id']}/edit", data={
        "name": "File server", "kind": "tcp", "target": "10.0.0.5", "port": "445", "failures": "1", "critical": "1"})
    assert row(app)["enabled"] == 0 and row(app)["status"] == "unknown"
    assert rounds(app, switch) == []        # paused systems aren't checked
    assert light(client)["light"] is False
    client.post(f"/helpdesk/systems/{r['id']}/delete")
    with app.app_context():
        import app as core
        assert core.get_db().execute("SELECT COUNT(*) FROM monitors").fetchone()[0] == 0


def test_editing_is_only_on_this_computer(app, client):
    app_settings.update(app.config["SETTINGS_PATH"], allow_network=True)
    assert client.get("/helpdesk/systems/", environ_base=PHONE).status_code == 200
    assert client.get("/helpdesk/systems/new", environ_base=PHONE).status_code == 403
    assert client.post("/helpdesk/systems/settings", environ_base=PHONE).status_code == 403


def test_test_button_runs_the_check_without_saving(app, client, monkeypatch):
    monkeypatch.setattr(monitor, "run_check", lambda m, want_cert=False: monitor._result(False, error="nope"))
    resp = add(client, action="test")
    assert resp.status_code == 200 and "No good: nope" in resp.data.decode()
    with app.app_context():
        import app as core
        assert core.get_db().execute("SELECT COUNT(*) FROM monitors").fetchone()[0] == 0


def test_uptime_from_events(app):
    with app.app_context():
        import app as core
        db = core.get_db()
        db.execute("INSERT INTO monitors (name, kind, target, created_at) VALUES ('x', 'ping', 'h', datetime('now', '-2 days'))")
        db.execute("INSERT INTO monitor_events (monitor_id, status, created_at) VALUES (1, 'down', datetime('now', '-6 hours'))")
        db.execute("INSERT INTO monitor_events (monitor_id, status, created_at) VALUES (1, 'up', datetime('now', '-3 hours'))")
        assert monitor.uptime(db, 1, 24, None) == pytest.approx(87.5, abs=0.1)
        # Only since it was added.
        assert monitor.uptime(db, 1, 24 * 7, "2000-01-01 00:00:00") == pytest.approx(100 - 3 / 168 * 100, abs=0.1)


def test_duration_text():
    assert monitor.duration_text(30) == "30 s"
    assert monitor.duration_text(600) == "10 min"
    assert monitor.duration_text(3 * 3600 + 600) == "3 h 10 min"
    assert monitor.duration_text(3 * 86400) == "3 days 0 h"


# ------------------------------------------------------------------ the real checks, against local servers


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_tcp_check():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert monitor.check_tcp("127.0.0.1", port, 2)["ok"] is True
    finally:
        srv.close()
    # Windows retries a refused connection for about 2 seconds before saying so: allow 5.
    result = monitor.check_tcp("127.0.0.1", free_port(), 5)
    assert result["ok"] is False and "refused" in result["error"]


@pytest.fixture
def web():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = 500 if self.path == "/broken" else 200
            body = b"<html>Welcome to the Library catalog</html>"
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_http_check(web):
    assert monitor.check_http(web + "/", 3)["ok"] is True
    assert monitor.check_http(web + "/", 3, expect="library CATALOG")["ok"] is True
    missing = monitor.check_http(web + "/", 3, expect="Sign in")
    assert missing["ok"] is False and "doesn't contain" in missing["error"]
    broken = monitor.check_http(web + "/broken", 3)
    assert broken["ok"] is False and "500" in broken["error"]
    refused = monitor.check_http(f"http://127.0.0.1:{free_port()}/", 5)  # see test_tcp_check
    assert refused["ok"] is False and "refused" in refused["error"]


def test_dns_check():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    def serve():
        for _ in range(2):
            data, addr = sock.recvfrom(512)
            tid = struct.unpack(">H", data[:2])[0]
            nx = b"\x07missing" in data
            flags = 0x8180 | (3 if nx else 0)
            sock.sendto(struct.pack(">HHHHHH", tid, flags, 1, 0 if nx else 1, 0, 0) + data[12:], addr)
    threading.Thread(target=serve, daemon=True).start()
    try:
        assert monitor.check_dns("127.0.0.1", "www.example.org", 2, port)["ok"] is True
        result = monitor.check_dns("127.0.0.1", "missing.example.org", 2, port)
        assert result["ok"] is False and "no such name" in result["error"]
    finally:
        sock.close()


def test_dns_check_no_answer():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))  # listens, never answers
    try:
        result = monitor.check_dns("127.0.0.1", "x.org", 1, sock.getsockname()[1])
        assert result["ok"] is False and "no answer" in result["error"]
    finally:
        sock.close()


@pytest.mark.parametrize("output, ok", [
    ("64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=0.42 ms", True),
    ("Reply from 10.0.0.1: bytes=32 time<1ms TTL=128", True),
    ("Reply from 10.0.0.9: Destination host unreachable.", False),   # Windows exits 0 for this
    ("1 packets transmitted, 0 received, 100% packet loss", False),
])
def test_ping_check(monkeypatch, output, ok):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, output, ""))
    result = monitor.check_ping("10.0.0.1", 2)
    assert result["ok"] is ok
    if ok:
        assert result["ms"] is not None and result["ms"] <= 1


def test_ping_missing(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(subprocess, "run", boom)
    assert "isn't installed" in monitor.check_ping("10.0.0.1", 2)["error"]
