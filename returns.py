"""Collections: scan devices back in, e.g. every Chromebook at the end of the year.

Starting a collection lists every device assigned to someone (optionally one category) as "still out".
Each scan marks a device returned: "Assigned to" is cleared (devices go back in the pool), its status
becomes In Storage (or what the collection says) and the history notes who returned it. A damaged one
gets the damaged status instead, with the damage noted on the device and the collection's list.

Rather than a ticket per damaged device, the collection has ONE report ticket (linked to every damaged
device) and a summary email to the IT team with the lists attached as a CSV: sent when the collection is
finished, or any time with "Send the report now".
"""

import csv
import io
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

import app as core

bp = Blueprint("collections", __name__, url_prefix="/collections")

DAMAGE_KINDS = ["Cracked screen", "Keyboard or trackpad", "Won't power on", "Hinge or case", "Charging port",
                "Liquid damage", "Missing charger", "Missing keys", "Stickers or writing", "Other"]
TICKET_CATEGORY = "Return damage"
VIEWS = {"out": "Still out", "returned": "Returned", "damaged": "Damaged", "all": "All"}


def get_collection(db, collection_id):
    row = db.execute("SELECT c.*, l.name AS location FROM collections c LEFT JOIN locations l ON l.id = c.location_id"
                     " WHERE c.id = ?", (collection_id,)).fetchone()
    if row is None:
        abort(404)
    return row


def counts(db, collection_id):
    return db.execute(
        "SELECT COUNT(*) AS total, SUM(returned_at IS NULL) AS out, SUM(returned_at IS NOT NULL) AS returned,"
        " SUM(condition = 'damaged') AS damaged, SUM(expected = 0) AS extra"
        " FROM collection_items WHERE collection_id = ?", (collection_id,)).fetchone()


def items(db, collection_id, view="all"):
    where = {"out": " AND ci.returned_at IS NULL", "returned": " AND ci.returned_at IS NOT NULL",
             "damaged": " AND ci.condition = 'damaged'"}.get(view, "")
    order = "ci.assigned_to IS NULL, ci.assigned_to COLLATE NOCASE, d.asset_tag" if view == "out" \
        else "ci.returned_at IS NULL, ci.returned_at DESC, d.asset_tag"
    return db.execute(
        "SELECT ci.*, d.asset_tag, d.name, d.serial_number, d.model, d.status"
        " FROM collection_items ci JOIN devices d ON d.id = ci.device_id"
        f" WHERE ci.collection_id = ?{where} ORDER BY {order}", (collection_id,)).fetchall()


def update_device(db, device_id, **changes):
    """Change a device's fields through save_device, so each change lands in its history."""
    data = dict(db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone())
    data.update(changes)
    core.save_device(db, data, device_id)


def note_history(db, device_id, text):
    db.execute("INSERT INTO device_history (device_id, field, new_value) VALUES (?, 'collection', ?)", (device_id, text))


def ticket_category(db):
    """The help desk category the report ticket uses (added to the list the first time)."""
    return core.ensure_option(db, "ticket_category", TICKET_CATEGORY)


def result_of(r):
    text = "Still out" if not r["returned_at"] else ("Damaged" if r["condition"] == "damaged" else "Returned")
    return text + (" (not on the list)" if r["returned_at"] and not r["expected"] else "")


def csv_text(rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Asset tag", "Name", "Model", "Serial number", "Assigned to", "Result", "Returned at (UTC)",
                "Damage", "Damage note"])
    for r in rows:
        w.writerow([cell(v) for v in (r["asset_tag"], r["name"], r["model"], r["serial_number"], r["assigned_to"],
                                      result_of(r), r["returned_at"], r["damage"], r["note"])])
    return out.getvalue()


