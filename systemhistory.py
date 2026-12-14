"""One system's history for its page (Help Desk → Systems → a system): outages, uptime over time,
when outages tend to happen and how fast it answers, with charts drawn as plain SVG (no internet needed).

Outages come from monitor_events (each time a system went down or came back, kept a year); response
times from monitor_hourly (each hour's checks, written by the systems monitor) plus the hour in progress.
"""

from datetime import datetime, timedelta, timezone

UTC = timezone.utc
WINDOWS = (("24 hours", 1), ("7 days", 7), ("30 days", 30), ("90 days", 90), ("12 months", 365))


def _parse(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC) if text else None


def duration(seconds):
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} hr {minutes} min" if minutes else f"{hours} hr"
    days, hours = divmod(hours, 24)
    return f"{days} days {hours} hr" if hours else f"{days} days"


def outages(db, monitor_id, now=None):
    """Every outage on record, oldest first: {start, end (None while still down), seconds, error}."""
    now = now or datetime.now(UTC)
    found, current = [], None
    for e in db.execute("SELECT status, detail, created_at FROM monitor_events WHERE monitor_id = ? ORDER BY id",
                        (monitor_id,)):
        at = _parse(e["created_at"])
        if e["status"] == "down" and current is None:
            current = {"start": at, "end": None, "error": e["detail"]}
        elif e["status"] == "up" and current is not None:
            current["end"] = at
            found.append(current)
            current = None
    if current is not None:
        found.append(current)
    for o in found:
        o["seconds"] = ((o["end"] or now) - o["start"]).total_seconds()
    return found


def down_between(found, start, end, now):
    """Seconds down, and how many outages touched [start, end)."""
    total, count = 0.0, 0
    for o in found:
        a, b = max(o["start"], start), min(o["end"] or now, end)
        if b > a:
            total += (b - a).total_seconds()
            count += 1
    return total, count


def summary(found, created, now):
    """Uptime, outages and downtime for the last 24 hours ... 12 months (from when it was added)."""
    rows = []
    for label, days in WINDOWS:
        start = max(now - timedelta(days=days), created)
        span = (now - start).total_seconds()
        if span < 60:
            rows.append({"label": label, "uptime": None})
            continue
        down, count = down_between(found, start, now, now)
        longest = max(((min(o["end"] or now, now) - max(o["start"], start)).total_seconds()
                       for o in found if (o["end"] or now) > start), default=0)
        rows.append({"label": label, "uptime": round(100 * (1 - down / span), 2), "outages": count,
                     "down": down, "longest": longest, "partial": start > now - timedelta(days=days)})
    return rows


def local_midnight(moment):
    local = moment.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def daily(found, created, now, days=90):
    """One entry per local day, oldest first: uptime % (None before the system was added)."""
    today = local_midnight(now)
    out = []
    for i in range(days - 1, -1, -1):
        start = today - timedelta(days=i)
        end = min(start + timedelta(days=1), now)
        if end <= created:
            out.append({"day": start, "uptime": None, "down": 0, "outages": 0})
            continue
        a = max(start, created)
        down, count = down_between(found, a, end, now)
        span = max((end - a).total_seconds(), 1)
        out.append({"day": start, "uptime": round(100 * (1 - down / span), 2), "down": down, "outages": count})
    return out


def monthly(found, now, months=12):
    """Outages and downtime per calendar month (local time), oldest first."""
    local_now = now.astimezone()
    first = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    starts = []
    for _ in range(months):
        starts.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    out = []
    for start in reversed(starts):
        end = (start + timedelta(days=32)).replace(day=1)
        down, count = down_between(found, start, min(end, now), now)
        out.append({"month": start, "down": down, "outages": count})
    return out


def by_hour(found):
    """How many outages started in each hour of the day (local time)."""
    counts = [0] * 24
    for o in found:
        counts[o["start"].astimezone().hour] += 1
    return counts


