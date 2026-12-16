"""Systems monitor: watch the school's servers and systems, and raise the alarm when one goes down.

Each system on the list (Help Desk → Systems) is checked every so often in the background:

- ping: the host answers a ping;
- tcp:  something accepts a connection on a port (e.g. 445 on a file server, 3389 for Remote Desktop);
- http: a web page loads (any 2xx/3xx answer), optionally containing some text; for https, a
        certificate that expires soon shows as a warning;
- dns:  a DNS server answers a lookup.

A system is "down" after `failures` failed checks in a row (a failed check is retried after 15 seconds,
so one dropped packet doesn't set off the alarm). Going down turns on the office light and the board's
siren (unless the system is marked not critical; see alerts.state), shows a red banner on the board, and
emails the IT team; coming back up emails them again with how long it was down.

Live results (when each was last checked, how long it took, the last error) are kept in memory;
the database only changes when a system goes down or comes back up, so the Pi's disk isn't written
to every minute.
"""

import os
import random
import re
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for

import app as core
import app_settings
import sensors

bp = Blueprint("systems", __name__, url_prefix="/helpdesk/systems")

KINDS = {"ping": "Ping", "tcp": "Port (TCP)", "http": "Web page (HTTP/HTTPS)", "dns": "DNS server"}
# What the pages call each kind, including sensors that report by email (added automatically, see sensors.py).
KIND_NAMES = KINDS | {"frigga": "Temperature sensor (Frigga alert emails)"}
COMMON_PORTS = {22: "SSH", 25: "SMTP", 53: "DNS", 80: "HTTP", 88: "Kerberos", 389: "LDAP", 443: "HTTPS",
                445: "File sharing (SMB)", 636: "LDAPS", 3389: "Remote Desktop", 9100: "Printer (raw)"}
DEFAULTS = {"monitor_email_down": True, "monitor_email_up": True, "monitor_cert_days": 14}
RETRY_SECONDS = 15        # how soon a failed check is tried again
CERT_RECHECK_SECONDS = 6 * 3600
TICK_SECONDS = 5
KEEP_EVENTS_DAYS = 365
MAX_WORKERS = 16
FIELDS = ("name", "kind", "target", "port", "expect", "interval_s", "timeout_s", "failures",
          "insecure", "critical", "enabled", "notes", "board")
BOARD_CHOICES = {"always": "Always", "down": "Only while it's down"}
LIMITS = {"interval_s": (15, 3600, 60), "timeout_s": (1, 30, 5), "failures": (1, 10, 2)}

_run_lock = threading.Lock()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) if value else None


def config():
    data = app_settings.load(current_app.config["SETTINGS_PATH"])
    return {k: data.get(k, v) for k, v in DEFAULTS.items()}


def live_results(app=None):
    """In-memory results for this app: monitor id -> dict (see record())."""
    return (app or current_app).extensions.setdefault("systems_live", {})


# ---------------------------------------------------------------- the checks
# Each returns {"ok", "ms", "error"} (and "cert_days" for https). They run outside the app context (in threads).


def _result(ok, ms=None, error=None, **extra):
    return dict(ok=ok, ms=None if ms is None else round(ms, 1), error=error, **extra)


def check_ping(host, timeout):
    if os.name == "nt":
        cmd, flags = ["ping", "-n", "1", "-w", str(int(timeout * 1000)), host], 0x08000000  # CREATE_NO_WINDOW
    elif sys.platform == "darwin":
        cmd, flags = ["ping", "-c", "1", "-t", str(int(timeout)), host], 0
    else:
        cmd, flags = ["ping", "-c", "1", "-W", str(int(timeout)), host], 0
    started = time.monotonic()
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 3,
                             creationflags=flags).stdout
    except FileNotFoundError:
        return _result(False, error="ping isn't installed on this computer (use a Port check instead)")
    except subprocess.TimeoutExpired:
        return _result(False, error=f"no answer within {timeout} s")
    elapsed = (time.monotonic() - started) * 1000
    # Windows ping can exit 0 for "Destination host unreachable"; a real reply always has a TTL.
    if "ttl=" not in out.lower():
        unknown = re.search(r"unknown host|could not find host|not known|cannot resolve|name or service", out, re.I)
        return _result(False, error=f"can't find {host} (DNS)" if unknown else f"no answer within {timeout} s")
    match = re.search(r"time[=<]\s*([\d.]+)\s*ms", out, re.I)
    return _result(True, float(match.group(1)) if match else elapsed)