def report_text(coll, n, damaged, out, link=None):
    """The report, as plain text (the ticket's description and the email's text part)."""
    lines = [f"{coll['name']}: {n['returned'] or 0} returned, {n['damaged'] or 0} damaged, {n['out'] or 0} still out"
             f" (of {(n['total'] or 0) - (n['extra'] or 0)} expected" + (f", plus {n['extra']} not on the list" if n["extra"] else "")
             + ")."]
    lines += ["", f"DAMAGED ({len(damaged)})"] + ([f"- {r['asset_tag'] or r['name']} · {r['assigned_to'] or 'not assigned'}"
                                                    f" · {r['damage']}" + (f" ({r['note']})" if r["note"] else "")
                                                    for r in damaged] or ["- none"])
    lines += ["", f"STILL OUT ({len(out)})"] + ([f"- {r['asset_tag'] or r['name']} · {r['assigned_to'] or 'not assigned'}"
                                                  for r in out] or ["- none"])
    if link:
        lines += ["", f"The full lists: {link}"]
    return "\n".join(lines)


def report_html(coll, n, damaged, out, link):
    from markupsafe import escape

    def table(rows, damage):
        if not rows:
            return '<p style="font-family:sans-serif;color:#777">None.</p>'
        head = "".join(f'<th style="text-align:left;padding:4px 10px 4px 0;border-bottom:1px solid #ccc">{h}</th>'
                       for h in (["Device", "Student", "Damage"] if damage else ["Device", "Assigned to"]))
        body = ""
        for r in rows:
            cells = [r["asset_tag"] or r["name"], r["assigned_to"] or "not assigned"]
            if damage:
                cells.append(r["damage"] + (f" ({r['note']})" if r["note"] else ""))
            body += "<tr>" + "".join(f'<td style="padding:4px 10px 4px 0;border-bottom:1px solid #eee">{escape(c)}</td>'
                                     for c in cells) + "</tr>"
        return f'<table style="font-family:sans-serif;font-size:14px;border-collapse:collapse"><tr>{head}</tr>{body}</table>'

    import app_settings
    tiles = "".join(f'<td style="padding:8px 14px;border:1px solid #ddd;font-family:sans-serif"><strong style="font-size:22px;'
                    f'color:{color}">{v or 0}</strong><br><span style="color:#666">{label}</span></td>'
                    for v, label, color in ((n["returned"], "Returned", "#1f7a3d"), (n["damaged"], "Damaged", "#c62828"),
                                            (n["out"], "Still out", "#b26a00")))
    return (f'<div style="font-family:sans-serif;background:#121212;color:#fff;padding:10px 14px;border-bottom:4px solid #a71e2f">'
            f'<span style="color:#f4b81c;font-weight:bold;letter-spacing:1px;text-transform:uppercase;font-size:12px">'
            f'{escape(app_settings.SCHOOL_NAME)}</span><br><strong style="font-size:18px">{escape(coll["name"])}: return report</strong></div>'
            f'<table style="border-collapse:collapse;margin:12px 0"><tr>{tiles}</tr></table>'
            f'<h3 style="font-family:sans-serif">Damaged ({len(damaged)})</h3>{table(damaged, True)}'
            f'<h3 style="font-family:sans-serif">Still out ({len(out)})</h3>{table(out, False)}'
            f'<p style="font-family:sans-serif;margin-top:18px">The attached CSV has every device (open it in Google Sheets'
            f' or Excel). <a href="{escape(link)}">Open the collection</a></p>')


