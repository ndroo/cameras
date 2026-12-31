"""SQLite storage.  One file on the Fly volume; tiny schema, plain sqlite3."""
import os, sqlite3, time, threading

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "..", "data", "cameras.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS houses (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL, sort INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cameras (
  id INTEGER PRIMARY KEY, house_id INTEGER REFERENCES houses(id) ON DELETE SET NULL,
  device_id TEXT UNIQUE NOT NULL, name TEXT NOT NULL, model TEXT, device_type TEXT,
  rotate INTEGER DEFAULT 0, flip_h INTEGER DEFAULT 0, flip_v INTEGER DEFAULT 0,
  sort INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
  online INTEGER, online_since REAL, last_check REAL, last_error TEXT, fail_count INTEGER DEFAULT 0,
  thumb_at REAL);
CREATE TABLE IF NOT EXISTS people (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE NOT NULL, is_admin INTEGER DEFAULT 0,
  created REAL, last_seen REAL);
CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY, house_id INTEGER REFERENCES houses(id) ON DELETE CASCADE, name TEXT NOT NULL,
  all_cameras INTEGER DEFAULT 1, notify_doorbell INTEGER DEFAULT 0, notify_tamper INTEGER DEFAULT 0,
  notify_offline INTEGER DEFAULT 0, notify_motion INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS group_members (group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
  person_id INTEGER REFERENCES people(id) ON DELETE CASCADE, PRIMARY KEY (group_id, person_id));
CREATE TABLE IF NOT EXISTS group_cameras (group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
  camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE, PRIMARY KEY (group_id, camera_id));
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, person_id INTEGER REFERENCES people(id) ON DELETE CASCADE,
  created REAL, last_seen REAL, ua TEXT);