def check_tcp(host, port, timeout):
    started = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            pass
    except socket.gaierror:
        return _result(False, error=f"can't find {host} (DNS)")
    except socket.timeout:
        return _result(False, error=f"no answer on port {port} within {timeout} s")
    except ConnectionRefusedError:
        return _result(False, error=f"port {port} refused the connection (is the service running?)")
    except OSError as e:
        return _result(False, error=f"port {port}: {e.strerror or e}")
    return _result(True, (time.monotonic() - started) * 1000)


def cert_days_left(host, port, timeout):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as s:
            cert = s.getpeercert()
    return int((ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) // 86400)


def check_http(url, timeout, expect=None, insecure=False, want_cert=False):
    ctx = ssl.create_default_context()
    if insecure:  # printers, UPS cards, switches and the like often have self-signed certificates
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    # Straight to the system: a proxy in between would answer for it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, headers={"User-Agent": "DeviceInventory-SystemsMonitor/1",
                                               "Cache-Control": "no-cache"})
    started = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(512 * 1024) if expect else b""
            code = resp.status
    except urllib.error.HTTPError as e:
        return _result(False, (time.monotonic() - started) * 1000, f"the page answered {e.code} {e.reason}")
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            return _result(False, error=f"certificate problem: {reason.verify_message or reason}"
                                        " (tick \"Accept self-signed certificates\" if that's expected)")
        if isinstance(reason, socket.gaierror):
            return _result(False, error=f"can't find {urllib.parse.urlsplit(url).hostname} (DNS)")
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return _result(False, error=f"no answer within {timeout} s")
        if isinstance(reason, ConnectionRefusedError):
            return _result(False, error="connection refused (is the web server running?)")
        return _result(False, error=str(getattr(reason, "strerror", None) or reason))
    except (socket.timeout, TimeoutError):
        return _result(False, error=f"no answer within {timeout} s")
    except (OSError, ValueError) as e:
        return _result(False, error=str(e))
    elapsed = (time.monotonic() - started) * 1000
    if expect and expect.lower() not in body.decode("utf-8", "replace").lower():
        return _result(False, elapsed, f'the page loaded ({code}) but doesn\'t contain "{expect}"')
    extra = {}
    parts = urllib.parse.urlsplit(url)
    if want_cert and parts.scheme == "https" and not insecure:
        try:
            extra["cert_days"] = cert_days_left(parts.hostname, parts.port or 443, timeout)
        except (OSError, ValueError, KeyError):
            pass
    return _result(True, elapsed, **extra)


DNS_ERRORS = {1: "format error", 2: "server failure (SERVFAIL)", 3: "no such name", 4: "not implemented",
              5: "refused"}


def dns_query(server, name, timeout, port=53):
    """Ask a DNS server for `name`'s address (a plain UDP query). Returns the response code."""
    tid = random.randrange(65536)
    labels = name.strip().rstrip(".").encode("idna").split(b".")
    question = b"".join(bytes([len(p)]) + p for p in labels) + b"\0" + struct.pack(">HH", 1, 1)
    packet = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + question
    family, _, _, _, addr = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(packet, addr)
        deadline = time.monotonic() + timeout
        while True:
            s.settimeout(max(0.05, deadline - time.monotonic()))
            data, _ = s.recvfrom(4096)
            if len(data) >= 12:
                rid, flags = struct.unpack(">HH", data[:4])
                if rid == tid and flags & 0x8000:
                    return flags & 0x000F


def check_dns(server, name, timeout, port=None):
    name = (name or "").strip() or "www.google.com"
    started = time.monotonic()
    try:
        rcode = dns_query(server, name, timeout, int(port or 53))
    except socket.gaierror:
        return _result(False, error=f"can't find the DNS server {server}")
    except (socket.timeout, TimeoutError):
        return _result(False, error=f"no answer within {timeout} s")
    except OSError as e:
        return _result(False, error=str(e.strerror or e))
    elapsed = (time.monotonic() - started) * 1000
    if rcode:
        return _result(False, elapsed, f"asked for {name}: {DNS_ERRORS.get(rcode, f'error {rcode}')}")
    return _result(True, elapsed)


def run_check(m, want_cert=False):
    """Check one system (a row or dict with the monitors table's columns)."""
    timeout = int(m["timeout_s"] or 5)
    try:
        if m["kind"] == "ping":
            return check_ping(m["target"], timeout)
        if m["kind"] == "tcp":
            return check_tcp(m["target"], m["port"], timeout)
        if m["kind"] == "http":
            return check_http(m["target"], timeout, m["expect"], bool(m["insecure"]), want_cert)
        if m["kind"] == "dns":
            return check_dns(m["target"], m["expect"], timeout, m["port"])
    except Exception as e:  # a bug in one check mustn't stop the others
        return _result(False, error=f"check failed: {e}")
    return _result(False, error=f"unknown kind of check {m['kind']!r}")


