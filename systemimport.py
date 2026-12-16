"""Adding many systems at once from a CSV (e.g. every access point at a campus): Systems → Import.

Any spreadsheet export works: the columns for the name and the address (IP or host name) are guessed
from the headings and can be changed on the preview; other columns (location, model, MAC...) can go
into each system's notes. Rows without an address, and systems already on the list, are left out.
"""

import csv
import io
import ipaddress
import re

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000
NAME_HEADINGS = ("name", "ap name", "access point", "device name", "device", "label", "system", "hostname", "host name", "ap")
ADDRESS_HEADINGS = ("ip", "ip address", "ipv4", "ipv4 address", "address", "management ip", "mgmt ip", "lan ip",
                    "host", "hostname", "host name", "fqdn", "dns name")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


class ImportError_(Exception):
    pass


def read(data):
    """(headings, rows) from CSV bytes or text; the first non-empty row is the headings."""
    if isinstance(data, bytes):
        if len(data) > MAX_BYTES:
            raise ImportError_("That file is too big (over 2 MB) for a list of systems.")
        for encoding in ("utf-8-sig", "cp1252"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
    else:
        text = data
    text = text.strip()
    if not text:
        raise ImportError_("The file is empty.")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ImportError_("The file needs a row of headings and at least one row below it.")
    headings, rows = rows[0], rows[1:MAX_ROWS + 1]
    width = len(headings)
    rows = [(r + [""] * width)[:width] for r in rows]
    return [h or f"Column {i + 1}" for i, h in enumerate(headings)], rows


def looks_like_address(value):
    value = (value or "").strip()
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return bool(HOST_RE.match(value)) and "." in value


def guess(headings, rows):
    """{"name": column, "address": column} from the headings (then from the values for the address)."""
    lowered = [re.sub(r"[_\s]+", " ", h.lower()).strip() for h in headings]

    def find(options, avoid=None):
        for option in options:
            for i, h in enumerate(lowered):
                if h == option and i != avoid:
                    return i
        for option in options:
            for i, h in enumerate(lowered):
                if option in h and i != avoid and "mac" not in h:
                    return i
        return None

    address = find(ADDRESS_HEADINGS[:8])  # an IP column beats a host name
    if address is None:
        scores = [sum(looks_like_address(r[i]) and any(ch.isdigit() for ch in r[i]) for r in rows[:50])
                  for i in range(len(headings))]
        best = max(range(len(headings)), key=lambda i: scores[i])
        address = best if scores[best] else find(ADDRESS_HEADINGS)
    name = find(NAME_HEADINGS, avoid=address)
    if name is None:
        name = next((i for i in range(len(headings)) if i != address), address)
    return {"name": name, "address": address}


def plan(existing, headings, rows, name_col, address_col, note_cols=(), prefix=""):
    """What the import would add: [{name, target, notes, skip}] (skip says why a row is left out).

    `existing` is a set of lower-case addresses already on the list (for this kind of check)."""
    out, seen = [], set(existing)
    for r in rows:
        target = re.sub(r"^\w+://", "", r[address_col]).split("/")[0].strip() if address_col is not None else ""
        name = (r[name_col].strip() if name_col is not None else "") or target
        name = f"{prefix}{name}".strip()[:100]
        notes = "; ".join(f"{headings[i]}: {r[i]}" for i in note_cols if r[i].strip())[:500] or None
        skip = None
        if not target:
            skip = "no address"
        elif not looks_like_address(target):
            skip = "not an IP address or host name"
        elif target.lower() in existing:
            skip = "already on the list"
        elif target.lower() in seen:
            skip = "same address as another row"
        if not skip:
            seen.add(target.lower())
        out.append({"name": name or target, "target": target, "notes": notes, "skip": skip})
    return out
