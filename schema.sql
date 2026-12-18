CREATE TABLE IF NOT EXISTS locations (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL UNIQUE COLLATE NOCASE,
    building TEXT,
    room     TEXT,
    notes    TEXT
);

CREATE TABLE IF NOT EXISTS devices (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_tag        TEXT UNIQUE COLLATE NOCASE,  -- optional for batches
    name             TEXT NOT NULL,
    category         TEXT,
    manufacturer     TEXT,
    model            TEXT,
    model_number     TEXT,
    serial_number    TEXT,
    manufacture_date TEXT,
    location_id      INTEGER REFERENCES locations(id) ON DELETE SET NULL,
    assigned_to      TEXT,
    status           TEXT NOT NULL DEFAULT 'In Service',
    purchase_date    TEXT,
    warranty_expires TEXT,
    replacement_date TEXT,
    notes            TEXT,
    is_batch         INTEGER NOT NULL DEFAULT 0,  -- 1 = identical items counted by quantity
    quantity         INTEGER NOT NULL DEFAULT 1,
    min_quantity     INTEGER,                     -- reorder below this (batches)
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_devices_location ON devices(location_id);

CREATE TABLE IF NOT EXISTS device_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id  INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    changed_at TEXT NOT NULL DEFAULT (datetime('now')),
    field      TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_device ON device_history(device_id);

-- Choices for the drop-downs managed on the Lists page.
CREATE TABLE IF NOT EXISTS options (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,  -- category, status, ticket_category, technician
    name       TEXT NOT NULL COLLATE NOCASE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, name)
);

-- Help desk: tickets, the devices each one is about, and its conversation.
CREATE TABLE IF NOT EXISTS tickets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    subject           TEXT NOT NULL,
    requester_name    TEXT,
    requester_email   TEXT,
    status            TEXT NOT NULL DEFAULT 'Open',    -- New, Open, Waiting, Closed
    priority          TEXT NOT NULL DEFAULT 'Normal',  -- Low, Normal, High, Urgent
    category          TEXT,
    assigned_to       TEXT,
    location_id       INTEGER REFERENCES locations(id) ON DELETE SET NULL,
    source            TEXT NOT NULL DEFAULT 'manual',  -- manual, email, spiceworks
    spiceworks_number TEXT,
    gmail_thread_id   TEXT,                            -- the ticket's email thread
    unread            INTEGER NOT NULL DEFAULT 0,      -- 1 = new email or reply nobody has opened yet
    alerted_at        TEXT,                            -- when it last asked for the office light
    alert_reason      TEXT,                            -- new, reply or urgent
    status_token      TEXT,                            -- the requester's private status link (statuspages.py)
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_hd_tickets_status ON tickets(status);
CREATE INDEX IF NOT EXISTS idx_hd_tickets_location ON tickets(location_id);

CREATE TABLE IF NOT EXISTS ticket_devices (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    PRIMARY KEY (ticket_id, device_id)
);

CREATE INDEX IF NOT EXISTS idx_ticket_devices_device ON ticket_devices(device_id);