# ---------------------------------------------------------------- running the checks


def is_due(m, live, now):
    if not live.get("checked_at"):
        return True
    wait = min(int(m["interval_s"]), RETRY_SECONDS) if live.get("fails") else int(m["interval_s"])
    return now - live["checked_at"] >= wait


def run_due(force=False, only=None, checker=run_check):
    """Check every system that's due (or all, with force; or just the ids in `only`), inside an app
    context. Returns the transitions: a list of (monitor row, "down" or "up", detail)."""
    if not _run_lock.acquire(blocking=force):
        return []
    try:
        db = core.get_db()
        live = live_results()
        now = time.time()
        rows = db.execute("SELECT * FROM monitors WHERE enabled = 1 AND kind != 'frigga'"
                          " ORDER BY sort_order, name").fetchall()  # sensors report by email (sensors.py)
        rows = [m for m in rows if (only is None or m["id"] in only)
                and (force or is_due(m, live.get(m["id"], {}), now))]
        if not rows:
            return []

        def one(m):
            was = live.get(m["id"], {})
            want_cert = m["kind"] == "http" and now - was.get("cert_checked", 0) >= CERT_RECHECK_SECONDS
            return m, want_cert, checker(m, want_cert)

        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(rows))) as pool:
            results = list(pool.map(one, rows))
        changes = []
        for m, want_cert, result in results:
            change = record(db, m, result, want_cert)
            if change:
                changes.append(change)
        db.commit()
        if changes:
            notify(changes)
        return changes
    finally:
        _run_lock.release()


def record(db, m, result, want_cert=False):
    """Keep a check's result; returns (row, "down"/"up", detail) when the system changed state."""
    live = live_results().setdefault(m["id"], {"fails": 0})
    live.update(checked_at=time.time(), ok=result["ok"], ms=result["ms"], error=result["error"])
    count_hourly(db, m["id"], live, result)
    if want_cert and result["ok"]:
        live["cert_checked"] = time.time()
        live["cert_days"] = result.get("cert_days")
    if m["kind"] != "http" or not (m["target"] or "").lower().startswith("https"):
        live.pop("cert_days", None)
    if result["ok"]:
        live["fails"] = 0
        live["last_ok"] = time.time()
        new = "up"
    else:
        live["fails"] = live.get("fails", 0) + 1
        new = "down" if live["fails"] >= int(m["failures"] or 1) else m["status"]
    if new == m["status"]:
        if new == "down" and result["error"] and result["error"] != m["last_error"]:
            db.execute("UPDATE monitors SET last_error = ? WHERE id = ?", (result["error"], m["id"]))
        return None
    now = _now()
    db.execute("UPDATE monitors SET status = ?, status_since = ?, last_error = ?, alerted_at = ? WHERE id = ?",
               (new, now, result["error"] if new == "down" else m["last_error"],
                now if new == "down" and m["critical"] else None, m["id"]))
    if m["status"] == "unknown" and new == "up":
        return None  # its first check (just added, or Device Inventory just started): nothing to report
    detail = result["error"] if new == "down" else down_for_text(m["status_since"])
    db.execute("INSERT INTO monitor_events (monitor_id, status, detail) VALUES (?, ?, ?)", (m["id"], new, detail))
    print(f"Systems monitor: {m['name']} is {new.upper()}" + (f" ({detail})" if detail else ""), flush=True)
    return m, new, detail


def count_hourly(db, monitor_id, live, result):
    """Add a check to this hour's totals; write the previous hour's when a new hour starts."""
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:00:00")
    acc = live.get("hourly")
    if acc and acc["hour"] != hour:
        save_hourly(db, monitor_id, acc)
        acc = None
    if acc is None:
        acc = live["hourly"] = {"hour": hour, "checks": 0, "fails": 0, "ms_total": 0.0, "ms_count": 0, "ms_max": None}
    acc["checks"] += 1
    if not result["ok"]:
        acc["fails"] += 1
    elif result["ms"] is not None:
        acc["ms_total"] += result["ms"]
        acc["ms_count"] += 1
        acc["ms_max"] = max(acc["ms_max"] or 0, result["ms"])


def save_hourly(db, monitor_id, acc):
    db.execute("INSERT INTO monitor_hourly (monitor_id, hour, checks, fails, ms_total, ms_count, ms_max)"
               " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (monitor_id, hour) DO UPDATE SET"
               " checks = checks + excluded.checks, fails = fails + excluded.fails,"
               " ms_total = ms_total + excluded.ms_total, ms_count = ms_count + excluded.ms_count,"
               " ms_max = MAX(COALESCE(ms_max, 0), COALESCE(excluded.ms_max, 0))",
               (monitor_id, acc["hour"], acc["checks"], acc["fails"], acc["ms_total"], acc["ms_count"], acc["ms_max"]))