def send_report(db, coll, client=None):
    """Create or update the collection's one report ticket, and email the IT team. Returns (ticket_id, email error)."""
    import helpdesk
    import mailsync
    n = counts(db, coll["id"])
    damaged = items(db, coll["id"], "damaged")
    out = items(db, coll["id"], "out")
    link = f"{mailsync.link_base()}{url_for('collections.view', collection_id=coll['id'], view='all')}"
    text = report_text(coll, n, damaged, out, link)
    subject = f"Return report: {coll['name']}"
    ticket_id = coll["ticket_id"]
    if not (ticket_id and db.execute("SELECT 1 FROM tickets WHERE id = ?", (ticket_id,)).fetchone()):
        ticket_id = db.execute("INSERT INTO tickets (subject, status, priority, category, location_id, source)"
                               " VALUES (?, 'Open', 'Normal', ?, ?, 'collection')",
                               (subject, ticket_category(db), coll["location_id"])).lastrowid
        helpdesk.add_message(db, ticket_id, "description", text)
        helpdesk.add_message(db, ticket_id, "event", f"Ticket created from {coll['name']}.")
        db.execute("UPDATE collections SET ticket_id = ? WHERE id = ?", (ticket_id, coll["id"]))
    else:
        helpdesk.add_message(db, ticket_id, "note", "Updated report:\n\n" + text)
        db.execute("UPDATE tickets SET updated_at = datetime('now') WHERE id = ?", (ticket_id,))
    devices = db.execute("SELECT d.* FROM collection_items ci JOIN devices d ON d.id = ci.device_id"
                         " WHERE ci.collection_id = ? AND ci.condition = 'damaged'", (coll["id"],)).fetchall()
    helpdesk.link_devices(db, helpdesk.get_ticket(db, ticket_id), devices, reason="damaged at return")
    db.execute("UPDATE collections SET reported_at = datetime('now') WHERE id = ?", (coll["id"],))
    db.commit()

    cfg = mailsync.config()
    to = mailsync.team_addresses(cfg)
    if not to:
        return ticket_id, "no IT team addresses are set (Help Desk → Email setup)"
    if not mailsync.connected() or not cfg["mailbox"]:
        return ticket_id, "the help desk mailbox isn't connected"
    try:
        msg = mailsync.build_team_email(cfg, cfg["mailbox"], to, f"[Help Desk] {subject}"
                                        f" ({n['damaged'] or 0} damaged, {n['out'] or 0} still out)",
                                        text + f"\n\nHelp desk ticket #{ticket_id}: {mailsync.ticket_url(ticket_id, cfg)}",
                                        report_html(coll, n, damaged, out, link))
        msg.add_attachment(csv_text(items(db, coll["id"], "all")).encode("utf-8-sig"), maintype="text", subtype="csv",
                           filename=f"{slug(coll['name'])}.csv")
        (client or mailsync.get_client()).send(msg.as_bytes())
    except Exception as e:  # noqa: BLE001 - shown to the user; the ticket is saved either way
        return ticket_id, str(e)
    return ticket_id, None


def slug(name):
    return "".join(ch if ch.isalnum() else "-" for ch in name.lower()).strip("-") or "collection"


# ---------------------------------------------------------------- pages


@bp.route("/")
def index():
    db = core.get_db()
    rows = db.execute("SELECT * FROM collections ORDER BY closed_at IS NOT NULL, id DESC").fetchall()
    return render_template("collections.html", collections=[(c, counts(db, c["id"])) for c in rows])


@bp.route("/new", methods=["GET", "POST"])
def new():
    db = core.get_db()
    statuses = core.list_options(db, "status")
    categories = core.list_options(db, "category")
    locations = db.execute("SELECT id, name FROM locations ORDER BY name COLLATE NOCASE").fetchall()
    form = {"name": f"End of year {date.today().year}", "category": "Chromebook" if "Chromebook" in categories else "",
            "good_status": "In Storage" if "In Storage" in statuses else statuses[0],
            "damaged_status": "In Repair" if "In Repair" in statuses else statuses[0], "location_id": ""}
    errors = []
    if request.method == "POST":
        f = request.form
        form = {"name": core.clean(f.get("name")), "category": core.clean(f.get("category")) or "",
                "good_status": f.get("good_status"), "damaged_status": f.get("damaged_status"),
                "location_id": f.get("location_id") or ""}
        if not form["name"]:
            errors.append("Give the collection a name.")
        if form["good_status"] not in statuses or form["damaged_status"] not in statuses:
            errors.append("Choose statuses from the list.")
        if form["category"] and form["category"] not in categories:
            errors.append("Choose a category from the list.")
        location_id = int(form["location_id"]) if form["location_id"].isdigit() else None
        if not errors:
            cur = db.execute("INSERT INTO collections (name, category, good_status, damaged_status, location_id)"
                             " VALUES (?, ?, ?, ?, ?)", (form["name"], form["category"] or None, form["good_status"],
                                                         form["damaged_status"], location_id))
            cid = cur.lastrowid
            n = db.execute(
                "INSERT INTO collection_items (collection_id, device_id, assigned_to)"
                " SELECT ?, id, assigned_to FROM devices WHERE TRIM(COALESCE(assigned_to, '')) != '' AND is_batch = 0"
                " AND status NOT IN (?, ?)" + (" AND category = ? COLLATE NOCASE" if form["category"] else ""),
                [cid, *core.INACTIVE_STATUSES] + ([form["category"]] if form["category"] else [])).rowcount
            db.commit()
            flash(f"Started {form['name']}: {n} assigned device{'s' if n != 1 else ''} to collect. Scan them as they come in.",
                  "success")
            return redirect(url_for("collections.view", collection_id=cid))
    return render_template("collection_form.html", form=form, errors=errors, statuses=statuses,
                           categories=categories, locations=locations)


