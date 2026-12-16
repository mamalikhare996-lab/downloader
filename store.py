"""SQLite storage: users, stats, settings, cookies."""
import os
import sqlite3
import time

DB_PATH = os.environ.get("DB_PATH", "data/dl.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    uid         INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    joined_at   INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    downloads   INTEGER DEFAULT 0,
    bytes_total INTEGER DEFAULT 0,
    banned      INTEGER DEFAULT 0,
    is_premium  INTEGER DEFAULT 0,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS downloads (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    uid       INTEGER NOT NULL,
    ts        INTEGER NOT NULL,
    kind      TEXT,
    host      TEXT,
    url       TEXT,
    ok        INTEGER,
    size      INTEGER DEFAULT 0,
    seconds   REAL DEFAULT 0,
    error     TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS retry (
    token TEXT PRIMARY KEY,
    uid   INTEGER NOT NULL,
    url   TEXT NOT NULL,
    kind  TEXT,
    ts    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    uid    INTEGER,
    ts     INTEGER,
    text   TEXT,
    seen   INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_dl_uid ON downloads(uid);
CREATE INDEX IF NOT EXISTS idx_dl_ts ON downloads(ts);
"""

DEFAULTS = {
    "adult_enabled": "1",
    "force_join": "",          # chat|link|title per line
    "force_join_on": "1",      # master switch for forced joining
    "free_daily_limit": "30",
    "max_upload_mb": "1900",
    "maintenance": "0",
    "welcome": "",
    "max_duration_sec": "3600",
    "adult_vanish": "1",       # self-destruct adult files
    "adult_vanish_sec": "30",  # countdown before deletion
}


def conn():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init():
    with conn() as c:
        c.executescript(SCHEMA)
        for k, v in DEFAULTS.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))


# ------------------------------------------------------------------ users
def touch_user(uid, username=None, first_name=None):
    now = int(time.time())
    with conn() as c:
        c.execute(
            "INSERT INTO users(uid,username,first_name,joined_at,last_seen) VALUES(?,?,?,?,?) "
            "ON CONFLICT(uid) DO UPDATE SET last_seen=?, username=COALESCE(?,username), "
            "first_name=COALESCE(?,first_name)",
            (uid, username, first_name, now, now, now, username, first_name),
        )


def get_user(uid):
    with conn() as c:
        r = c.execute("SELECT * FROM users WHERE uid=?", (uid,)).fetchone()
    return dict(r) if r else None


def set_flag(uid, field, value):
    assert field in ("banned", "is_premium")
    with conn() as c:
        c.execute(f"UPDATE users SET {field}=? WHERE uid=?", (1 if value else 0, uid))


def all_users(limit=50, offset=0, search=None):
    q = "SELECT * FROM users"
    args = []
    if search:
        q += " WHERE CAST(uid AS TEXT) LIKE ? OR username LIKE ? OR first_name LIKE ?"
        like = f"%{search}%"
        args = [like, like, like]
    q += " ORDER BY last_seen DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    with conn() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def count_users():
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


# ------------------------------------------------------------------ downloads
def log_download(uid, kind, host, url, ok, size=0, seconds=0.0, error=None):
    now = int(time.time())
    with conn() as c:
        c.execute("INSERT INTO downloads(uid,ts,kind,host,url,ok,size,seconds,error) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",
                  (uid, now, kind, host, url, 1 if ok else 0, size, seconds, error))
        if ok:
            c.execute("UPDATE users SET downloads=downloads+1, bytes_total=bytes_total+? WHERE uid=?",
                      (size, uid))


def user_downloads_today(uid):
    since = int(time.time()) - 86400
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM downloads WHERE uid=? AND ts>? AND ok=1",
                         (uid, since)).fetchone()[0]


def user_history(uid, limit=10):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM downloads WHERE uid=? ORDER BY ts DESC LIMIT ?", (uid, limit))]


def recent_downloads(limit=15):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM downloads ORDER BY ts DESC LIMIT ?", (limit,))]


def top_hosts(limit=8):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT host, COUNT(*) n FROM downloads WHERE ok=1 AND host<>'' "
            "GROUP BY host ORDER BY n DESC LIMIT ?", (limit,))]


def top_users(limit=8):
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT uid, username, first_name, downloads FROM users "
            "ORDER BY downloads DESC LIMIT ?", (limit,))]


def stats():
    day = int(time.time()) - 86400
    with conn() as c:
        total = c.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        ok = c.execute("SELECT COUNT(*) FROM downloads WHERE ok=1").fetchone()[0]
        today = c.execute("SELECT COUNT(*) FROM downloads WHERE ts>? AND ok=1", (day,)).fetchone()[0]
        users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new = c.execute("SELECT COUNT(*) FROM users WHERE joined_at>?", (day,)).fetchone()[0]
        size = c.execute("SELECT COALESCE(SUM(size),0) FROM downloads WHERE ok=1").fetchone()[0]
        adult = c.execute("SELECT COUNT(*) FROM downloads WHERE ok=1 AND kind='adult'").fetchone()[0]
    return {"total": total, "ok": ok, "today": today, "users": users, "new_users": new,
            "bytes": size, "adult": adult, "social": ok - adult}


# ------------------------------------------------------------------ settings
def setting(key, default=None):
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key, value):
    with conn() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def settings_all():
    with conn() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT * FROM settings")}


# ------------------------------------------------------------------ reports
def add_retry(token, uid, url, kind):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO retry(token,uid,url,kind,ts) VALUES(?,?,?,?,?)",
                  (token, uid, url, kind, int(time.time())))
        # keep the table tiny: entries older than two days are useless
        c.execute("DELETE FROM retry WHERE ts < ?", (int(time.time()) - 172800,))


def get_retry(token):
    with conn() as c:
        r = c.execute("SELECT * FROM retry WHERE token=?", (token,)).fetchone()
    return dict(r) if r else None


def add_report(uid, text):
    with conn() as c:
        c.execute("INSERT INTO reports(uid,ts,text) VALUES(?,?,?)",
                  (uid, int(time.time()), text))


def unseen_reports():
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM reports WHERE seen=0 ORDER BY ts").fetchall()]


def mark_reports_seen():
    with conn() as c:
        c.execute("UPDATE reports SET seen=1")