def duration_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} days {hours % 24} h"


def down_for_text(since):
    start = _parse(since)
    return f"down for {duration_text((datetime.now(timezone.utc) - start).total_seconds())}" if start else None


def describe(m):
    """Where a system is, in words: "10.0.0.5 port 445"."""
    if m["kind"] == "tcp":
        return f"{m['target']} port {m['port']}"
    if m["kind"] == "dns":
        return f"DNS {m['target']} ({(m['expect'] or 'www.google.com').strip()})"
    if m["kind"] == "frigga":
        return "Frigga sensor"
    return m["target"]


# ---------------------------------------------------------------- telling the IT team


def notify(changes):
    """Email the IT team: one email for everything that went down this round, one for what came back."""
    import gmail_api
    import mailsync
    cfg, mail = config(), mailsync.config()
    team = mailsync.team_addresses(mail)
    if not team or not mail["mailbox"] or not mailsync.connected():
        return
    for status, wanted in (("down", cfg["monitor_email_down"]), ("up", cfg["monitor_email_up"])):
        these = [(m, detail) for m, s, detail in changes if s == status]
        if not wanted or not these:
            continue
        names = ", ".join(m["name"] for m, _ in these)
        subject = (f"[Help Desk] DOWN: {names}" if status == "down" else f"[Help Desk] Back up: {names}")
        lines = []
        for m, detail in these:
            lines.append(f"{m['name']} ({describe(m)}): " + (
                f"not responding: {detail}" if status == "down" else f"back up, {detail or 'working again'}"))
        when = datetime.now().strftime("%-I:%M %p" if os.name != "nt" else "%I:%M %p").lstrip("0")
        text = ("\n".join(lines) + f"\n\nNoticed at {when} by the systems monitor in Device Inventory."
                f"\nSee all systems: {mailsync.link_base(mail)}/helpdesk/systems")
        try:
            msg = mailsync.build_team_email(mail, mail["mailbox"], team, subject, text)
            mailsync.get_client().send(msg.as_bytes())
        except gmail_api.GmailError as e:
            print(f"Systems monitor couldn't email the IT team: {e}", flush=True)


# ---------------------------------------------------------------- for the board and the light


def board_systems(db):
    """Every system with its live state, problems first, for the board and the Systems page."""
    live = live_results()
    cert_days = int(config()["monitor_cert_days"] or 0)
    out = []
    for m in db.execute("SELECT * FROM monitors ORDER BY sort_order, name COLLATE NOCASE").fetchall():
        info = live.get(m["id"], {})
        state = m["status"] if m["enabled"] else "paused"
        warning = None
        if state == "up" and info.get("fails"):
            state, warning = "checking", f"didn't answer just now ({info.get('error')}); checking again"
        elif state == "up" and info.get("cert_days") is not None and info["cert_days"] <= cert_days:
            state = "warn"
            warning = ("certificate expired" if info["cert_days"] < 0 else
                       f"certificate expires {'today' if info['cert_days'] == 0 else 'in ' + str(info['cert_days']) + ' days'}")
        out.append({"id": m["id"], "name": m["name"], "kind": m["kind"], "where": describe(m), "state": state,
                    "critical": bool(m["critical"]), "since": m["status_since"], "error": m["last_error"],
                    "warning": warning, "ms": info.get("ms"), "checked_at": info.get("checked_at"),
                    "notes": m["notes"], "enabled": bool(m["enabled"]),
                    "reading": sensors.reading(m) if m["kind"] == "frigga" else None,
                    "sensor": m["kind"] == sensors.KIND, "board": m["board"] or "always",
                    "alarm": sensors.alarm_title(m) if m["kind"] == sensors.KIND else None})
    rank = {"down": 0, "checking": 1, "warn": 2, "unknown": 3, "up": 4, "paused": 5}
    # Problems first; then servers before sensors.
    return sorted(out, key=lambda s: (rank.get(s["state"], 9), s["sensor"]))


def alert_rows(db, ack_at):
    """Critical systems that are down and haven't been silenced (they turn the light on)."""
    return db.execute(
        "SELECT id, name, kind, alerted_at, sensor_state FROM monitors WHERE status = 'down' AND enabled = 1 AND critical = 1"
        " AND alerted_at IS NOT NULL AND (? IS NULL OR alerted_at > ?) ORDER BY alerted_at DESC",
        (ack_at, ack_at)).fetchall()


