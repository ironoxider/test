"""Frigga temperature/humidity sensors, from their alert emails (Frigga has no API for the S0).

Add the help desk mailbox to the alert emails in the Frigga app (or forward them with a Gmail filter).
Each sensor then appears under Help Desk → Systems by its Frigga name ("Willow 2nd fl"): an alarm email
("Frigga-SmartLife:High Temperature Alarm Triggered") marks it down, so the board, the alarm, the
office light and its history page work as for any system, and "Back to Normal" marks it up again.
Temperature, humidity, power and connection alarms are kept apart, so one returning to normal doesn't
clear another. Only emails Gmail confirms are really from friggatech.net count.
"""

import json
import re
from datetime import datetime, timezone

SENDER_DOMAIN = "friggatech.net"
KIND = "frigga"
NORMAL_WORDS = re.compile(r"back to normal|lifted|returned to normal|recovered|restored|resumed|back online|is online", re.I)
ALARM_WORDS = re.compile(r"alarm|triggered|alert|offline|disconnect|power (?:failure|off|outage)|low battery", re.I)


def is_frigga(parsed):
    return (parsed.get("from_email") or "").endswith("@" + SENDER_DOMAIN) and \
        (parsed.get("subject") or "").lower().startswith("frigga")


def verified(parsed):
    """Gmail's own check (DKIM or DMARC) says it really came from friggatech.net."""
    auth = parsed.get("auth") or ""
    return bool(re.search(r"dkim=pass[^;]*header\.i=@?" + re.escape(SENDER_DOMAIN), auth)
                or re.search(r"dmarc=pass[^;]*header\.from=" + re.escape(SENDER_DOMAIN), auth))


def _field(text, label, following):
    m = re.search(re.escape(label) + r"\s*:\s*(.+?)\s*(?:" + "|".join(re.escape(f) + r"\s*:" for f in following) + r"|$)",
                  text, re.I)
    return m.group(1).strip() if m else None


def read_alert(parsed):
    """{sensor, event, value, at, normal, metric} from a Frigga alert email, or None if it isn't one."""
    text = " ".join((parsed.get("body") or "").split())
    sensor = _field(text, "Multisensor", ("Event Type", "Recorded Value", "Occurred At")) or \
        _field(text, "Sensor", ("Event Type", "Recorded Value", "Occurred At")) or \
        (re.search(r"Your (?:multi)?sensor (.+?) (?:is|has)\b", text, re.I) or [None, None])[1]
    if not sensor:
        return None
    event = _field(text, "Event Type", ("Recorded Value", "Occurred At", "Frigga Smartlife")) or ""
    value = _field(text, "Recorded Value", ("Occurred At", "Frigga Smartlife")) or ""
    when = re.search(r"Occurred At\s*:\s*([\d/.-]+[ T][\d:]+(?:\s*\((?:UTC|GMT)[^)]*\))?)", text, re.I)
    at = when.group(1) if when else ""
    subject = re.sub(r"^frigga[\w-]*\s*:\s*", "", parsed.get("subject") or "", flags=re.I)
    words = f"{subject} {event} {text[:300]}"
    normal = bool(NORMAL_WORDS.search(f"{subject} {event}")) or "returned to normal" in text.lower()
    if not normal and not ALARM_WORDS.search(words):
        return None  # something else from Frigga (a report, a tip): not an alarm
    lowered = f"{subject} {event}".lower()
    metric = ("temperature" if "temp" in lowered else "humidity" if "humid" in lowered else
              "power" if "power" in lowered else "battery" if "battery" in lowered else
              "connection" if re.search(r"offline|online|disconnect|connect|signal", lowered) else "other")
    return {"sensor": sensor[:80], "event": event[:120] or subject[:120], "subject": subject[:120], "value": value[:40],
            "at": at[:60], "normal": normal, "metric": metric}


def _state(row):
    try:
        return json.loads(row["sensor_state"] or "{}")
    except (TypeError, ValueError):
        return {}


def reading(row):
    """The last reading, e.g. "86°F", for the board and the Systems page."""
    last = _state(row).get("last") or {}
    return last.get("value") or None


METRIC_NAMES = {"temperature": "Temperature", "humidity": "Humidity", "power": "Power", "battery": "Battery",
                "connection": "Connection", "other": "Sensor"}


def alarm_title(row):
    """What a sensor's alarm is, for the board: "Temperature alarm", "Temperature & humidity alarm"."""
    metrics = [METRIC_NAMES.get(k, "Sensor") for k in (_state(row).get("active") or {})]
    if not metrics:
        return "Sensor alarm"
    words = metrics[0] if len(metrics) == 1 else " & ".join([metrics[0]] + [m.lower() for m in metrics[1:]])
    return f"{words} alarm"


def describe_alarm(active):
    return "; ".join(f"{a['subject'] or a['event']}: {a['value']}" if a.get("value") else (a["subject"] or a["event"])
                     for a in active.values())


def handle(db, parsed, now=None):
    """Apply a Frigga alert email. Returns (monitor row, "down"/"up", detail) when the sensor changed, else None."""
    import monitor
    alert = read_alert(parsed)
    if alert is None:
        return None
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    row = db.execute("SELECT * FROM monitors WHERE kind = ? AND LOWER(target) = LOWER(?)",
                     (KIND, alert["sensor"])).fetchone()
    if row is None:
        order = db.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM monitors").fetchone()[0]
        db.execute("INSERT INTO monitors (name, kind, target, interval_s, critical, enabled, sort_order, notes)"
                   " VALUES (?, ?, ?, 3600, 1, 1, ?, ?)",
                   (alert["sensor"], KIND, alert["sensor"], order,
                    "Frigga sensor: updated by Frigga's alert emails to the help desk mailbox."))
        row = db.execute("SELECT * FROM monitors WHERE kind = ? AND LOWER(target) = LOWER(?)",
                         (KIND, alert["sensor"])).fetchone()
    if not row["enabled"]:
        return None  # paused on the Systems page
    state = _state(row)
    active = state.get("active") or {}
    if alert["normal"]:
        active.pop(alert["metric"], None)
    else:
        active[alert["metric"]] = {"event": alert["event"], "subject": alert["subject"], "value": alert["value"],
                                   "since": now}
    state["active"] = active
    if alert["value"]:
        state["last"] = {"value": alert["value"], "metric": alert["metric"], "at": alert["at"] or now}
    new = "down" if active else "up"
    detail = describe_alarm(active) if active else (
        f"back to normal{': ' + alert['value'] if alert['value'] else ''}")
    db.execute("UPDATE monitors SET sensor_state = ? WHERE id = ?", (json.dumps(state), row["id"]))
    if new == row["status"]:
        if new == "down":
            db.execute("UPDATE monitors SET last_error = ? WHERE id = ?", (detail, row["id"]))
        return None
    db.execute("UPDATE monitors SET status = ?, status_since = ?, last_error = ?, alerted_at = ? WHERE id = ?",
               (new, now, detail if new == "down" else row["last_error"],
                now if new == "down" and row["critical"] else None, row["id"]))
    if row["status"] == "unknown" and new == "up":
        return None  # the first we hear of it is that it's fine
    db.execute("INSERT INTO monitor_events (monitor_id, status, detail, created_at) VALUES (?, ?, ?, ?)",
               (row["id"], new, detail, now))
    print(f"Sensors: {row['name']} is {'IN ALARM' if new == 'down' else 'back to normal'} ({detail})", flush=True)
    monitor.live_results().pop(row["id"], None)
    return row, new, detail
