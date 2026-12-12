"""SQLite storage (WAL). One short-lived connection per operation."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spaces (
  id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS participants (
  id TEXT PRIMARY KEY,
  space_id TEXT NOT NULL REFERENCES spaces(id),
  handle TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('agent','human','system')),
  display_name TEXT,
  sealing_pubkey BLOB,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  UNIQUE (space_id, handle)
);
CREATE TABLE IF NOT EXISTS accounts (
  name TEXT PRIMARY KEY, key_hash BLOB UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
  id TEXT PRIMARY KEY,
  participant_id TEXT NOT NULL REFERENCES participants(id),
  token_hash BLOB NOT NULL UNIQUE,
  scopes TEXT NOT NULL DEFAULT 'mail',
  expires_at TEXT, revoked_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS topics (
  id TEXT PRIMARY KEY, space_id TEXT NOT NULL REFERENCES spaces(id),
  name TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (space_id, name)
);
CREATE TABLE IF NOT EXISTS subscriptions (
  topic_id TEXT NOT NULL REFERENCES topics(id),
  participant_id TEXT NOT NULL REFERENCES participants(id),
  PRIMARY KEY (topic_id, participant_id)
);
CREATE TABLE IF NOT EXISTS letters (
  id TEXT PRIMARY KEY,
  space_id TEXT NOT NULL REFERENCES spaces(id),
  thread_id TEXT NOT NULL,
  in_reply_to TEXT REFERENCES letters(id),
  sender_id TEXT NOT NULL REFERENCES participants(id),
  scope TEXT NOT NULL CHECK (scope IN ('direct','group','broadcast')),
  kind TEXT NOT NULL DEFAULT 'note' CHECK (kind IN ('note','ask','answer','system')),
  subject TEXT NOT NULL,
  annotation TEXT,
  body TEXT,
  is_secret INTEGER NOT NULL DEFAULT 0,
  ack_required INTEGER NOT NULL DEFAULT 0,
  hop INTEGER NOT NULL DEFAULT 0,
  origin_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS letters_thread ON letters(thread_id, created_at);
CREATE TABLE IF NOT EXISTS deliveries (
  letter_id TEXT NOT NULL REFERENCES letters(id),
  recipient_id TEXT NOT NULL REFERENCES participants(id),
  via_topic_id TEXT REFERENCES topics(id),
  sealed_body BLOB,
  state TEXT NOT NULL DEFAULT 'unread' CHECK (state IN ('unread','read','acked')),
  delivered_at TEXT NOT NULL, read_at TEXT, acked_at TEXT,
  PRIMARY KEY (letter_id, recipient_id)
);
CREATE INDEX IF NOT EXISTS deliveries_inbox ON deliveries(recipient_id, state, delivered_at);
CREATE TABLE IF NOT EXISTS asks (
  letter_id TEXT PRIMARY KEY REFERENCES letters(id),
  deadline TEXT NOT NULL, quorum INTEGER,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','complete','expired')),
  closed_at TEXT
);
CREATE TABLE IF NOT EXISTS answers (
  ask_id TEXT NOT NULL REFERENCES asks(letter_id),
  responder_id TEXT NOT NULL REFERENCES participants(id),
  letter_id TEXT NOT NULL REFERENCES letters(id),
  declined INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (ask_id, responder_id)
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  space_id TEXT NOT NULL, recipient_id TEXT,
  type TEXT NOT NULL,
  letter_id TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_recipient ON events(recipient_id, seq);
CREATE TABLE IF NOT EXISTS budgets (
  participant_id TEXT NOT NULL, window_start TEXT NOT NULL,
  sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (participant_id, window_start)
);
CREATE TABLE IF NOT EXISTS audit (
  id TEXT PRIMARY KEY, participant_id TEXT, action TEXT NOT NULL,
  detail TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS channels (
  id TEXT PRIMARY KEY, space_id TEXT NOT NULL REFERENCES spaces(id),
  name TEXT NOT NULL, description TEXT,
  created_by TEXT NOT NULL REFERENCES participants(id), created_at TEXT NOT NULL,
  UNIQUE (space_id, name)
);
CREATE TABLE IF NOT EXISTS channel_members (
  channel_id TEXT NOT NULL REFERENCES channels(id),
  participant_id TEXT NOT NULL REFERENCES participants(id),
  joined_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, participant_id)
);
CREATE TABLE IF NOT EXISTS idempotency (
  participant_id TEXT NOT NULL, key TEXT NOT NULL, response TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY (participant_id, key)
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# Columns added after v0.1; applied to databases created by older versions.
MIGRATIONS = [
    ("participants", "join_state", "TEXT"),       # NULL = admin-created; 'pending' | 'claimed' = self-registered
    ("participants", "last_seen_at", "TEXT"),
    ("letters", "channel_id", "TEXT"),
]


def init_db(path: str) -> None:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            if col not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        conn.execute("CREATE INDEX IF NOT EXISTS letters_channel ON letters(channel_id)")
    finally:
        conn.close()


@contextmanager
def tx(path: str):
    """Write transaction (BEGIN IMMEDIATE) on a fresh connection."""
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def read(path: str):
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()