def uptime(db, monitor_id, hours, created_at=None):
    """Percent of the last `hours` the system was up (None if it's newer than that and has no history)."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    created = _parse(created_at)
    if created and created > start:
        start = created
    if (end - start).total_seconds() < 60:
        return None
    before = db.execute("SELECT status FROM monitor_events WHERE monitor_id = ? AND created_at <= ?"
                        " ORDER BY id DESC LIMIT 1", (monitor_id, start.strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
    state, at, down = (before["status"] if before else "up"), start, 0.0
    for e in db.execute("SELECT status, created_at FROM monitor_events WHERE monitor_id = ? AND created_at > ?"
                        " ORDER BY id", (monitor_id, start.strftime("%Y-%m-%d %H:%M:%S"))):
        t = _parse(e["created_at"])
        if state == "down":
            down += (t - at).total_seconds()
        state, at = e["status"], t
    if state == "down":
        down += (end - at).total_seconds()
    total = (end - start).total_seconds()
    return round(100 * (1 - down / total), 2)


# ---------------------------------------------------------------- the background thread


def prune_events(db):
    db.execute("DELETE FROM monitor_events WHERE created_at < datetime('now', ?)", (f"-{KEEP_EVENTS_DAYS} days",))
    db.execute("DELETE FROM monitor_hourly WHERE hour < datetime('now', ?)", (f"-{KEEP_EVENTS_DAYS} days",))
    db.commit()


def start_background(app):
    """Check the systems while Device Inventory runs (started by the launcher)."""
    def loop():
        last_prune = 0.0
        while True:
            try:
                with app.app_context():
                    run_due()
                    if time.time() - last_prune > 86400:
                        last_prune = time.time()
                        prune_events(core.get_db())
            except Exception as e:  # keep watching even if one round fails unexpectedly
                print(f"Systems monitor round failed: {e}", flush=True)
            time.sleep(TICK_SECONDS)
    threading.Thread(target=loop, name="systems-monitor", daemon=True).start()


# ---------------------------------------------------------------- pages


def form_values(form):
    """The add/edit form as a monitor dict, and a list of problems."""
    v = {k: (form.get(k) or "").strip() for k in ("name", "kind", "target", "port", "expect", "notes")}
    problems = []
    if v["kind"] not in KINDS:
        problems.append("Choose what kind of check it is.")
    if not v["name"]:
        problems.append("Give it a name.")
    if not v["target"]:
        problems.append("Enter the address to check.")
    if v["kind"] == "http":
        if v["target"] and "://" not in v["target"]:
            v["target"] = "http://" + v["target"]
        if urllib.parse.urlsplit(v["target"]).scheme not in ("http", "https"):
            problems.append("A web page address starts with http:// or https://.")
    elif v["target"]:
        v["target"] = re.sub(r"^\w+://", "", v["target"]).split("/")[0]
        if " " in v["target"]:
            problems.append("The address can't contain spaces.")
    port = None
    if v["port"]:
        try:
            port = int(v["port"])
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            problems.append("The port is a number from 1 to 65535.")
            port = None
    elif v["kind"] == "tcp":
        problems.append("A port check needs a port number (e.g. 445 for a file server).")
    v["port"] = port if v["kind"] in ("tcp", "dns") else None
    if v["kind"] not in ("http", "dns"):
        v["expect"] = ""
    for key, (low, high, default) in LIMITS.items():
        try:
            v[key] = min(high, max(low, int(form.get(key) or default)))
        except ValueError:
            v[key] = default
    v["insecure"] = 1 if form.get("insecure") and v["kind"] == "http" else 0
    v["critical"] = 1 if form.get("critical") else 0
    v["enabled"] = 1 if form.get("enabled") else 0
    v["expect"] = v["expect"] or None
    v["notes"] = v["notes"] or None
    v["board"] = "down" if form.get("board") == "down" else "always"
    return v, problems


def blank():
    return {"name": "", "kind": "ping", "target": "", "port": None, "expect": "", "interval_s": 60,
            "timeout_s": 5, "failures": 2, "insecure": 0, "critical": 1, "enabled": 1, "notes": "", "board": "always"}


@bp.route("/")
def index():
    db = core.get_db()
    systems = board_systems(db)
    created = {r["id"]: r["created_at"] for r in db.execute("SELECT id, created_at FROM monitors")}
    for s in systems:
        s["uptime_day"] = uptime(db, s["id"], 24, created[s["id"]])
        s["uptime_week"] = uptime(db, s["id"], 24 * 7, created[s["id"]])
    events = db.execute("SELECT e.*, m.name FROM monitor_events e JOIN monitors m ON m.id = e.monitor_id"
                        " ORDER BY e.id DESC LIMIT 50").fetchall()
    import alerts
    return render_template("systems.html", systems=systems, events=events, cfg=config(), KINDS=KIND_NAMES,
                           light_monitor=alerts.config()["light_monitor"],
                           can_edit=core.is_this_computer(request.remote_addr), now=time.time())


@bp.route("/<int:monitor_id>")
def detail(monitor_id):
    """One system's history: uptime over time, outages, when they happen, and response times."""
    import systemhistory as h
    db = core.get_db()
    m = db.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
    if m is None:
        abort(404)
    now = datetime.now(timezone.utc)
    created = _parse(m["created_at"]) or now
    found = h.outages(db, monitor_id, now)
    live = live_results().get(monitor_id, {})
    system = next((s for s in board_systems(db) if s["id"] == monitor_id), None)

    days = h.daily(found, created, now)
    day_tips = [(f"{d['day']:%a %b} {d['day'].day}: " + ("not watched yet" if d["uptime"] is None else
                 "up all day" if d["outages"] == 0 else
                 f"{'%g' % d['uptime']}% up, {d['outages']} outage{'s' if d['outages'] != 1 else ''}, "
                 f"{h.duration(d['down'])} down")) for d in days]
    months = h.monthly(found, now)
    month_chart = h.bar_chart([round(x["down"] / 3600, 2) for x in months],
                              [f"{x['month']:%b}" for x in months],
                              [f"{x['month']:%B %Y}: {x['outages']} outage{'s' if x['outages'] != 1 else ''}, "
                               f"{h.duration(x['down'])} down" for x in months], width=600, height=190)
    hours = h.by_hour(found)
    hour_names = [f"{(i % 12) or 12} {'am' if i < 12 else 'pm'}" for i in range(24)]
    hour_chart = h.bar_chart(hours, [hour_names[i] if i % 3 == 0 else "" for i in range(24)],
                             [f"{hour_names[i]}–{hour_names[(i + 1) % 24]}: {n} outage{'s' if n != 1 else ''} started"
                              for i, n in enumerate(hours)], width=600, height=190)
    resp = h.response_hours(db, monitor_id, live, now)
    week_start = resp[0]["at"]
    bands = []
    for o in found:
        a = ((max(o["start"], week_start) - week_start).total_seconds() / 3600)
        b = (((o["end"] or now) - week_start).total_seconds() / 3600)
        if b > 0 and a < len(resp):
            bands.append((max(a, 0), min(b, len(resp) - 1)))
    resp_chart = h.line_chart(
        [r["avg"] for r in resp],
        [(lambda t: f"{t:%a} {(t.hour % 12) or 12} {'am' if t.hour < 12 else 'pm'}")(r["at"].astimezone()) + (
            f": {r['avg']:.0f} ms average, slowest {r['max']:.0f} ms" if r["avg"] is not None else
            (": no answer" if r["checks"] else ": not checked")) + (f" ({r['fails']} failed checks)" if r["fails"] else "")
         for r in resp], bands, width=1240, height=240)
    day_marks = [{"x": resp_chart["left"] + i * (resp_chart["right"] - resp_chart["left"]) / max(len(resp) - 1, 1),
                  "label": f"{r['at'].astimezone():%a}"} for i, r in enumerate(resp) if r["at"].astimezone().hour == 0]
    return render_template(
        "system_detail.html", m=m, system=system, KINDS=KIND_NAMES, summary=h.summary(found, created, now),
        days=list(zip(days, day_tips)), month_chart=month_chart, months=months, hour_chart=hour_chart, hours=hours,
        hour_names=hour_names, resp_chart=resp_chart, day_marks=day_marks, resp=resp,
        outage_log=list(reversed(found))[:200], duration=h.duration, has_response=any(r["avg"] for r in resp),
        can_edit=core.is_this_computer(request.remote_addr))