def response_hours(db, monitor_id, live, now, hours=24 * 7):
    """Average and slowest answer per hour for the last week, oldest first (None where there's no data)."""
    end = now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=hours - 1)
    rows = {r["hour"]: r for r in db.execute(
        "SELECT * FROM monitor_hourly WHERE monitor_id = ? AND hour >= ?",
        (monitor_id, start.strftime("%Y-%m-%d %H:%M:%S")))}
    acc = (live or {}).get("hourly")
    out = []
    for i in range(hours):
        at = start + timedelta(hours=i)
        key = at.strftime("%Y-%m-%d %H:%M:%S")
        r = dict(rows[key]) if key in rows else None
        if acc and acc["hour"] == key:  # the hour in progress (not written yet)
            r = {"checks": acc["checks"] + (r["checks"] if r else 0), "fails": acc["fails"] + (r["fails"] if r else 0),
                 "ms_total": acc["ms_total"] + (r["ms_total"] if r else 0),
                 "ms_count": acc["ms_count"] + (r["ms_count"] if r else 0),
                 "ms_max": max(acc["ms_max"] or 0, (r["ms_max"] if r else 0) or 0)}
        avg = (r["ms_total"] / r["ms_count"]) if r and r["ms_count"] else None
        out.append({"at": at, "avg": avg, "max": r["ms_max"] if r and r["ms_count"] else None,
                    "checks": r["checks"] if r else 0, "fails": r["fails"] if r else 0})
    return out


# ---------------------------------------------------------------- chart geometry (SVG)


def nice_max(value):
    """A round number at or above value for the top of an axis (1, 2, 2.5, 5 x 10^n)."""
    if not value or value <= 0:
        return 1
    return next(o for o in sorted(s * 10 ** p for p in range(-2, 10) for s in (1, 2, 2.5, 5)) if o >= value)


def bar_chart(values, labels, tips, width=720, height=180, left=44, bottom=22, top=10):
    """Bars anchored to the baseline: geometry for the template (values in the chart's own unit)."""
    plot_w, plot_h = width - left - 8, height - top - bottom
    top_value = nice_max(max(values) if values else 0)
    slot = plot_w / max(len(values), 1)
    bar_w = max(2.0, min(28.0, slot - 2))  # a 2px gap between bars
    bars = []
    for i, (v, tip) in enumerate(zip(values, tips)):
        h = 0 if not v else max(2.0, plot_h * v / top_value)
        x = left + i * slot + (slot - bar_w) / 2
        bars.append({"x": round(x, 1), "y": round(top + plot_h - h, 1), "w": round(bar_w, 1), "h": round(h, 1),
                     "hit_x": round(left + i * slot, 1), "hit_w": round(slot, 1), "tip": tip, "value": v})
    grid = [{"y": round(top + plot_h - plot_h * f, 1), "value": top_value * f} for f in (0, 0.5, 1)]
    ticks = [{"x": round(left + i * slot + slot / 2, 1), "label": lab} for i, lab in enumerate(labels) if lab]
    return {"width": width, "height": height, "bars": bars, "grid": grid, "ticks": ticks, "left": left,
            "base": top + plot_h, "top": top, "right": width - 8}


def line_chart(points, tips, bands, width=720, height=200, left=48, bottom=22, top=10):
    """A line with gaps where there's no data, plus shaded bands (outages); hover targets per point."""
    plot_w, plot_h = width - left - 8, height - top - bottom
    values = [p for p in points if p is not None]
    top_value = nice_max(max(values) if values else 0)
    n = max(len(points), 1)
    step = plot_w / max(n - 1, 1)
    paths, current = [], []
    for i, v in enumerate(points):
        if v is None:
            if current:
                paths.append(current)
            current = []
            continue
        current.append((round(left + i * step, 1), round(top + plot_h - plot_h * v / top_value, 1)))
    if current:
        paths.append(current)
    lines = [" ".join(f"{'M' if j == 0 else 'L'}{x},{y}" for j, (x, y) in enumerate(seg)) for seg in paths if len(seg) > 1]
    dots = [{"x": seg[0][0], "y": seg[0][1]} for seg in paths if len(seg) == 1]
    hits = [{"x": round(left + i * step - step / 2, 1), "w": round(step, 1), "cx": round(left + i * step, 1), "tip": tip}
            for i, tip in enumerate(tips)]
    shaded = [{"x": round(left + a * step, 1), "w": round(max(2.0, (b - a) * step), 1)} for a, b in bands]
    grid = [{"y": round(top + plot_h - plot_h * f, 1), "value": top_value * f} for f in (0, 0.5, 1)]
    return {"width": width, "height": height, "lines": lines, "dots": dots, "hits": hits, "bands": shaded,
            "grid": grid, "left": left, "base": top + plot_h, "top": top, "right": width - 8}
