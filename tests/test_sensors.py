"""Version 2.13: Frigga temperature sensors, from their alert emails, in the systems monitor."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailsync  # noqa: E402
import monitor  # noqa: E402
import sensors  # noqa: E402
from test_email import check  # noqa: E402
from test_systems import Switch, app, client, gmail, rounds  # noqa: E402

FIXTURES = (app, client, gmail)  # pytest finds these by name
HERE = os.path.dirname(os.path.abspath(__file__))


def frigga(name, **swap):
    raw = open(os.path.join(HERE, "data", f"frigga_{name}.eml"), "rb").read().decode()
    for old, new in swap.items():
        raw = raw.replace(old.replace("_", " "), new)
    return raw.encode()


HUMIDITY = {"Temperature": "Humidity", "86.2=C2=B0F": "71%", "86=C2=B0F": "58%"}


def db_of(app):
    import app as core
    return core.get_db()


def sensor(app):
    with app.app_context():
        row = db_of(app).execute("SELECT * FROM monitors WHERE kind = 'frigga'").fetchone()
        return dict(row) if row else None


def test_reading_the_two_emails():
    alarm = sensors.read_alert(mailsync.parse_message(frigga("alarm")))
    assert alarm == {"sensor": "Willow 2nd fl", "event": "Temperature Alarm", "subject": "High Temperature Alarm Triggered",
                     "value": "86.2°F", "at": "12-14-2026 04:25:00 (UTC-4:00)", "normal": False, "metric": "temperature"}
    normal = sensors.read_alert(mailsync.parse_message(frigga("normal")))
    assert normal["normal"] and normal["event"] == "Temperature Alarm lifted" and normal["value"] == "86°F"
    assert sensors.verified(mailsync.parse_message(frigga("alarm")))
    assert not sensors.verified(mailsync.parse_message(frigga("alarm", **{"dkim=pass": "dkim=fail", "dmarc=pass": "dmarc=fail"})))


def test_alarm_and_back_to_normal(app, client, gmail):
    gmail.deliver(frigga("alarm"), thread="f1")
    page = check(client)
    s = sensor(app)
    assert s["name"] == "Willow 2nd fl" and s["status"] == "down" and s["alerted_at"]
    assert s["last_error"] == "High Temperature Alarm Triggered: 86.2°F"
    with app.app_context():
        assert db_of(app).execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0  # not a ticket
    assert gmail.labels("g1") == {mailsync.IMPORTED_LABEL}
    assert not gmail.sent  # Frigga already emailed people; the help desk doesn't repeat it
    assert "Willow 2nd fl" in client.get("/helpdesk/board/live").data.decode()
    assert client.get("/helpdesk/light/status").get_json()["light"]  # critical: the office light comes on
    systems = client.get("/helpdesk/systems/").data.decode()
    assert "86.2°F" in systems and "Temperature sensor (Frigga alert emails)" in systems
    gmail.deliver(frigga("normal"), thread="f2")
    check(client)
    s = sensor(app)
    assert s["status"] == "up" and not s["alerted_at"]
    with app.app_context():
        events = [tuple(r) for r in db_of(app).execute("SELECT status, detail FROM monitor_events ORDER BY id")]
    assert events == [("down", "High Temperature Alarm Triggered: 86.2°F"), ("up", "back to normal: 86°F")]
    detail = client.get(f"/helpdesk/systems/{s['id']}").data.decode()
    assert "Alarms" in detail and "● Normal" in detail and "last reading 86°F" in detail and "Response time" not in detail
    assert "86°F" in client.get("/helpdesk/board/live").data.decode()
    assert page  # (the mailbox check page loaded)


def test_temperature_and_humidity_are_separate(app, client, gmail):
    gmail.deliver(frigga("alarm"), thread="f1")
    gmail.deliver(frigga("alarm", **HUMIDITY), thread="f2")
    check(client)
    assert sensor(app)["status"] == "down"
    gmail.deliver(frigga("normal", **HUMIDITY), thread="f3")  # humidity back to normal: temperature still high
    check(client)
    s = sensor(app)
    assert s["status"] == "down" and "Temperature" in s["last_error"] and "Humidity" not in s["last_error"]
    gmail.deliver(frigga("normal"), thread="f4")
    check(client)
    assert sensor(app)["status"] == "up"


def test_fake_or_unknown_frigga_emails_do_nothing(app, client, gmail):
    gmail.deliver(frigga("alarm", **{"dkim=pass": "dkim=fail", "dmarc=pass": "dmarc=fail"}), thread="f1")
    check(client)
    assert sensor(app) is None and gmail.labels("g1") == {mailsync.SKIPPED_LABEL}
    with app.app_context():
        assert db_of(app).execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
    # First news is "back to normal": the sensor appears, up, with nothing in its log.
    gmail.deliver(frigga("normal"), thread="f2")
    check(client)
    assert sensor(app)["status"] == "up"
    with app.app_context():
        assert db_of(app).execute("SELECT COUNT(*) FROM monitor_events").fetchone()[0] == 0


def test_settings_pause_and_no_active_checks(app, client, gmail):
    gmail.deliver(frigga("alarm"), thread="f1")
    check(client)
    sid = sensor(app)["id"]
    form = client.get(f"/helpdesk/systems/{sid}/edit").data.decode()
    assert "Frigga calls this sensor" in form
    client.post(f"/helpdesk/systems/{sid}/edit", data={"name": "Server room", "enabled": "1"})  # not critical
    s = sensor(app)
    assert s["name"] == "Server room" and not s["critical"] and not s["alerted_at"]
    assert not client.get("/helpdesk/light/status").get_json()["light"]
    # The systems monitor never "checks" a sensor itself.
    assert rounds(app, Switch()) == [] and sensor(app)["status"] == "down"
    with app.app_context():
        assert sid not in monitor.live_results()
    # Paused: its emails are ignored.
    client.post(f"/helpdesk/systems/{sid}/edit", data={"name": "Server room"})
    gmail.deliver(frigga("normal"), thread="f2")
    check(client)
    assert sensor(app)["status"] == "unknown"


def test_board_says_alarm_not_down(app, client, gmail):
    from datetime import datetime, timedelta, timezone
    from test_systems import add
    gmail.deliver(frigga("alarm"), thread="f1")
    check(client)
    live = client.get("/helpdesk/board/live").data.decode()
    assert "Temperature alarm" in live and "system down" not in live.lower()
    assert "ALARM 86.2°F" in live and "DOWN" not in live
    assert client.get("/helpdesk/light/status").get_json()["reason_text"] == "Temperature alarm"
    assert "Temperature alarm</strong> for" in client.get("/helpdesk/systems/").data.decode()
    # With a server down too, both are named.
    add(client, name="File server")
    with app.app_context():
        db = db_of(app)
        db.execute("UPDATE monitors SET status = 'down', status_since = ?, alerted_at = ? WHERE kind = 'tcp'",
                   ((datetime.now(timezone.utc) - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S"),) * 2)
        db.commit()
    live = client.get("/helpdesk/board/live").data.decode()
    assert "1 system down · Temperature alarm" in live
    assert client.get("/helpdesk/light/status").get_json()["reason_text"] == "System down"


def test_alarm_titles():
    assert sensors.alarm_title({"sensor_state": '{"active": {"temperature": {}, "humidity": {}}}'}) == \
        "Temperature & humidity alarm"
    assert sensors.alarm_title({"sensor_state": None}) == "Sensor alarm"