@bp.route("/status.json")
def status_json():
    """The systems and their state, for other screens or scripts."""
    systems = board_systems(core.get_db())
    return jsonify({"down": [s["name"] for s in systems if s["state"] == "down"],
                    "systems": [{k: s[k] for k in ("name", "where", "state", "since", "error", "warning", "ms")}
                                for s in systems]})


@bp.route("/check", methods=["POST"])
def check_all():
    changes = run_due(force=True)
    down = sum(1 for s in board_systems(core.get_db()) if s["state"] == "down")
    flash(f"Checked every system: {down} down." if down else "Checked every system: all up.",
          "error" if down else "success")
    if changes:
        flash("Changed: " + ", ".join(f"{m['name']} is {s}" for m, s, _ in changes), "success")
    return redirect(url_for("systems.index"))


def _edit_page(m, monitor_id=None, test=None):
    return render_template("system_form.html", m=m, monitor_id=monitor_id, KINDS=KINDS, COMMON_PORTS=COMMON_PORTS,
                           LIMITS=LIMITS, test=test)


def _save(v, monitor_id=None):
    db = core.get_db()
    if monitor_id is None:
        order = db.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM monitors").fetchone()[0]
        cur = db.execute(f"INSERT INTO monitors ({', '.join(FIELDS)}, sort_order) VALUES"
                         f" ({', '.join('?' for _ in FIELDS)}, ?)", [v[k] for k in FIELDS] + [order])
        monitor_id = cur.lastrowid
    else:
        old = db.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
        what_changed = any(str(old[k] or "") != str(v[k] or "") for k in ("kind", "target", "port", "expect", "insecure"))
        db.execute(f"UPDATE monitors SET {', '.join(k + ' = ?' for k in FIELDS)} WHERE id = ?",
                   [v[k] for k in FIELDS] + [monitor_id])
        if what_changed or not v["enabled"]:
            # Checking something else now (or paused): start fresh, without a "back up" email.
            db.execute("UPDATE monitors SET status = 'unknown', status_since = NULL, alerted_at = NULL,"
                       " last_error = NULL WHERE id = ?", (monitor_id,))
            live_results().pop(monitor_id, None)
        if not v["critical"]:
            db.execute("UPDATE monitors SET alerted_at = NULL WHERE id = ?", (monitor_id,))
    db.commit()
    return monitor_id