@bp.route("/<int:collection_id>")
def view(collection_id):
    db = core.get_db()
    coll = get_collection(db, collection_id)
    view = request.args.get("view") if request.args.get("view") in VIEWS else "out"
    last = None
    if request.args.get("last", "").isdigit():
        last = db.execute(
            "SELECT ci.*, d.asset_tag, d.name, d.model, d.status FROM collection_items ci JOIN devices d ON d.id = ci.device_id"
            " WHERE ci.collection_id = ? AND ci.device_id = ?", (collection_id, int(request.args["last"]))).fetchone()
    return render_template("collection.html", coll=coll, counts=counts(db, collection_id), view=view, views=VIEWS,
                           rows=items(db, collection_id, view), last=last, result=request.args.get("result"),
                           code=request.args.get("code", ""), damage_kinds=DAMAGE_KINDS)


@bp.route("/<int:collection_id>/scan", methods=["POST"])
def scan(collection_id):
    import scan as scanning
    db = core.get_db()
    coll = get_collection(db, collection_id)
    back = dict(collection_id=collection_id, view=request.form.get("view") or "out")
    if coll["closed_at"]:
        flash("This collection is finished. Reopen it to scan more.", "error")
        return redirect(url_for("collections.view", **back))
    code = (request.form.get("code") or "").strip()
    matches = scanning.lookup(db, code) if code else []
    if len(matches) != 1:
        return redirect(url_for("collections.view", result="missing" if not matches else "several",
                                code=scanning.clean(code), **back))
    device = matches[0]
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ?",
                      (collection_id, device["id"])).fetchone()
    if item and item["returned_at"]:
        return redirect(url_for("collections.view", result="again", last=device["id"], **back))
    if item is None:  # not on the list: a spare, or assigned after the collection started
        db.execute("INSERT INTO collection_items (collection_id, device_id, assigned_to, expected) VALUES (?, ?, ?, 0)",
                   (collection_id, device["id"], core.clean(device["assigned_to"])))
        item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ?",
                          (collection_id, device["id"])).fetchone()
    who = core.clean(device["assigned_to"]) or item["assigned_to"]
    db.execute("UPDATE collection_items SET returned_at = datetime('now'), condition = 'good', assigned_to = ?,"
               " prev_status = ?, prev_location_id = ?, prev_assigned_to = ? WHERE collection_id = ? AND device_id = ?",
               (who, device["status"], device["location_id"], device["assigned_to"], collection_id, device["id"]))
    changes = {"assigned_to": None, "status": coll["good_status"]}
    if coll["location_id"]:
        changes["location_id"] = coll["location_id"]
    update_device(db, device["id"], **changes)
    note_history(db, device["id"], f"Returned{' by ' + who if who else ''} · {coll['name']}")
    db.commit()
    result = "returned" if item["expected"] and who else "unexpected"
    return redirect(url_for("collections.view", result=result, last=device["id"], **back))


@bp.route("/<int:collection_id>/items/<int:device_id>/damage", methods=["POST"])
def damage(collection_id, device_id):
    db = core.get_db()
    coll = get_collection(db, collection_id)
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ? AND returned_at IS NOT NULL",
                      (collection_id, device_id)).fetchone()
    device = db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
    if item is None or device is None:
        abort(404)
    kinds = [k for k in request.form.getlist("damage") if k in DAMAGE_KINDS]
    note = core.clean(request.form.get("note"))
    if not kinds and not note:
        flash("Pick what's damaged, or write a note.", "error")
        return redirect(url_for("collections.view", collection_id=collection_id, last=device_id, result="returned"))
    damage_text = ", ".join(kinds) or "Other"
    db.execute("UPDATE collection_items SET condition = 'damaged', damage = ?, note = ?"
               " WHERE collection_id = ? AND device_id = ?", (damage_text, note, collection_id, device_id))
    if device["status"] != coll["damaged_status"]:
        update_device(db, device_id, status=coll["damaged_status"])
    note_history(db, device_id, f"Damaged at return: {damage_text}" + (f" ({note})" if note else "") + f" · {coll['name']}")
    db.commit()
    flash(f"{core.device_label(device)} marked damaged ({damage_text}). It goes in the report; no ticket of its own.",
          "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/items/<int:device_id>/good", methods=["POST"])