-- kind: description (the original request), note (internal), reply (to the requester),
-- auto (the automatic "we got it" email), notify (an email to the IT team about the ticket),
-- incoming (a reply from the requester), event (a change such as "Status: Open -> Closed").
CREATE TABLE IF NOT EXISTS ticket_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id  INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    author       TEXT,
    author_email TEXT,
    body         TEXT NOT NULL,
    message_id   TEXT,  -- the email's Message-ID header, to match replies
    gmail_id     TEXT,  -- Gmail's id for the email, so it's only imported once
    gmail_thread_id TEXT,  -- the Gmail conversation an email we sent is in (team emails have their own)
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_ticket_messages_ticket ON ticket_messages(ticket_id);
CREATE INDEX IF NOT EXISTS idx_ticket_messages_message_id ON ticket_messages(message_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ticket_messages_gmail ON ticket_messages(gmail_id);
CREATE INDEX IF NOT EXISTS idx_tickets_thread ON tickets(gmail_thread_id);

-- Every email this copy of Device Inventory took from the mailbox (imported or skipped), so it can
-- tell when another copy is reading the same mailbox.
CREATE TABLE IF NOT EXISTS mail_seen (
    gmail_id TEXT PRIMARY KEY,
    seen_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Files that came with help desk email (attachments and pasted pictures), kept in attachments/<ticket>/.
CREATE TABLE IF NOT EXISTS ticket_attachments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    message_id   INTEGER REFERENCES ticket_messages(id) ON DELETE CASCADE,
    filename     TEXT NOT NULL,
    content_type TEXT,
    size         INTEGER,
    stored_name  TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ticket_attachments_ticket ON ticket_attachments(ticket_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_status_token ON tickets(status_token);

-- Servers and systems the systems monitor watches (monitor.py; Help Desk → Systems).
-- kind: ping, tcp (a port), http (a web page) or dns (a DNS server answers a lookup of `expect`).
-- status changes only when a system goes down or comes back; live results are kept in memory.
CREATE TABLE IF NOT EXISTS monitors (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    kind         TEXT NOT NULL,
    target       TEXT NOT NULL,             -- host name or IP address; the URL for http
    port         INTEGER,
    expect       TEXT,                      -- http: text the page must contain; dns: the name to look up
    interval_s   INTEGER NOT NULL DEFAULT 60,
    timeout_s    INTEGER NOT NULL DEFAULT 5,
    failures     INTEGER NOT NULL DEFAULT 2, -- failed checks in a row before it counts as down
    insecure     INTEGER NOT NULL DEFAULT 0, -- http: accept self-signed certificates
    critical     INTEGER NOT NULL DEFAULT 1, -- going down turns on the office light and the siren
    enabled      INTEGER NOT NULL DEFAULT 1,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    notes        TEXT,
    status       TEXT NOT NULL DEFAULT 'unknown', -- up, down or unknown
    status_since TEXT,
    last_error   TEXT,
    alerted_at   TEXT,                      -- when it went down (if critical), for the office light
    sensor_state TEXT,                      -- frigga sensors: the alarms in progress and the last reading (JSON)
    board        TEXT NOT NULL DEFAULT 'always', -- on the board: 'always', or 'down' (only while it's down)
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Each time a system went down or came back up (for the log and uptime figures).
CREATE TABLE IF NOT EXISTS monitor_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    status     TEXT NOT NULL,
    detail     TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_monitor_events_monitor ON monitor_events(monitor_id, created_at);

-- Each system's checks summed up by the hour (for the response-time chart): one row per hour, written
-- when the hour is over, so the disk isn't written to on every check.
CREATE TABLE IF NOT EXISTS monitor_hourly (
    monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    hour       TEXT NOT NULL,              -- UTC, 'YYYY-MM-DD HH:00:00'
    checks     INTEGER NOT NULL DEFAULT 0,
    fails      INTEGER NOT NULL DEFAULT 0,
    ms_total   REAL NOT NULL DEFAULT 0,    -- of the successful checks
    ms_count   INTEGER NOT NULL DEFAULT 0,
    ms_max     REAL,
    PRIMARY KEY (monitor_id, hour)
);

-- Collections (2.16): e.g. the end-of-year Chromebook return. Each scan marks a device returned, good or damaged.
CREATE TABLE IF NOT EXISTS collections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    category        TEXT,                               -- which assigned devices are expected back (NULL = all)
    good_status     TEXT NOT NULL DEFAULT 'In Storage',
    damaged_status  TEXT NOT NULL DEFAULT 'In Repair',
    location_id     INTEGER REFERENCES locations(id) ON DELETE SET NULL,  -- where returned devices go (NULL = unchanged)
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at       TEXT,
    ticket_id       INTEGER REFERENCES tickets(id) ON DELETE SET NULL,  -- the one report ticket
    reported_at     TEXT                                -- when the report was last sent
);

CREATE TABLE IF NOT EXISTS collection_items (
    collection_id    INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    device_id        INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    assigned_to      TEXT,         -- who had it when the collection started (or when it was scanned)
    expected         INTEGER NOT NULL DEFAULT 1,  -- 0 = scanned but wasn't on the list
    returned_at      TEXT,
    condition        TEXT,         -- good, damaged
    damage           TEXT,         -- e.g. "Cracked screen, Keyboard"
    note             TEXT,
    prev_status      TEXT,         -- for Undo
    prev_location_id INTEGER,
    prev_assigned_to TEXT,
    PRIMARY KEY (collection_id, device_id)
);

CREATE INDEX IF NOT EXISTS idx_collection_items_device ON collection_items(device_id);