@bp.route("/new", methods=["GET", "POST"])
def new():
    if request.method == "GET":
        return _edit_page(blank())
    return _post_form(None)


@bp.route("/import", methods=["GET", "POST"])
def import_csv():
    """Add many systems from a CSV: upload, check the preview, then add them."""
    import systemimport as si
    f = request.form
    options = {"kind": f.get("kind") if f.get("kind") in ("ping", "tcp") else "ping",
               "port": f.get("port") or "", "critical": bool(f.get("critical")) if f else False,
               "board": "always" if f.get("board") == "always" else "down", "prefix": (f.get("prefix") or "")[:40],
               "failures": f.get("failures") or "3"}
    if request.method == "GET":
        return render_template("system_import.html", step="upload", o=options)
    upload = request.files.get("file")
    text = upload.read() if upload and upload.filename else (f.get("csv") or "")
    try:
        headings, rows = si.read(text)
    except si.ImportError_ as e:
        flash(str(e), "error")
        return render_template("system_import.html", step="upload", o=options), 400
    if isinstance(text, bytes):
        text = text.decode("utf-8-sig", errors="replace")
    guessed = si.guess(headings, rows)

    def column(name):
        value = f.get(name)
        if value is not None and value.isdigit() and int(value) < len(headings):
            return int(value)
        return None if value == "" else guessed[name]
    name_col, address_col = column("name"), column("address")
    note_cols = [int(i) for i in f.getlist("notes") if i.isdigit() and int(i) < len(headings)] if "step" in f \
        else [i for i, h in enumerate(headings) if i not in (name_col, address_col)
              and re.search(r"locat|room|floor|build|site|model|mac|serial", h, re.I)]
    port = None
    if options["kind"] == "tcp":
        try:
            port = int(options["port"])
            assert 1 <= port <= 65535
        except (ValueError, AssertionError):
            flash("A port check needs a port number (for example 443 for an access point's web page).", "error")
            options["kind"] = "ping"
    db = core.get_db()
    existing = {r[0].lower() for r in db.execute("SELECT target FROM monitors WHERE kind = ?", (options["kind"],))}
    planned = si.plan(existing, headings, rows, name_col, address_col, note_cols, options["prefix"])
    adding = [p for p in planned if not p["skip"]]
    if not f.get("add") or not adding:
        if f.get("add"):
            flash("Nothing to add: every row was left out (see why below).", "error")
        return render_template("system_import.html", step="preview", o=options, headings=headings, csv_text=text,
                               name_col=name_col, address_col=address_col, note_cols=note_cols, planned=planned,
                               adding=len(adding))
    try:
        failures = min(10, max(1, int(options["failures"])))
    except ValueError:
        failures = 3
    order = db.execute("SELECT COALESCE(MAX(sort_order), 0) FROM monitors").fetchone()[0]
    for i, p in enumerate(adding, 1):
        db.execute("INSERT INTO monitors (name, kind, target, port, interval_s, timeout_s, failures, critical, enabled,"
                   " notes, board, sort_order) VALUES (?, ?, ?, ?, 60, 5, ?, ?, 1, ?, ?, ?)",
                   (p["name"], options["kind"], p["target"], port, failures, 1 if options["critical"] else 0,
                    p["notes"], options["board"], order + i))
    db.commit()
    flash(f"Added {len(adding)} system{'s' if len(adding) != 1 else ''}"
          + (f" ({len(planned) - len(adding)} rows left out)" if len(planned) > len(adding) else "")
          + ". They'll be checked within a minute.", "success")
    return redirect(url_for("systems.index"))