def good(collection_id, device_id):
    """Undo "damaged": the device goes to the good status."""
    db = core.get_db()
    coll = get_collection(db, collection_id)
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ? AND condition = 'damaged'",
                      (collection_id, device_id)).fetchone()
    if item is None:
        abort(404)
    db.execute("UPDATE collection_items SET condition = 'good', damage = NULL, note = NULL"
               " WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    update_device(db, device_id, status=coll["good_status"])
    note_history(db, device_id, "Not damaged after all")
    db.commit()
    flash("Marked as good.", "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/items/<int:device_id>/undo", methods=["POST"])
def undo(collection_id, device_id):
    """A scan by mistake: put the device back the way it was (a damage ticket stays, with a note)."""
    db = core.get_db()
    get_collection(db, collection_id)
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ? AND returned_at IS NOT NULL",
                      (collection_id, device_id)).fetchone()
    if item is None:
        abort(404)
    update_device(db, device_id, status=item["prev_status"], location_id=item["prev_location_id"],
                  assigned_to=item["prev_assigned_to"])
    note_history(db, device_id, "Return undone (scanned by mistake)")
    if item["expected"]:
        db.execute("UPDATE collection_items SET returned_at = NULL, condition = NULL, damage = NULL, note = NULL"
                   " WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    else:
        db.execute("DELETE FROM collection_items WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    db.commit()
    flash("Undone: the device is back the way it was.", "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/finish", methods=["POST"])
def finish(collection_id):
    """Finish (scans stop changing anything) and send the report; or reopen."""
    db = core.get_db()
    get_collection(db, collection_id)
    if request.form.get("reopen") == "1":
        db.execute("UPDATE collections SET closed_at = NULL WHERE id = ?", (collection_id,))
        db.commit()
        flash("Reopened: you can scan again.", "success")
        return redirect(url_for("collections.view", collection_id=collection_id))
    db.execute("UPDATE collections SET closed_at = datetime('now') WHERE id = ?", (collection_id,))
    db.commit()
    reported(*send_report(db, get_collection(db, collection_id)), finished=True)
    return redirect(url_for("collections.view", collection_id=collection_id))


@bp.route("/<int:collection_id>/report", methods=["POST"])
def report(collection_id):
    db = core.get_db()
    reported(*send_report(db, get_collection(db, collection_id)))
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


def reported(ticket_id, error, finished=False):
    start = "Finished. " if finished else ""
    if error:
        flash(f"{start}The report is on ticket #{ticket_id}, but the email wasn't sent: {error}.", "error")
    else:
        flash(f"{start}Report emailed to the IT team and saved on ticket #{ticket_id}.", "success")


@bp.route("/<int:collection_id>/delete", methods=["POST"])
def delete(collection_id):
    """Remove the collection's lists. Devices and tickets are not changed."""
    db = core.get_db()
    coll = get_collection(db, collection_id)
    db.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
    db.commit()
    flash(f"Deleted {coll['name']}. Devices, their history and tickets were not changed.", "success")
    return redirect(url_for("collections.index"))


def cell(value):
    """A CSV cell that a spreadsheet won't run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@bp.route("/<int:collection_id>/export.csv")
def export(collection_id):
    db = core.get_db()
    coll = get_collection(db, collection_id)
    view = request.args.get("view") if request.args.get("view") in VIEWS else "all"
    return Response(csv_text(items(db, collection_id, view)).encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="{slug(coll["name"])}-{VIEWS[view].lower().replace(" ", "-")}.csv"'})