CREATE TABLE IF NOT EXISTS otps (phone TEXT, code TEXT, expires REAL, attempts INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, at REAL NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS events_cam_at ON events(camera_id, at);
CREATE TABLE IF NOT EXISTS sms_log (id INTEGER PRIMARY KEY, person_id INTEGER, phone TEXT, kind TEXT, body TEXT,
  at REAL, sid TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS privacy (id INTEGER PRIMARY KEY, camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE,
  start REAL NOT NULL, until REAL NOT NULL, by_person INTEGER, ended_at REAL, ended_by INTEGER);
CREATE INDEX IF NOT EXISTS privacy_cam ON privacy(camera_id, start);
CREATE TABLE IF NOT EXISTS login_fails (ident TEXT PRIMARY KEY, count INTEGER DEFAULT 0, until REAL);
"""

MIGRATIONS = [
    "ALTER TABLE people ADD COLUMN email TEXT",
    "ALTER TABLE people ADD COLUMN passcode_hash TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS people_email ON people(email)",
    "ALTER TABLE cameras ADD COLUMN ptz INTEGER",   # NULL until probed; 1 = can pan/tilt
    "ALTER TABLE group_members ADD COLUMN muted TEXT DEFAULT ''",   # comma list of ALERT_KINDS this member opted out of
    "ALTER TABLE cameras ADD COLUMN down_since REAL",   # first failed check of the current outage
    "ALTER TABLE cameras ADD COLUMN offline_alerted INTEGER DEFAULT 0",   # 1 once the offline text went out
    "ALTER TABLE cameras ADD COLUMN sd TEXT",       # JSON card summary {state, total, free, oldest, loop}; NULL until checked
    "ALTER TABLE cameras ADD COLUMN sd_at REAL",    # when the card was last checked
    # per-person, per-camera alert choices; a row replaces that person's group rules for that camera
    "CREATE TABLE IF NOT EXISTS camera_alerts (person_id INTEGER REFERENCES people(id) ON DELETE CASCADE, camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE, kinds TEXT DEFAULT '', PRIMARY KEY (person_id, camera_id))",
    "ALTER TABLE people ADD COLUMN alert_via TEXT DEFAULT 'text'",   # text | email | both
    # footage lists per camera per day, so past days and multi-day views don't ask the card every time
    "CREATE TABLE IF NOT EXISTS clip_cache (camera_id INTEGER, date TEXT, clips TEXT, events TEXT, at REAL, PRIMARY KEY (camera_id, date))",
    "CREATE TABLE IF NOT EXISTS garage_openers (id INTEGER PRIMARY KEY, house_id INTEGER REFERENCES houses(id) ON DELETE CASCADE, camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL, name TEXT NOT NULL, backend TEXT DEFAULT 'shelly', host TEXT, auth TEXT, relay INTEGER DEFAULT 0, pulse REAL DEFAULT 0.5, state_input INTEGER, state_invert INTEGER DEFAULT 0, created REAL)",
    # devices: a TV or other screen with no phone. It's a person row (phone 'device:<random>', which can't
    # get a code or sign in) that signs in with a device key; only the key's sha256 is kept.
    "ALTER TABLE people ADD COLUMN is_device INTEGER DEFAULT 0",
    "ALTER TABLE people ADD COLUMN view_all INTEGER DEFAULT 0",    # sees every camera, view-only (devices)
    "ALTER TABLE people ADD COLUMN key_hash TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS people_key ON people(key_hash)",
    "ALTER TABLE houses ADD COLUMN record INTEGER DEFAULT 1",      # save its cameras to the server's drive, all day
    "ALTER TABLE otps ADD COLUMN ticket TEXT",     # from the page that asked for the code; the code only works with it
]

ALERT_KINDS = ("doorbell", "tamper", "offline", "motion")


def connect():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    c = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA journal_mode=WAL")
    return c


_conn = None


def conn():
    global _conn
    if _conn is None:
        _conn = connect()
        with _conn:
            _conn.executescript(SCHEMA)
        for m in MIGRATIONS:
            try:
                with _conn:
                    _conn.execute(m)
            except sqlite3.OperationalError:
                pass  # already applied
        # One-time: early probes saved any hiccup as "no motor" (Porch, a C500, got stuck at 0).
        # Clear those so the health check asks again; fixed cameras settle back to 0 on -40101.
        with _conn:
            if not _conn.execute("SELECT 1 FROM kv WHERE k='ptz:reprobe1'").fetchone():
                _conn.execute("UPDATE cameras SET ptz=NULL WHERE ptz=0")
                _conn.execute("INSERT INTO kv(k,v) VALUES('ptz:reprobe1','1')")
            # One-time: 180 Beatrice is on slow internet, so its cameras stay on their own cards.
            if not _conn.execute("SELECT 1 FROM kv WHERE k='record:init1'").fetchone():
                _conn.execute("UPDATE houses SET record=0 WHERE name='180 Beatrice'")
                _conn.execute("INSERT INTO kv(k,v) VALUES('record:init1','1')")
    return _conn


def q(sql, *args):
    with _lock:
        return conn().execute(sql, args).fetchall()


def one(sql, *args):
    with _lock:
        return conn().execute(sql, args).fetchone()


def run(sql, *args):
    with _lock, conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def kv_get(k, default=None):
    r = one("SELECT v FROM kv WHERE k=?", k)
    return r["v"] if r else default


def kv_set(k, v):
    run("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, v)


# ------------------------------------------------------------------ sign-in limits
def count_try(key, limit, secs):
    """Count one try. False once there have been `limit` of them in the `secs` since the first."""
    now = time.time()
    with _lock, conn() as c:
        c.execute("DELETE FROM login_fails WHERE until<=?", (now,))
        r = c.execute("SELECT count FROM login_fails WHERE ident=?", (key,)).fetchone()
        if r and r["count"] >= limit:
            return False
        c.execute("INSERT INTO login_fails(ident,count,until) VALUES(?,1,?) ON CONFLICT(ident) DO UPDATE SET count=count+1", (key, now + secs))
        return True


def uncount_try(key):
    """Take back a try that turned out right."""
    run("UPDATE login_fails SET count=count-1 WHERE ident=? AND count>0", key)


# ------------------------------------------------------------------ access helpers
def person_cameras(person):
    """Cameras this person may view, grouped by house. Admins and devices (view_all) see everything."""
    if person["is_admin"] or person["view_all"]:
        cams = q("SELECT c.*, h.name AS house_name, h.slug AS house_slug FROM cameras c "
                 "LEFT JOIN houses h ON h.id=c.house_id WHERE c.enabled=1 ORDER BY h.sort, h.name, c.sort, c.name")
    else:
        cams = q("""SELECT DISTINCT c.*, h.name AS house_name, h.slug AS house_slug FROM cameras c
                    JOIN houses h ON h.id=c.house_id
                    JOIN groups g ON g.house_id=h.id
                    JOIN group_members gm ON gm.group_id=g.id AND gm.person_id=?
                    LEFT JOIN group_cameras gc ON gc.group_id=g.id AND gc.camera_id=c.id
                    WHERE c.enabled=1 AND (g.all_cameras=1 OR gc.camera_id IS NOT NULL)
                    ORDER BY h.sort, h.name, c.sort, c.name""", person["id"])
    return cams


def can_view(person, camera_id):
    return any(c["id"] == camera_id for c in person_cameras(person))


# what a person can pick per camera; "motion" means any movement at all
CAMERA_ALERT_KINDS = ("doorbell", "person", "vehicle", "motion", "tamper", "offline")


def event_tags(kind, labels=()):
    """The per-camera choices an event satisfies: a 'motion, person, vehicle' detection
    matches anyone who picked people, vehicles or any motion."""
    base = "offline" if kind == "online" else kind
    tags = {base}
    if base == "motion" or labels:
        tags.add("motion")
    for l in labels:
        if l == "person": tags.add("person")
        if l == "vehicle": tags.add("vehicle")
    if base == "doorbell":
        tags.discard("motion")
    return tags


def recipients_for(camera_id, kind, labels=()):
    """People to alert for an event on this camera. Someone who has set choices for this
    camera gets it when the event matches them (and they can still see the camera);
    everyone else falls back to their groups' rules."""
    tags = event_tags(kind, labels)
    custom = q("SELECT p.*, ca.kinds AS ca_kinds FROM camera_alerts ca JOIN people p ON p.id=ca.person_id WHERE ca.camera_id=?", camera_id)
    out = [p for p in custom if tags & set((p["ca_kinds"] or "").split(",")) and can_view(p, camera_id)]
    skip = {p["id"] for p in custom}
    return [p for p in out + [p for p in _group_recipients(camera_id, kind) if p["id"] not in skip] if not p["is_device"]]   # a TV gets no texts


def _group_recipients(camera_id, kind):
    base = "offline" if kind == "online" else kind
    if base not in ALERT_KINDS:
        return []
    return q(f"""SELECT DISTINCT p.* FROM people p
                 JOIN group_members gm ON gm.person_id=p.id
                 JOIN groups g ON g.id=gm.group_id AND g.notify_{base}=1
                 JOIN cameras c ON c.id=? AND c.house_id=g.house_id
                 LEFT JOIN group_cameras gc ON gc.group_id=g.id AND gc.camera_id=c.id
                 WHERE (g.all_cameras=1 OR gc.camera_id IS NOT NULL)
                   AND instr(',' || COALESCE(gm.muted, '') || ',', ',' || ? || ',') = 0""", camera_id, base)


def muted_set(s):
    return {k for k in (s or "").split(",") if k in ALERT_KINDS}


# ------------------------------------------------------------------ privacy mode
def privacy_active(camera_id):
    """The privacy window covering this camera right now, with who started it, or None."""
    return one("""SELECT pr.*, p.name AS by_name FROM privacy pr LEFT JOIN people p ON p.id=pr.by_person
                  WHERE pr.camera_id=? AND pr.ended_at IS NULL AND pr.start<=? AND pr.until>?""",
               camera_id, time.time(), time.time())


def privacy_windows(camera_id, a, b):
    """[(start, end)] of privacy windows overlapping a..b. A window ends when it runs out
    or when someone resumes the camera, whichever came first."""
    rows = q("SELECT start, MIN(until, COALESCE(ended_at, until)) AS e FROM privacy WHERE camera_id=? AND start<? "
             "AND MIN(until, COALESCE(ended_at, until))>? ORDER BY start", camera_id, b, a)
    return [(r["start"], r["e"]) for r in rows]


def in_privacy(windows, t):
    return any(s <= t < e for s, e in windows)