@bp.route("/<int:monitor_id>/edit", methods=["GET", "POST"])
def edit(monitor_id):
    row = core.get_db().execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
    if not row:
        abort(404)
    if row["kind"] == sensors.KIND:
        return _sensor_settings(row)
    if request.method == "GET":
        return _edit_page(dict(row), monitor_id)
    return _post_form(monitor_id)


def _sensor_settings(row):
    """A Frigga sensor: only its name, whether it's critical (the light) and paused can change."""
    if request.method == "POST":
        f = request.form
        name = (f.get("name") or "").strip() or row["name"]
        critical, enabled = (1 if f.get("critical") else 0), (1 if f.get("enabled") else 0)
        db = core.get_db()
        db.execute("UPDATE monitors SET name = ?, critical = ?, enabled = ?, notes = ? WHERE id = ?",
                   (name, critical, enabled, (f.get("notes") or "").strip() or None, row["id"]))
        if not critical or not enabled:
            db.execute("UPDATE monitors SET alerted_at = NULL WHERE id = ?", (row["id"],))
        if not enabled:
            db.execute("UPDATE monitors SET status = 'unknown', status_since = NULL, last_error = NULL,"
                       " sensor_state = NULL WHERE id = ?", (row["id"],))
        db.commit()
        flash(f"Saved {name}.", "success")
        return redirect(url_for("systems.detail", monitor_id=row["id"]))
    return render_template("sensor_form.html", m=row)


def _post_form(monitor_id):
    v, problems = form_values(request.form)
    if problems:
        for p in problems:
            flash(p, "error")
        return _edit_page(v, monitor_id), 400
    if request.form.get("action") == "test":
        return _edit_page(v, monitor_id, test=run_check(v, want_cert=True))
    monitor_id = _save(v, monitor_id)
    if v["enabled"]:
        run_due(force=True, only={monitor_id})
    flash(f"Saved {v['name']}.", "success")
    return redirect(url_for("systems.index"))


@bp.route("/<int:monitor_id>/delete", methods=["POST"])
def delete(monitor_id):
    db = core.get_db()
    row = db.execute("SELECT name FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
    if row:
        db.execute("DELETE FROM monitor_events WHERE monitor_id = ?", (monitor_id,))
        db.execute("DELETE FROM monitors WHERE id = ?", (monitor_id,))
        db.commit()
        live_results().pop(monitor_id, None)
        flash(f"Stopped watching {row['name']}.", "success")
    return redirect(url_for("systems.index"))


@bp.route("/<int:monitor_id>/move", methods=["POST"])
def move(monitor_id):
    """Up or down the list (the order on the board)."""
    db = core.get_db()
    ids = [r["id"] for r in db.execute("SELECT id FROM monitors ORDER BY sort_order, name COLLATE NOCASE")]
    if monitor_id in ids:
        i = ids.index(monitor_id)
        j = i - 1 if request.form.get("direction") == "up" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
        for order, mid in enumerate(ids, 1):
            db.execute("UPDATE monitors SET sort_order = ? WHERE id = ?", (order, mid))
        db.commit()
    return redirect(url_for("systems.index"))


@bp.route("/settings", methods=["POST"])
def settings():
    f = request.form
    try:
        cert_days = min(90, max(0, int(f.get("monitor_cert_days") or 0)))
    except ValueError:
        cert_days = DEFAULTS["monitor_cert_days"]
    app_settings.update(current_app.config["SETTINGS_PATH"], monitor_email_down=bool(f.get("monitor_email_down")),
                        monitor_email_up=bool(f.get("monitor_email_up")), monitor_cert_days=cert_days,
                        light_monitor=bool(f.get("light_monitor")))
    flash("Systems monitor settings saved.", "success")
    return redirect(url_for("systems.index") + "#settings")


@bp.app_template_filter("lasted")
def lasted_filter(since):
    """How long since a stored UTC time, without "ago": "12 min"."""
    start = _parse(since)
    return duration_text((datetime.now(timezone.utc) - start).total_seconds()) if start else ""


@bp.app_context_processor
def systems_down_count():
    try:
        down = core.get_db().execute("SELECT COUNT(*) FROM monitors WHERE status = 'down' AND enabled = 1").fetchone()[0]
    except Exception:
        down = 0
    return {"SYSTEMS_DOWN": down}
