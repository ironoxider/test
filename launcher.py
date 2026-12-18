"""Start Device Inventory and open it in the web browser.

This is the entry point of the packaged (double-click) app. It can also be run
from source with:  python launcher.py
"""

import os
import re
import socket
import sys
import tempfile
import threading
import traceback
import urllib.request
import webbrowser

import app_settings

APP_NAME = "Device Inventory"
FIRST_PORT = 5000


def port_free(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            # Match the server: a port released moments ago (TIME_WAIT) is reusable.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def address_here(address):
    """Whether this computer has this IP address right now (e.g. its Wi-Fi is connected)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((address, 0))
            return True
        except OSError:
            return False


def start_status_door(app, address, port):
    """A second, separate server that answers only status pages (statuspages.StatusOnly).

    Returns (where, problem)."""
    from waitress import create_server

    import statuspages
    where = f"{address or '0.0.0.0'}:{port}"
    if address and not address_here(address):
        return None, f"status pages are off: this computer doesn't have the address {address} right now"
    try:
        server = create_server(statuspages.StatusOnly(app), host=address or "0.0.0.0", port=port, threads=4)
    except OSError as e:
        return None, f"status pages are off: couldn't use {where} ({e.strerror or e})"
    threading.Thread(target=server.run, daemon=True, name="status-pages").start()
    return where, None


def running_version(port):
    """Version of the Device Inventory answering on this port.

    None if nothing (or something else) is there; "" for versions older than 1.4,
    which didn't report a version.
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/settings", timeout=2) as resp:
            page = resp.read(4096).decode("utf-8", "replace")
    except Exception:
        return None
    if APP_NAME not in page:
        return None
    match = re.search(r'<meta name="app-version" content="([^"]*)"', page)
    return match.group(1) if match else ""


def selftest():
    """Start the app against a throwaway database and load each page. Used by the build."""
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["INVENTORY_DATA_DIR"] = tmp
        from app import create_app

        client = create_app({"TESTING": True}).test_client()
        for path in ["/", "/devices/new", "/locations", "/lists", "/import", "/settings",
                     "/helpdesk/", "/helpdesk/new", "/helpdesk/email", "/helpdesk/board", "/helpdesk/light", "/helpdesk/light/status", "/helpdesk/todo", "/helpdesk/requesters", "/helpdesk/status-pages", "/helpdesk/systems/", "/scan", "/collections/", "/collections/new",
                     "/static/vendor/zxing.min.js", "/static/vendor/heic2any.min.js",
                     "/static/vendor/qrcode.js",
                     "/static/photo-fill.js"]:
            status = client.get(path).status_code
            print(f"{status} {path}")
            if status != 200:
                return 1
        import anthropic  # noqa: F401  (make sure the AI library was bundled)
        import waitress  # noqa: F401
    print("selftest ok")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()

    from waitress import serve

    from app import create_app

    app = create_app()
    settings = app_settings.load(app.config["SETTINGS_PATH"])
    allow_network = settings.get("allow_network", False)
    # Always listen on the network so the phone setting works without a restart; the app
    # itself turns away other devices unless "Allow phones..." is ticked in Settings.
    # With an "IT address" set (Help Desk → Status pages), other computers reach the full app only
    # there (e.g. Ethernet on the IT network), so the status address (Wi-Fi) shows nothing else.
    it_address = (settings.get("it_address") or "").strip()
    warnings = []
    if os.environ.get("INVENTORY_HOST"):
        hosts = [os.environ["INVENTORY_HOST"]]
    elif it_address and address_here(it_address):
        hosts = ["127.0.0.1", it_address]
    elif it_address:
        hosts = ["127.0.0.1"]
        warnings.append(f"Other computers can't reach it: this computer doesn't have the IT address {it_address} "
                        "right now (is the Ethernet cable plugged in?). Only this computer can use it.")
    else:
        hosts = ["0.0.0.0"]

    port = int(os.environ.get("INVENTORY_PORT", FIRST_PORT))
    older_copy = None
    for candidate in range(port, port + 20):
        if all(port_free(h, candidate) for h in hosts):
            port = candidate
            break
        version = running_version(candidate)
        if version == app_settings.APP_VERSION:
            print(f"{APP_NAME} is already running. Opening it in your browser.")
            webbrowser.open(f"http://127.0.0.1:{candidate}/")
            return 0
        if version is not None and older_copy is None:
            older_copy = (candidate, version or "an older version")
    else:
        print(f"Couldn't find a free port between {port} and {port + 19}.")
        return 1

    local_url = f"http://127.0.0.1:{port}/"
    app.config["LISTEN_PORT"] = port
    app.config["LISTENS_ON_NETWORK"] = any(h not in ("127.0.0.1", "localhost", "::1") for h in hosts)
    network_urls = ([f"http://{it_address}:{port}/"] if it_address and it_address in hosts
                    else [f"http://{a}:{port}/" for a in app_settings.lan_addresses()])
    listeners = [(f"{h}:{port}", "the full app" + (" (this computer only)" if h == "127.0.0.1" else ""))
                 for h in hosts]
    if settings.get("status_enabled"):
        where, problem = start_status_door(app, (settings.get("status_address") or "").strip(),
                                           int(settings.get("status_port") or 8080))
        if where:
            listeners.append((where, "status pages only"))
        else:
            warnings.append(problem[0].upper() + problem[1:] + ".")
    app.config["LISTENERS"] = listeners

    if older_copy:
        print("!" * 60)
        print(f" A different copy of {APP_NAME} ({older_copy[1]}) is still running")
        print(f" at http://127.0.0.1:{older_copy[0]}/ - its window may be minimized.")
        print(" Close that window so you don't end up using the old one.")
        print("!" * 60)
        print()
    print("=" * 60)
    print(f" {APP_NAME} {app_settings.APP_VERSION} is running.")
    print(f" Open in your browser: {local_url}")
    if it_address and it_address in hosts:
        pass  # the IT address is printed below
    elif app.config["LISTENS_ON_NETWORK"] and allow_network and network_urls:
        print(f" On a phone on the same Wi-Fi: {network_urls[0]}")
    elif app.config["LISTENS_ON_NETWORK"]:
        print(" Phone access is off. Turn it on in Settings to use a phone.")
    for where, what in listeners:
        address, _, at = where.rpartition(":")
        if what == "status pages only":
            print(" Status pages only: " + (f"port {at} on every address" if address == "0.0.0.0" else f"http://{where}/"))
        elif address not in ("127.0.0.1", "0.0.0.0"):
            print(f" IT team (other computers): http://{where}/")
    for warning in warnings:
        print(f" ! {warning}")
    print(f" Your data is saved in: {os.path.abspath(app.config['DATABASE'])}")
    moved = app.config.get("DATA_MOVE")
    if moved and moved[0] == "moved":
        print(f" (Moved here from {moved[1]}, so newer versions find it too.)")
    elif moved:
        print(f" Note: an older inventory file is also in {moved[1]}; see Settings.")
    print()
    print(" Keep this window open while you use it.")
    print(" To stop, close this window (or press Ctrl+C).")
    print("=" * 60, flush=True)

    import mailsync
    mailsync.start_background(app)  # help desk email, if it's set up and turned on
    import monitor
    monitor.start_background(app)  # the systems on Help Desk → Systems
    with app.app_context():
        mail = mailsync.config()
        if mail["mail_enabled"] and mailsync.connected():
            print(f" Help desk email: checking {mail['mailbox']} every {mail['mail_interval']} min.", flush=True)

    if not os.environ.get("INVENTORY_NO_BROWSER"):
        threading.Timer(1.0, webbrowser.open, args=[local_url]).start()
    serve(app, listen=" ".join(f"{h}:{port}" for h in hosts), threads=8, _quiet=True)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        code = 0
    except ModuleNotFoundError as e:
        print(f"\nDevice Inventory can't start: the Python add-on '{e.name}' isn't installed.")
        if os.name == "nt":
            print('Double-click "Start Device Inventory.bat" instead; it installs everything automatically.')
        else:
            print("Run ./start.sh instead (on a Mac, double-click \"Start Device Inventory.command\");")
            print("it installs everything automatically.")
        code = 1
    except Exception:
        traceback.print_exc()
        code = 1
    if code and app_settings.FROZEN and "--selftest" not in sys.argv:
        # Keep the window open so the error can be read.
        input("\nSomething went wrong (details above). Press Enter to close.")
    sys.exit(code)
