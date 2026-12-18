"""Scan a device's barcode or QR code (or type its tag) and go straight to it: its details, tickets and history.

Works with a USB/Bluetooth barcode scanner (it types the code and presses Enter), the camera (live, where the
browser allows it: on this computer, or over https), or a photo (any phone, even on the plain http address).
A code is matched against asset tags (loosely: "cb494" finds CB-494), serial numbers (also when the barcode
holds more than the serial, as some makers' labels do), names, and links to a device page (QR labels).
"""

import re
import urllib.parse

from flask import Blueprint, flash, redirect, render_template, request, url_for

import app as core

bp = Blueprint("scan", __name__)

PREFIX_RE = re.compile(r"^(?:s/?n|serial(?:\s*(?:no\.?|number))?|asset(?:\s*tag)?|tag)\s*[:#]\s*", re.I)


def clean(code):
    """The useful part of a scanned code."""
    code = (code or "").strip().strip("\x00").strip()
    return PREFIX_RE.sub("", code).strip()


def lookup(db, code):
    """Devices a scanned code means (best first); usually one."""
    import helpdesk
    code = clean(code)
    if not code:
        return []
    # A QR code with a link to a device page (ours), or a link carrying a serial/tag.
    if "://" in code or code.startswith("/"):
        m = re.search(r"/devices/(\d+)", code)
        if m:
            row = db.execute("SELECT * FROM devices WHERE id = ?", (int(m.group(1)),)).fetchone()
            return [row] if row else []
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(code).query)
        for key in ("serial", "sn", "serialnumber", "tag", "asset"):
            if params.get(key):
                return lookup(db, params[key][0])
        return []
    found = []

    def add(rows):
        for r in rows:
            if r["id"] not in [f["id"] for f in found]:
                found.append(r)

    add(db.execute("SELECT * FROM devices WHERE asset_tag = ? COLLATE NOCASE", (code,)).fetchall())
    if not found:
        add([r for r in db.execute("SELECT * FROM devices WHERE asset_tag IS NOT NULL")
             if helpdesk.tag_key(r["asset_tag"]) == helpdesk.tag_key(code)])
    squashed = re.sub(r"[\s-]", "", code).upper()
    add(db.execute("SELECT * FROM devices WHERE REPLACE(REPLACE(UPPER(serial_number), ' ', ''), '-', '') = ?",
                   (squashed,)).fetchall())
    if not found and len(squashed) >= 8:
        # Some labels' barcodes hold more than the serial (e.g. a "1S" + model + serial code).
        add([r for r in db.execute("SELECT * FROM devices WHERE LENGTH(serial_number) >= 6")
             if re.sub(r"[\s-]", "", r["serial_number"]).upper() in squashed])
    if not found:
        add(db.execute("SELECT * FROM devices WHERE name = ? COLLATE NOCASE", (code,)).fetchall())
    return found


@bp.route("/scan")
def scan():
    db = core.get_db()
    code = (request.args.get("code") or "").strip()
    if not code:
        return render_template("scan.html", code="", matches=None)
    matches = lookup(db, code)
    if len(matches) == 1:
        d = matches[0]
        open_tickets = db.execute(
            "SELECT COUNT(*) FROM ticket_devices td JOIN tickets t ON t.id = td.ticket_id"
            " WHERE td.device_id = ? AND t.status != 'Closed'", (d["id"],)).fetchone()[0]
        flash(f"Scanned {core.device_label(d)}" + (f": {open_tickets} open ticket{'s' if open_tickets != 1 else ''}."
                                                     if open_tickets else "."), "success")
        return redirect(url_for("device_view", device_id=d["id"]))
    code = clean(code)
    looks_like_tag = bool(re.fullmatch(r"[A-Za-z]{1,6}[-\s]?\d{1,6}", code))
    add_url = url_for("device_new", **({"asset_tag": code} if looks_like_tag else {"serial_number": code}))
    return render_template("scan.html", code=code, matches=matches, add_url=add_url)
