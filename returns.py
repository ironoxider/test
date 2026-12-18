"""Collections: scan devices back in, e.g. every Chromebook at the end of the year.

Starting a collection lists every device assigned to someone (optionally one category) as "still out".
Each scan marks a device returned: "Assigned to" is cleared (devices go back in the pool), its status
becomes In Storage (or what the collection says) and the history notes who returned it. A damaged one
gets the damaged status instead and a quiet help desk ticket (no email) with the student as requester,
so every damage report can be found in one list, on the collection and in the help desk.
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
        "SELECT ci.*, d.asset_tag, d.name, d.serial_number, d.model, d.status, t.status AS ticket_status"
        " FROM collection_items ci JOIN devices d ON d.id = ci.device_id"
        " LEFT JOIN tickets t ON t.id = ci.ticket_id"
        f" WHERE ci.collection_id = ?{where} ORDER BY {order}", (collection_id,)).fetchall()


def update_device(db, device_id, **changes):
    """Change a device's fields through save_device, so each change lands in its history."""
    data = dict(db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone())
    data.update(changes)
    core.save_device(db, data, device_id)


def note_history(db, device_id, text):
    db.execute("INSERT INTO device_history (device_id, field, new_value) VALUES (?, 'collection', ?)", (device_id, text))


def ticket_category(db):
    """The help desk category damage tickets use (added to the list the first time)."""
    return core.ensure_option(db, "ticket_category", TICKET_CATEGORY)


def damage_ticket(db, coll, item, device, damage, note):
    """Open (or update) the quiet ticket for a damaged return. No email: the requester has no address."""
    import helpdesk
    text = f"{damage}" + (f"\n\n{note}" if note else "")
    if item["ticket_id"] and db.execute("SELECT 1 FROM tickets WHERE id = ?", (item["ticket_id"],)).fetchone():
        helpdesk.add_message(db, item["ticket_id"], "note", f"Damage updated: {text}")
        db.execute("UPDATE tickets SET subject = ?, updated_at = datetime('now') WHERE id = ?",
                   (f"Return damage: {damage} ({core.device_label(device)})", item["ticket_id"]))
        return item["ticket_id"]
    cur = db.execute(
        "INSERT INTO tickets (subject, requester_name, status, priority, category, location_id, source)"
        " VALUES (?, ?, 'Open', 'Normal', ?, ?, 'collection')",
        (f"Return damage: {damage} ({core.device_label(device)})", item["assigned_to"], ticket_category(db),
         coll["location_id"] or device["location_id"]))
    ticket_id = cur.lastrowid
    who = item["assigned_to"] or "(not assigned to anyone)"
    helpdesk.add_message(db, ticket_id, "description",
                         f"Returned damaged in {coll['name']} by {who}.\n\nDamage: {text}", item["assigned_to"])
    helpdesk.add_message(db, ticket_id, "event", f"Ticket created from {coll['name']}.")
    helpdesk.link_devices(db, helpdesk.get_ticket(db, ticket_id), [device])
    return ticket_id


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
    ticket_id = damage_ticket(db, coll, item, device, damage_text, note)
    db.execute("UPDATE collection_items SET condition = 'damaged', damage = ?, note = ?, ticket_id = ?"
               " WHERE collection_id = ? AND device_id = ?", (damage_text, note, ticket_id, collection_id, device_id))
    if device["status"] != coll["damaged_status"]:
        update_device(db, device_id, status=coll["damaged_status"])
    db.commit()
    flash(f"{core.device_label(device)} marked damaged ({damage_text}) · ticket #{ticket_id}.", "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/items/<int:device_id>/good", methods=["POST"])
def good(collection_id, device_id):
    """Undo "damaged": the device goes to the good status and its ticket is closed with a note."""
    import helpdesk
    db = core.get_db()
    coll = get_collection(db, collection_id)
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ? AND condition = 'damaged'",
                      (collection_id, device_id)).fetchone()
    if item is None:
        abort(404)
    db.execute("UPDATE collection_items SET condition = 'good', damage = NULL, note = NULL"
               " WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    update_device(db, device_id, status=coll["good_status"])
    if item["ticket_id"] and db.execute("SELECT 1 FROM tickets WHERE id = ? AND status != 'Closed'",
                                        (item["ticket_id"],)).fetchone():
        helpdesk.add_message(db, item["ticket_id"], "event", "Marked as not damaged after all; ticket closed.")
        db.execute("UPDATE tickets SET status = 'Closed', closed_at = datetime('now'), updated_at = datetime('now')"
                   " WHERE id = ?", (item["ticket_id"],))
    db.commit()
    flash("Marked as good.", "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/items/<int:device_id>/undo", methods=["POST"])
def undo(collection_id, device_id):
    """A scan by mistake: put the device back the way it was (a damage ticket stays, with a note)."""
    import helpdesk
    db = core.get_db()
    get_collection(db, collection_id)
    item = db.execute("SELECT * FROM collection_items WHERE collection_id = ? AND device_id = ? AND returned_at IS NOT NULL",
                      (collection_id, device_id)).fetchone()
    if item is None:
        abort(404)
    update_device(db, device_id, status=item["prev_status"], location_id=item["prev_location_id"],
                  assigned_to=item["prev_assigned_to"])
    note_history(db, device_id, "Return undone (scanned by mistake)")
    if item["ticket_id"] and db.execute("SELECT 1 FROM tickets WHERE id = ?", (item["ticket_id"],)).fetchone():
        helpdesk.add_message(db, item["ticket_id"], "event", "The return scan was undone.")
    if item["expected"]:
        db.execute("UPDATE collection_items SET returned_at = NULL, condition = NULL, damage = NULL, note = NULL,"
                   " ticket_id = NULL WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    else:
        db.execute("DELETE FROM collection_items WHERE collection_id = ? AND device_id = ?", (collection_id, device_id))
    db.commit()
    flash("Undone: the device is back the way it was.", "success")
    return redirect(url_for("collections.view", collection_id=collection_id, view=request.form.get("view") or "out"))


@bp.route("/<int:collection_id>/finish", methods=["POST"])
def finish(collection_id):
    db = core.get_db()
    get_collection(db, collection_id)
    reopen = request.form.get("reopen") == "1"
    db.execute("UPDATE collections SET closed_at = " + ("NULL" if reopen else "datetime('now')") + " WHERE id = ?",
               (collection_id,))
    db.commit()
    flash("Reopened: you can scan again." if reopen else "Finished. The lists stay here; reopen it to scan more.",
          "success")
    return redirect(url_for("collections.view", collection_id=collection_id))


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
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Asset tag", "Name", "Model", "Serial number", "Assigned to", "Result", "Returned at (UTC)",
                "Damage", "Damage note", "Ticket"])
    for r in items(db, collection_id, view):
        result = "Still out" if not r["returned_at"] else ("Damaged" if r["condition"] == "damaged" else "Returned")
        if r["returned_at"] and not r["expected"]:
            result += " (not on the list)"
        w.writerow([cell(v) for v in (r["asset_tag"], r["name"], r["model"], r["serial_number"], r["assigned_to"],
                                      result, r["returned_at"], r["damage"], r["note"],
                                      f"#{r['ticket_id']}" if r["ticket_id"] else "")])
    slug = "".join(ch if ch.isalnum() else "-" for ch in coll["name"].lower()).strip("-") or "collection"
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-{VIEWS[view].lower().replace(" ", "-")}.csv"'})
