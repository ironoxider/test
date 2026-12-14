"""Version 2.12: each system's page with its history and charts; response times kept by the hour."""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor  # noqa: E402
import systemhistory as h  # noqa: E402
from test_systems import Switch, add, app, client, rounds  # noqa: E402

FIXTURES = (app, client)  # pytest finds these by name
UTC = timezone.utc


def fmt(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def db_of(app):
    import app as core
    return core.get_db()


def add_history(app, now):
    """Added 40 days ago; down 30 min 10 days ago, 2 hours 3 days ago, and down now for 5 minutes."""
    with app.app_context():
        db = db_of(app)
        db.execute("UPDATE monitors SET created_at = ? WHERE id = 1", (fmt(now - timedelta(days=40)),))
        for start, minutes, why in ((now - timedelta(days=10), 30, "Timed out"), (now - timedelta(days=3), 120, "Refused")):
            db.execute("INSERT INTO monitor_events (monitor_id, status, detail, created_at) VALUES (1, 'down', ?, ?)",
                       (why, fmt(start)))
            db.execute("INSERT INTO monitor_events (monitor_id, status, detail, created_at) VALUES (1, 'up', '', ?)",
                       (fmt(start + timedelta(minutes=minutes)),))
        db.execute("INSERT INTO monitor_events (monitor_id, status, detail, created_at) VALUES (1, 'down', 'No route', ?)",
                   (fmt(now - timedelta(minutes=5)),))
        db.commit()


def test_outages_and_summary(app, client):
    add(client)
    now = datetime.now(UTC).replace(microsecond=0)
    add_history(app, now)
    with app.app_context():
        found = h.outages(db_of(app), 1, now)
        assert [round(o["seconds"] / 60) for o in found] == [30, 120, 5] and found[-1]["end"] is None
        rows = {r["label"]: r for r in h.summary(found, now - timedelta(days=40), now)}
    assert rows["24 hours"]["outages"] == 1 and round(rows["24 hours"]["down"]) == 300
    assert rows["7 days"]["outages"] == 2 and round(rows["7 days"]["down"] / 60) == 125
    assert rows["30 days"]["outages"] == 3 and rows["30 days"]["longest"] == 7200
    assert rows["90 days"]["partial"] and not rows["30 days"]["partial"]
    assert rows["30 days"]["uptime"] == round(100 * (1 - (155 * 60) / (30 * 86400)), 2)
    days = h.daily(found, now - timedelta(days=40), now)
    assert len(days) == 90 and days[0]["uptime"] is None and days[-1]["outages"] == 1
    assert sum(d["outages"] for d in days if d["uptime"] is not None) >= 3
    assert sum(m["outages"] for m in h.monthly(found, now)) >= 3
    assert sum(h.by_hour(found)) == 3


def test_system_page(app, client):
    add(client)
    rounds(app, Switch())
    now = datetime.now(UTC).replace(microsecond=0)
    add_history(app, now)
    page = client.get("/helpdesk/systems/1").data.decode()
    assert "File server" in page and "Last 90 days" in page and "Downtime by month" in page
    assert "When outages start" in page and "Still down" in page and "Timed out" in page
    assert page.count('class="none"') > 0 and 'data-tip="' in page
    assert "Show as a table" in page
    listing = client.get("/helpdesk/systems/").data.decode()
    assert 'href="/helpdesk/systems/1"' in listing
    assert client.get("/helpdesk/systems/99").status_code == 404


def test_response_times_are_kept_by_the_hour(app, client, monkeypatch):
    add(client)
    switch = Switch()
    rounds(app, switch, n=3)
    with app.app_context():
        live = monitor.live_results()[1]["hourly"]
        n = live["checks"]  # 3, plus the check made when it was added
        ok = n - live["fails"]  # the check when it was added is a real one (and fails here)
        assert n >= 3 and live["ms_count"] == ok == 3 and live["ms_total"] == 36.0
        db = db_of(app)
        assert db.execute("SELECT COUNT(*) FROM monitor_hourly").fetchone()[0] == 0  # not written every check
        # A new hour: the last one is written once.
        live["hour"] = "2000-01-01 10:00:00"
        switch.up["File server"] = False
        rounds(app, switch)
        saved = dict(db.execute("SELECT * FROM monitor_hourly").fetchone())
        assert saved["hour"] == "2000-01-01 10:00:00" and saved["checks"] == n and saved["ms_max"] == 12.0
        now_hour = monitor.live_results()[1]["hourly"]
        assert now_hour["checks"] == 1 and now_hour["fails"] == 1
        resp = h.response_hours(db, 1, monitor.live_results()[1], datetime.now(UTC))
        assert len(resp) == 168 and resp[-1]["fails"] == 1 and resp[-1]["avg"] is None
    page = client.get("/helpdesk/systems/1").data.decode()
    assert "Response times are kept from version 2.12 on" in page  # nothing to draw yet


def test_chart_helpers():
    assert h.nice_max(0) == 1 and h.nice_max(7) == 10 and h.nice_max(23) == 25 and h.nice_max(140) == 200
    c = h.bar_chart([0, 5, 10], ["a", "", "c"], ["x", "y", "z"])
    assert c["bars"][0]["h"] == 0 and c["bars"][2]["h"] > c["bars"][1]["h"] and len(c["ticks"]) == 2
    line = h.line_chart([10, None, 20, 30], ["a", "b", "c", "d"], [(1, 2)])
    assert len(line["lines"]) == 1 and len(line["dots"]) == 1 and len(line["bands"]) == 1
    assert h.duration(45) == "45 s" and h.duration(3 * 3600 + 120) == "3 hr 2 min" and h.duration(3 * 86400) == "3 days"
