"""Status pages: staff check on their own request with a private link, without signing in.

Each ticket gets an unguessable link (/status/<token>), sent in the automatic reply. The page shows
only what the requester already knows: their subject, where it stands (Received, In progress,
Waiting on you, Done), when it last changed, and a short history ("We replied by email"). It never
shows names on the IT side, notes, devices, ticket numbers or anyone else's requests.

The status pages can have their own address (e.g. this computer's Wi-Fi address, port 8080) that
answers nothing else (StatusOnly), while the full app listens only on another address (Ethernet)
for the IT team. The launcher starts both; see Help Desk → Status pages.
"""

import secrets

from flask import Blueprint, abort, current_app, make_response, render_template

import app as core
import app_settings

bp = Blueprint("status", __name__, url_prefix="/status")

DEFAULTS = {"status_enabled": False, "status_address": "", "status_port": 8080, "it_address": "",
            "status_link_base": "", "status_in_ack": True}
STEPS = ("Received", "In progress", "Waiting on you", "Done")
STEP_OF = {"New": 0, "Open": 1, "Waiting": 2, "Closed": 3}
# What the requester sees of the ticket's history (kind -> words); everything else stays with IT.
PUBLIC_KINDS = {"description": "You sent your request", "incoming": "You replied",
                "reply": "We replied by email", "auto": "We received your request", "closing": "We marked it done"}
ALLOWED_PREFIXES = ("/status/", "/static/")


def config():
    data = app_settings.load(current_app.config["SETTINGS_PATH"])
    return {k: data.get(k, v) for k, v in DEFAULTS.items()}


def token_for(db, ticket_id):
    """The ticket's private status token, made the first time it's needed."""
    row = db.execute("SELECT status_token FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    if row is None:
        return None
    if row["status_token"]:
        return row["status_token"]
    token = secrets.token_urlsafe(16)
    db.execute("UPDATE tickets SET status_token = ? WHERE id = ?", (token, ticket_id))
    return token


def link_base(cfg=None):
    """Where status links point: the address set for them, else the status address and port."""
    cfg = cfg or config()
    if cfg["status_link_base"]:
        return cfg["status_link_base"].rstrip("/")
    address = cfg["status_address"] or next(iter(app_settings.lan_addresses()), "127.0.0.1")
    port = int(cfg["status_port"] or 8080)
    return f"http://{address}" + ("" if port == 80 else f":{port}")


def status_url(db, ticket_id, cfg=None):
    return f"{link_base(cfg)}/status/{token_for(db, ticket_id)}"


@bp.route("/<token>")
def page(token):
    db = core.get_db()
    ticket = db.execute("SELECT * FROM tickets WHERE status_token = ?", (token,)).fetchone() if len(token) >= 16 else None
    if ticket is None or not config()["status_enabled"]:
        abort(404)
    history = []
    for m in db.execute("SELECT kind, created_at FROM ticket_messages WHERE ticket_id = ? ORDER BY id", (ticket["id"],)):
        words = PUBLIC_KINDS.get(m["kind"])
        if words:
            history.append((words, m["created_at"]))
    reopened = db.execute("SELECT created_at FROM ticket_messages WHERE ticket_id = ? AND kind = 'event'"
                          " AND body LIKE 'Status: Closed → %' ORDER BY id DESC LIMIT 1", (ticket["id"],)).fetchone()
    resp = make_response(render_template(
        "status.html", ticket=ticket, step=STEP_OF.get(ticket["status"], 1), steps=STEPS,
        history=list(reversed(history)), reopened=reopened))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


class StatusOnly:
    """The status address: passes status pages (and their styles and logo) to the app, nothing else."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO") or "/"
        if path.startswith(ALLOWED_PREFIXES):
            environ["inventory.status_door"] = True
            return self.app(environ, start_response)
        start_response("404 Not Found", [("Content-Type", "text/html; charset=utf-8")])
        return [b"<!doctype html><meta charset='utf-8'><title>Not found</title>"
                b"<p style='font-family:sans-serif'>This address only shows help desk request status pages. "
                b"Use the link in your email.</p>"]
