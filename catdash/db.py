"""SQLite storage layer.

Tables:
  - pets             : pet profiles (id, name) from the Whisker account.
  - weight_readings  : curated, SmartScale-attributed per-pet weights
                       (from pet.fetch_weight_history). This is the clean,
                       multi-cat weight series that drives the weight chart.
  - litter_robots    : Litter-Robot units (id, name, serial, setup date).
  - activities       : the full robot activity/usage stream
                       (from robot.get_activity_history) — cat detections,
                       clean cycles, litter dispensed, and raw weigh-ins —
                       tagged with the Litter-Robot that logged it.
  - daily_usage      : authoritative daily clean-cycle counts (from get_insight),
                       one row per Litter-Robot per day; readers sum them.
  - feeders          : Feeder-Robot units, each optionally assigned to the pet
                       that eats from it (pet_id NULL = shared by every cat).
  - feedings         : Feeder-Robot meal/snack events (timestamp, cups, name),
                       tagged with the feeder that dispensed them.
  - food_level       : Feeder-Robot hopper level snapshots over time, per feeder.
  - wait_time        : each Litter-Robot's clean-cycle wait-time (delay) over
                       time — known history seeded at init (see _wait_time_history)
                       plus live snapshots on change (record_wait_time), so each
                       visit's duration is scored against the delay then in effect.

robot_id NULL marks a legacy row stored before Litter-Robots were told apart
(see _migrate_litter_robot_tables); each robot claims its own as it re-fetches.
  - push_subscriptions : browsers subscribed to Web Push (push.py) — what
                       pushManager.subscribe() returned, keyed by endpoint.
  - watchdog_events  : what the stuck-robot watchdog did and when (watchdog.py):
                       resets it sent, notifications it pushed, episodes cleared.

Timestamps are stored as ISO-8601 UTC strings, which sort and range-compare
lexicographically. All writes are idempotent (INSERT OR IGNORE / upsert) so
overlapping collection runs never create duplicates.

Bad weigh-ins (partial step-ons, two cats, a hand on the scale) are never
deleted — the next collection would just re-insert them. Instead both weight
tables carry a nullable `invalid_at`: NULL means the reading counts, a timestamp
means someone marked it invalid then (set_weigh_in_invalid). Invalid rows are
still returned by the read queries, flagged `invalid`, so the UI can show and
restore them, but the weight stats skip them. The visit itself still counts —
only the measured weight is wrong.
"""

from __future__ import annotations

import os
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS pets (
    id          TEXT PRIMARY KEY,
    name        TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weight_readings (
    pet_id      TEXT NOT NULL,
    timestamp   TEXT NOT NULL,           -- ISO-8601 UTC of the weigh-in
    weight_lbs  REAL NOT NULL,
    inserted_at TEXT NOT NULL,
    invalid_at  TEXT,                    -- set when marked invalid (see module doc)
    PRIMARY KEY (pet_id, timestamp)
);
CREATE INDEX IF NOT EXISTS idx_weight_pet_ts ON weight_readings(pet_id, timestamp);

CREATE TABLE IF NOT EXISTS litter_robots (
    id          TEXT PRIMARY KEY,        -- Whisker Litter-Robot id
    name        TEXT,
    serial      TEXT,
    setup_at    TEXT,                    -- setupDateTime, ISO-8601
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    robot_id    TEXT,                    -- NULL only for unclaimed legacy rows
    timestamp   TEXT NOT NULL,           -- ISO-8601 UTC of the event
    action      TEXT NOT NULL,           -- human label, e.g. "Cat Detected"
    weight_lbs  REAL,                    -- parsed when action is a weigh-in
    inserted_at TEXT NOT NULL,
    invalid_at  TEXT,                    -- weigh-ins only: set when marked invalid
    UNIQUE (robot_id, timestamp, action)
);
CREATE INDEX IF NOT EXISTS idx_activities_ts ON activities(timestamp);
CREATE INDEX IF NOT EXISTS idx_activities_robot_ts ON activities(robot_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_activities_weight ON activities(weight_lbs)
    WHERE weight_lbs IS NOT NULL;

CREATE TABLE IF NOT EXISTS daily_usage (
    robot_id    TEXT,                    -- NULL only for legacy rows (see upsert_daily_usage)
    date        TEXT NOT NULL,           -- YYYY-MM-DD (robot local day)
    cycles      INTEGER,
    updated_at  TEXT NOT NULL,
    UNIQUE (robot_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_usage_date ON daily_usage(date);

CREATE TABLE IF NOT EXISTS feeders (
    id          TEXT PRIMARY KEY,        -- Whisker feeder unit id
    name        TEXT,
    serial      TEXT,
    pet_id      TEXT,                    -- the cat it feeds; NULL = shared
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    feeder_id   TEXT,                    -- NULL only for unclaimed legacy rows
    timestamp   TEXT NOT NULL,           -- ISO-8601 UTC of the feeding
    type        TEXT NOT NULL,           -- 'meal' | 'snack'
    amount_cups REAL,
    name        TEXT,                    -- e.g. "Breakfast", "snack"
    inserted_at TEXT NOT NULL,
    UNIQUE (feeder_id, timestamp, type)
);
CREATE INDEX IF NOT EXISTS idx_feedings_ts ON feedings(timestamp);

CREATE TABLE IF NOT EXISTS food_level (
    feeder_id   TEXT,                    -- NULL only for unclaimed legacy rows
    timestamp   TEXT NOT NULL,           -- collection time of the reading
    level       INTEGER,                 -- 0-100 percent (hopper fullness)
    inserted_at TEXT NOT NULL,
    UNIQUE (feeder_id, timestamp)
);
CREATE INDEX IF NOT EXISTS idx_food_level_ts ON food_level(timestamp);

CREATE TABLE IF NOT EXISTS wait_time (
    robot_id    TEXT,                    -- NULL only for unclaimed legacy rows
    timestamp   TEXT NOT NULL,           -- collection time of the reading
    minutes     INTEGER,                 -- clean-cycle wait time setting
    inserted_at TEXT NOT NULL,
    UNIQUE (robot_id, timestamp)
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint    TEXT PRIMARY KEY,        -- the push service URL; a browser's identity
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    user_agent  TEXT,
    created_at  TEXT NOT NULL,
    last_error  TEXT,                    -- why the last send failed; NULL when it worked
    last_sent_at TEXT
);

CREATE TABLE IF NOT EXISTS watchdog_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,           -- ISO-8601 UTC
    robot_id    TEXT NOT NULL,
    robot_name  TEXT,
    event       TEXT NOT NULL,           -- 'reset' | 'notified' | 'cleared'
    detail      TEXT,
    inserted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watchdog_ts ON watchdog_events(timestamp);
"""


# Columns added after the first release. CREATE TABLE IF NOT EXISTS does nothing
# for an existing table, so each (table, column, type) here is ALTERed in if the
# live schema lacks it. Append-only: never remove or rename an entry.
_ADDED_COLUMNS = [
    ("weight_readings", "invalid_at", "TEXT"),
    ("activities", "invalid_at", "TEXT"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = Path(get_settings().db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Wait (rather than immediately erroring) if another writer holds the lock —
    # a manual collect can overlap the scheduled one. WAL keeps reads concurrent.
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class DatabaseNotWritable(RuntimeError):
    """The DB path can't be opened read-write; str(exc) is an actionable message.

    Raised instead of letting sqlite3.OperationalError escape, because the
    sqlite message ("unable to open database file") names neither the path nor
    the fix — and the classic cause (a DB created by the old root-running image,
    now unwritable by uid 1000) has a documented one-line remedy."""


# sqlite3.OperationalError fragments that mean "filesystem permissions", not
# "bad SQL": seen as "unable to open database file" when the directory blocks
# the WAL sidecars, and "attempt to write a readonly database" when the file
# itself is read-only.
_READONLY_MARKERS = ("unable to open database file", "readonly database")


def _unwritable_message(path: Path) -> str:
    # Mirrors the README's "Updating" note: a DB created by the old root-running
    # image is root-owned, and the container now runs as non-root (the image's
    # uid 1000, or the compose PUID/PGID override) — so suggest chowning to the
    # uid/gid this process actually runs as.
    uid, gid = os.getuid(), os.getgid()
    return (
        f"DB at {path} is not writable by uid {uid} — run: "
        f"docker compose run --rm --user root dashboard chown -R {uid}:{gid} /data "
        "(see README 'Updating')"
    )


def _check_writable(path: Path) -> None:
    # Find the deepest existing ancestor: /data exists in the image, but a
    # local run may need connect() to mkdir data/ first, so check the
    # directory we'd actually be creating into.
    directory = path.parent
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent
    # The directory must be writable even when the DB file is: WAL mode
    # creates -wal/-shm sidecars next to the DB on every connect.
    dir_ok = os.access(directory, os.W_OK | os.X_OK)
    file_ok = (not path.exists()) or os.access(path, os.W_OK)
    if not (dir_ok and file_ok):
        raise DatabaseNotWritable(_unwritable_message(path))


def init_db() -> None:
    path = Path(get_settings().db_path)
    _check_writable(path)
    try:
        with connect() as conn:
            _migrate_feeder_tables(conn)
            _add_missing_columns(conn)
            _migrate_litter_robot_tables(conn)
            conn.executescript(SCHEMA)
            _add_missing_columns(conn)
            _seed_wait_time_history(conn)
    except sqlite3.OperationalError as exc:
        # Fallback for unwritability the os.access() precheck can't see —
        # e.g. Synology ACLs that deny writes despite permissive mode bits.
        if any(marker in str(exc) for marker in _READONLY_MARKERS):
            raise DatabaseNotWritable(_unwritable_message(path)) from exc
        raise


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_feeder_tables(conn: sqlite3.Connection) -> None:
    """Rebuild pre-multi-feeder `feedings` / `food_level` tables with a
    feeder_id column. A plain ADD COLUMN isn't enough: the old uniqueness keys
    (timestamp, type) and (timestamp) would make two feeders on the same meal
    schedule collide, and SQLite can't alter a constraint in place. Each rebuild
    is one transaction, so a crash can't strand history in a *_old table. Existing
    rows keep feeder_id NULL until claimed (see upsert_feedings).
    No-op on a fresh DB (tables absent) or an already-migrated one."""
    if "timestamp" in _columns(conn, "feedings") and "feeder_id" not in _columns(conn, "feedings"):
        conn.executescript(
            """
            BEGIN;
            ALTER TABLE feedings RENAME TO feedings_old;
            CREATE TABLE feedings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                feeder_id   TEXT,
                timestamp   TEXT NOT NULL,
                type        TEXT NOT NULL,
                amount_cups REAL,
                name        TEXT,
                inserted_at TEXT NOT NULL,
                UNIQUE (feeder_id, timestamp, type)
            );
            INSERT INTO feedings (id, timestamp, type, amount_cups, name, inserted_at)
                SELECT id, timestamp, type, amount_cups, name, inserted_at FROM feedings_old;
            DROP TABLE feedings_old;
            COMMIT;
            """
        )
    if "timestamp" in _columns(conn, "food_level") and "feeder_id" not in _columns(conn, "food_level"):
        conn.executescript(
            """
            BEGIN;
            ALTER TABLE food_level RENAME TO food_level_old;
            CREATE TABLE food_level (
                feeder_id   TEXT,
                timestamp   TEXT NOT NULL,
                level       INTEGER,
                inserted_at TEXT NOT NULL,
                UNIQUE (feeder_id, timestamp)
            );
            INSERT INTO food_level (timestamp, level, inserted_at)
                SELECT timestamp, level, inserted_at FROM food_level_old;
            DROP TABLE food_level_old;
            COMMIT;
            """
        )


def _migrate_litter_robot_tables(conn: sqlite3.Connection) -> None:
    """Rebuild the pre-multi-Litter-Robot `activities`, `daily_usage` and
    `wait_time` tables with a robot_id column. As with the feeder tables, the old
    uniqueness keys — (timestamp, action), date, timestamp — have no robot in
    them, so two boxes would collide (daily_usage: the last robot collected
    overwrote the other's count), and SQLite can't alter a constraint in place.
    Activity ids are kept (invalid-weigh-in flags and links refer to them).
    Existing rows keep robot_id NULL until claimed (see upsert_activities,
    upsert_daily_usage, claim_legacy_wait_times). No-op on a fresh or
    already-migrated DB."""
    if "timestamp" in _columns(conn, "activities") and "robot_id" not in _columns(conn, "activities"):
        conn.executescript(
            """
            BEGIN;
            DROP INDEX IF EXISTS idx_activities_ts;
            DROP INDEX IF EXISTS idx_activities_weight;
            ALTER TABLE activities RENAME TO activities_old;
            CREATE TABLE activities (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                robot_id    TEXT,
                timestamp   TEXT NOT NULL,
                action      TEXT NOT NULL,
                weight_lbs  REAL,
                inserted_at TEXT NOT NULL,
                invalid_at  TEXT,
                UNIQUE (robot_id, timestamp, action)
            );
            INSERT INTO activities (id, timestamp, action, weight_lbs, inserted_at, invalid_at)
                SELECT id, timestamp, action, weight_lbs, inserted_at, invalid_at
                FROM activities_old;
            DROP TABLE activities_old;
            COMMIT;
            """
        )
    if "date" in _columns(conn, "daily_usage") and "robot_id" not in _columns(conn, "daily_usage"):
        conn.executescript(
            """
            BEGIN;
            ALTER TABLE daily_usage RENAME TO daily_usage_old;
            CREATE TABLE daily_usage (
                robot_id    TEXT,
                date        TEXT NOT NULL,
                cycles      INTEGER,
                updated_at  TEXT NOT NULL,
                UNIQUE (robot_id, date)
            );
            INSERT INTO daily_usage (date, cycles, updated_at)
                SELECT date, cycles, updated_at FROM daily_usage_old;
            DROP TABLE daily_usage_old;
            COMMIT;
            """
        )
    if "timestamp" in _columns(conn, "wait_time") and "robot_id" not in _columns(conn, "wait_time"):
        conn.executescript(
            """
            BEGIN;
            ALTER TABLE wait_time RENAME TO wait_time_old;
            CREATE TABLE wait_time (
                robot_id    TEXT,
                timestamp   TEXT NOT NULL,
                minutes     INTEGER,
                inserted_at TEXT NOT NULL,
                UNIQUE (robot_id, timestamp)
            );
            INSERT INTO wait_time (timestamp, minutes, inserted_at)
                SELECT timestamp, minutes, inserted_at FROM wait_time_old;
            DROP TABLE wait_time_old;
            COMMIT;
            """
        )


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    for table, column, col_type in _ADDED_COLUMNS:
        if table in _tables(conn) and column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _count_new(conn: sqlite3.Connection, fn) -> int:
    before = conn.total_changes
    fn()
    return conn.total_changes - before


# Known clean-cycle wait-time (delay) history, seeded so each visit's time-in-box
# is scored against the delay that was actually in effect. The robot API only
# reports the *current* wait time, and we didn't start snapshotting it (see
# record_wait_time) until after the 2026-06-14 change from 7 -> 15 min — so
# neither the long 7-min era nor the change itself was ever recorded, and every
# post-6/14 visit came out 8 min too long (scored against the inferred 7). These
# two rows fill the gap: 7 min "since the beginning" (epoch) and 15 min from the
# day it changed (local midnight of 2026-06-14). Add a row here whenever the delay
# changes again — though going forward record_wait_time captures changes live.
# This is the history of the original box (Poodini): it's seeded with robot_id
# NULL and claimed by the account's oldest Litter-Robot (claim_legacy_wait_times).
def _wait_time_history() -> list[tuple[str, int]]:
    changed = datetime(2026, 6, 14).astimezone(timezone.utc).isoformat()
    return [("1970-01-01T00:00:00+00:00", 7), (changed, 15)]


def _seed_wait_time_history(conn: sqlite3.Connection) -> None:
    """Idempotently seed the known wait-time history (see _wait_time_history()).
    A seed row is skipped when any row (claimed by a robot or not) already has
    its timestamp — NULL robot_ids never collide in the UNIQUE key, so INSERT OR
    IGNORE alone would re-add each seed on every startup once it was claimed."""
    now = _now()
    conn.executemany(
        """INSERT INTO wait_time (timestamp, minutes, inserted_at)
           SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM wait_time WHERE timestamp = ?)""",
        [(ts, minutes, now, ts) for ts, minutes in _wait_time_history()],
    )


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #
def upsert_pets(pets: Iterable[dict[str, Any]]) -> int:
    rows = [(p["id"], p.get("name"), _now()) for p in pets]
    if not rows:
        return 0
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT INTO pets (id, name, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                                                 updated_at=excluded.updated_at""",
                rows,
            ),
        )


def upsert_weight_readings(readings: Iterable[dict[str, Any]]) -> int:
    now = _now()
    rows = [(r["pet_id"], r["timestamp"], float(r["weight_lbs"]), now) for r in readings]
    if not rows:
        return 0
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT OR IGNORE INTO weight_readings
                   (pet_id, timestamp, weight_lbs, inserted_at) VALUES (?, ?, ?, ?)""",
                rows,
            ),
        )


def upsert_litter_robots(robots: Iterable[dict[str, Any]]) -> int:
    rows = [
        (str(r["id"]), r.get("name"), r.get("serial"), r.get("setup_at"), _now())
        for r in robots
    ]
    if not rows:
        return 0
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT INTO litter_robots (id, name, serial, setup_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                                                 serial=excluded.serial,
                                                 setup_at=excluded.setup_at,
                                                 updated_at=excluded.updated_at""",
                rows,
            ),
        )


def upsert_activities(activities: Iterable[dict[str, Any]]) -> int:
    """Insert activity rows, deduped per Litter-Robot. A row stored before robots
    were told apart (robot_id NULL) is claimed by the robot that re-fetches it
    rather than duplicated — NULL never collides in the UNIQUE key, and each
    robot's first run re-fetches its whole history (its cursor starts empty).
    Claiming keeps the row's id and invalid flag. Rows no robot re-fetches stay
    NULL (unknown robot) but still count everywhere. Every row must name its
    robot_id: an untagged one would never dedup."""
    now = _now()
    rows = [
        (str(a["robot_id"]), a["timestamp"], a["action"], a.get("weight_lbs"), now)
        for a in activities
    ]
    if not rows:
        return 0
    with connect() as conn:
        if conn.execute("SELECT 1 FROM activities WHERE robot_id IS NULL LIMIT 1").fetchone():
            conn.executemany(
                """UPDATE OR IGNORE activities SET robot_id = ?
                   WHERE id = (SELECT id FROM activities
                               WHERE robot_id IS NULL AND timestamp = ? AND action = ?
                               LIMIT 1)""",
                [(r[0], r[1], r[2]) for r in rows],
            )
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT OR IGNORE INTO activities
                   (robot_id, timestamp, action, weight_lbs, inserted_at)
                   VALUES (?, ?, ?, ?, ?)""",
                rows,
            ),
        )


def upsert_daily_usage(robot_id: str, days: Iterable[dict[str, Any]]) -> int:
    """Store one Litter-Robot's daily cycle counts. A legacy row (robot_id NULL,
    from before robots were told apart) for a day this robot now reports is
    dropped: it held a single robot's count, possibly the wrong robot's (the
    last one collected overwrote the other), and the per-robot rows supersede
    it. Legacy days no robot re-reports (older than the insight window) stay."""
    now = _now()
    rows = [(robot_id, d["date"], d["cycles"], now) for d in days]
    if not rows:
        return 0
    with connect() as conn:
        conn.executemany(
            "DELETE FROM daily_usage WHERE robot_id IS NULL AND date = ?",
            [(r[1],) for r in rows],
        )
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT INTO daily_usage (robot_id, date, cycles, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(robot_id, date) DO UPDATE SET cycles=excluded.cycles,
                                                             updated_at=excluded.updated_at""",
                rows,
            ),
        )


def claim_legacy_activities(robot_id: str, before: str | None) -> int:
    """Attribute unclaimed legacy activity rows (robot_id NULL) older than
    `before` — the second robot's setup time; None when there's only one robot —
    to `robot_id`, the oldest robot, which is the only one that existed then.
    Runs after the re-fetch claim (upsert_activities), for rows Whisker no
    longer returns. Rows after `before` that no robot re-fetched stay NULL:
    they could be either robot's."""
    clause, params = "robot_id IS NULL", [robot_id]
    if before:
        clause += " AND timestamp < ?"
        params.append(_parse_ts(before).astimezone(timezone.utc).isoformat())
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.execute(f"UPDATE OR IGNORE activities SET robot_id = ? WHERE {clause}", params),
        )


def claim_legacy_usage(robot_id: str, before: str | None) -> int:
    """Like claim_legacy_activities, for daily cycle counts: legacy days before
    the second robot's setup date (None: one robot, every day) are the oldest
    robot's. Later legacy days are dropped as each robot re-reports them (see
    upsert_daily_usage), so whatever is left after that stays NULL."""
    clause, params = "robot_id IS NULL", [robot_id]
    if before:
        clause += " AND date < ?"
        params.append(_parse_ts(before).date().isoformat())
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.execute(f"UPDATE OR IGNORE daily_usage SET robot_id = ? WHERE {clause}", params),
        )


def claim_legacy_wait_times(robot_id: str) -> int:
    """Attribute wait-time rows stored before robots were told apart (the seeded
    history plus snapshots, all of the original box) to `robot_id`. The
    collector passes the account's oldest Litter-Robot (earliest setup)."""
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.execute(
                "UPDATE wait_time SET robot_id = ? WHERE robot_id IS NULL", [robot_id]
            ),
        )


def upsert_feeders(feeders: Iterable[dict[str, Any]]) -> int:
    """Upsert feeder units' name/serial. Never touches pet_id — that's the
    user's assignment (set_feeder_pet), which must survive every collection."""
    rows = [(str(f["id"]), f.get("name"), f.get("serial"), _now()) for f in feeders]
    if not rows:
        return 0
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT INTO feeders (id, name, serial, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                                                 serial=excluded.serial,
                                                 updated_at=excluded.updated_at""",
                rows,
            ),
        )


def claim_legacy_food_levels(feeder_id: str) -> int:
    """Attribute hopper snapshots stored before feeders were tracked (feeder_id
    NULL) to `feeder_id`. The collector calls this only while the account has
    exactly one feeder. Unlike feedings, snapshots can't be re-fetched and matched
    (see upsert_feedings), so this is the only way they get an owner."""
    with connect() as conn:
        return _count_new(
            conn,
            lambda: conn.execute(
                "UPDATE food_level SET feeder_id = ? WHERE feeder_id IS NULL",
                [feeder_id],
            ),
        )


def set_feeder_pet(feeder_id: str, pet_id: str | None) -> bool:
    """Assign a feeder to a pet (None = shared). False if the feeder is unknown."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE feeders SET pet_id = ? WHERE id = ?", [pet_id, feeder_id]
        )
    return cur.rowcount > 0


def upsert_feedings(feedings: Iterable[dict[str, Any]]) -> int:
    """Insert feedings, deduped per feeder. A feeding stored before feeders were
    tracked (feeder_id NULL) is claimed by the feeder that re-fetches it rather
    than duplicated — NULL never collides in the UNIQUE key, and each feeder's
    first run re-fetches its whole history (its cursor starts empty). Rows no
    feeder re-fetches (e.g. a retired unit's) stay NULL and count as shared."""
    now = _now()
    rows = [
        (
            f.get("feeder_id"),
            f["timestamp"],
            f["type"],
            f.get("amount_cups"),
            f.get("name"),
            now,
        )
        for f in feedings
    ]
    if not rows:
        return 0
    with connect() as conn:
        if conn.execute("SELECT 1 FROM feedings WHERE feeder_id IS NULL LIMIT 1").fetchone():
            conn.executemany(
                """UPDATE feedings SET feeder_id = ?
                   WHERE feeder_id IS NULL AND timestamp = ? AND type = ?""",
                [(r[0], r[1], r[2]) for r in rows if r[0] is not None],
            )
        return _count_new(
            conn,
            lambda: conn.executemany(
                """INSERT OR IGNORE INTO feedings
                   (feeder_id, timestamp, type, amount_cups, name, inserted_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                rows,
            ),
        )


def latest_activity_timestamp(robot_id: str) -> str | None:
    """Newest stored activity timestamp (ISO-8601 UTC) for one Litter-Robot, or
    None if it has none yet — so a newly added robot gets its own full backfill.
    Drives incremental collection: later runs only fetch events after this."""
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(timestamp) AS ts FROM activities WHERE robot_id = ?", [robot_id]
        ).fetchone()
    return row["ts"] if row and row["ts"] else None


def latest_feeding_timestamp(feeder_id: str) -> str | None:
    """Newest stored feeding timestamp (ISO-8601 UTC) for one feeder, or None if
    it has none yet — so a newly added feeder gets its own full backfill."""
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(timestamp) AS ts FROM feedings WHERE feeder_id = ?", [feeder_id]
        ).fetchone()
    return row["ts"] if row and row["ts"] else None


def latest_usage_date(robot_id: str) -> str | None:
    """Newest stored daily-usage date (YYYY-MM-DD) for one Litter-Robot, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(date) AS d FROM daily_usage WHERE robot_id = ?", [robot_id]
        ).fetchone()
    return row["d"] if row and row["d"] else None


def record_food_level(feeder_id: str, level: int | None) -> bool:
    """Snapshot a feeder's hopper level, but only when it changed (clean step
    series per feeder)."""
    if level is None:
        return False
    now = _now()
    with connect() as conn:
        last = conn.execute(
            "SELECT level FROM food_level WHERE feeder_id = ? ORDER BY timestamp DESC LIMIT 1",
            [feeder_id],
        ).fetchone()
        if last is not None and last["level"] == level:
            return False
        conn.execute(
            """INSERT OR IGNORE INTO food_level (feeder_id, timestamp, level, inserted_at)
               VALUES (?, ?, ?, ?)""",
            (feeder_id, now, level, now),
        )
    return True


def record_wait_time(robot_id: str, minutes: int | None) -> bool:
    """Snapshot a Litter-Robot's clean-cycle wait time, only when it changes. We can't know
    what it was historically (the API only reports the current value), so this
    captures changes going forward — letting us turn each cat detection + clean
    cycle into an approximate time-in-box (the cycle fires this many minutes
    after the cat leaves)."""
    if minutes is None:
        return False
    now = _now()
    with connect() as conn:
        last = conn.execute(
            "SELECT minutes FROM wait_time WHERE robot_id = ? ORDER BY timestamp DESC LIMIT 1",
            [robot_id],
        ).fetchone()
        if last is not None and last["minutes"] == minutes:
            return False
        conn.execute(
            """INSERT OR IGNORE INTO wait_time (robot_id, timestamp, minutes, inserted_at)
               VALUES (?, ?, ?, ?)""",
            (robot_id, now, int(minutes), now),
        )
    return True


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def _range(column: str, start: str | None, end: str | None) -> tuple[str, list[Any]]:
    clauses, params = [], []
    if start:
        clauses.append(f"{column} >= ?")
        params.append(start)
    if end:
        clauses.append(f"{column} <= ?")
        params.append(end + "T23:59:59+00:00" if len(end) == 10 else end)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def _and(where: str, clause: str) -> str:
    """Append `clause` to a WHERE string from _range() (which may be empty)."""
    return f"{where} AND {clause}" if where else f" WHERE {clause}"


# A pet's food = feedings from its own feeders plus shared ones (unassigned, or
# legacy rows never tied to a feeder). Phrased as "not another cat's feeder" so a
# feeder the collector hasn't recorded yet also counts as shared.
_PET_FEEDER_CLAUSE = (
    "(feeder_id IS NULL OR feeder_id NOT IN "
    "(SELECT id FROM feeders WHERE pet_id IS NOT NULL AND pet_id != ?))"
)


def _feeder_filter(
    where: str, params: list[Any], pet_id: str | None
) -> tuple[str, list[Any]]:
    if not pet_id:
        return where, params
    return _and(where, _PET_FEEDER_CLAUSE), [*params, pet_id]


def get_pets() -> list[dict[str, Any]]:
    """Cats in the order they joined (first weight reading; never-weighed last),
    then by name. The dashboard colours each cat by this position, so it must
    not shift when a new cat arrives — alphabetical order would repaint them.
    `first_seen` (that first reading) lets per-day rates for a cat who joined
    part-way through a range average over the days it was actually here."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, name, first_seen FROM (
                 SELECT id, name, (SELECT MIN(timestamp) FROM weight_readings w
                                   WHERE w.pet_id = pets.id) AS first_seen
                 FROM pets)
               ORDER BY first_seen IS NULL, first_seen, name"""
        ).fetchall()
    return [dict(r) for r in rows]


def pet_exists(pet_id: str) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM pets WHERE id = ?", [pet_id]).fetchone() is not None


def get_litter_robots() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, serial, setup_at FROM litter_robots ORDER BY setup_at, id"
        ).fetchall()
    return [dict(r) for r in rows]


def get_feeders() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, serial, pet_id FROM feeders ORDER BY name, id"
        ).fetchall()
    return [dict(r) for r in rows]


def get_weights(
    pet_id: str | None = None, start: str | None = None, end: str | None = None
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if pet_id:
        clauses.append("pet_id = ?")
        params.append(pet_id)
    if start:
        clauses.append("timestamp >= ?")
        params.append(start)
    if end:
        clauses.append("timestamp <= ?")
        params.append(end + "T23:59:59+00:00" if len(end) == 10 else end)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT pet_id, timestamp, weight_lbs, invalid_at FROM weight_readings
                {where} ORDER BY timestamp""",
            params,
        ).fetchall()
    return [_with_invalid(r) for r in rows]


# Weigh-in attribution. The litter box is shared and its activity stream says
# only "Pet Weight Recorded: N lbs" — no pet. Whisker's curated per-pet history
# (weight_readings) is the same weigh-in, stamped a few seconds later with the
# same weight, so an exact match names the cat. Weigh-ins with no curated twin
# (from before we stored curated history, which Whisker only keeps for days) fall
# back to the pet whose weight around that time is closest, if it's close enough
# — among pets already tracked by then (a cat added later can't have made an
# older weigh-in; before any pet was tracked, only the earliest-tracked one).
_MATCH_SECONDS = 120
_MATCH_LBS = 0.1
_FALLBACK_LBS = 1.5
_FALLBACK_MARGIN_LBS = 0.5  # runner-up must be this much further off, or no call


def _attribute_weighins(
    raw: list[dict[str, Any]], curated: list[dict[str, Any]], pet_ids: list[str]
) -> list[str | None]:
    """The pet_id (or None if unattributable) for each raw weigh-in, in order."""
    if len(pet_ids) == 1:
        return [pet_ids[0]] * len(raw)  # one cat: every visit is theirs
    cur = sorted(
        (_parse_ts(c["timestamp"]).timestamp(), c["pet_id"], c["weight_lbs"])
        for c in curated
    )
    cur_times = [t for t, _, _ in cur]
    per_pet: dict[str, tuple[list[float], list[float]]] = {}
    for t, pid, w in cur:
        times, weights = per_pet.setdefault(pid, ([], []))
        times.append(t)
        weights.append(w)

    first_seen = cur[0][0] if cur else None

    def nearest(times: list[float], t: float) -> int:
        i = bisect_left(times, t)
        if i == len(times) or (i > 0 and t - times[i - 1] <= times[i] - t):
            return i - 1
        return i

    out: list[str | None] = []
    for r in raw:
        t, w = _parse_ts(r["timestamp"]).timestamp(), r["weight_lbs"]
        # 1) Exact twin in the curated history.
        lo = bisect_left(cur_times, t - _MATCH_SECONDS)
        twins = [
            (abs(ct - t), pid)
            for ct, pid, cw in cur[lo:]
            if ct <= t + _MATCH_SECONDS and abs(cw - w) <= _MATCH_LBS
        ] if cur else []
        if twins:
            out.append(min(twins)[1])
            continue
        # 2) Closest weight among each candidate pet's reading nearest in time;
        #    ambiguous (cats too alike) or too far from every pet stays unattributed.
        candidates = [pid for pid in per_pet if per_pet[pid][0][0] <= t] or [
            pid for pid in per_pet if per_pet[pid][0][0] == first_seen
        ]
        diffs = sorted(
            (abs(per_pet[pid][1][nearest(per_pet[pid][0], t)] - w), pid)
            for pid in candidates
        )
        if diffs and diffs[0][0] <= _FALLBACK_LBS and (
            len(diffs) == 1 or diffs[1][0] - diffs[0][0] >= _FALLBACK_MARGIN_LBS
        ):
            out.append(diffs[0][1])
        else:
            out.append(None)
    return out


def _attribution_refs(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], list[str]]:
    """What _attribute_weighins matches against: curated readings + every pet.

    Readings flagged invalid are bad measurements: they'd drag the
    closest-weight fallback toward the wrong cat, so they don't serve as a
    reference (their raw twins still get attributed, and still listed)."""
    curated = conn.execute(
        "SELECT pet_id, timestamp, weight_lbs FROM weight_readings WHERE invalid_at IS NULL"
    ).fetchall()
    pet_ids = [r["id"] for r in conn.execute("SELECT id FROM pets")]
    return curated, pet_ids


def _attributed_weighins(
    where: str = "", params: list[Any] | None = None
) -> list[tuple[dict[str, Any], str | None]]:
    """Raw weigh-ins (optionally range-filtered), oldest first, each paired with
    the pet it's attributed to (or None)."""
    with connect() as conn:
        raw = conn.execute(
            f"""SELECT id, robot_id, timestamp, weight_lbs, invalid_at FROM activities
                {_and(where, "weight_lbs IS NOT NULL")} ORDER BY timestamp""",
            params or [],
        ).fetchall()
        curated, pet_ids = _attribution_refs(conn)
    attributed = _attribute_weighins(raw, curated, pet_ids)
    return list(zip((_with_invalid(r) for r in raw), attributed))


def get_raw_weights(
    start: str | None = None, end: str | None = None, pet_id: str | None = None
) -> list[dict[str, Any]]:
    """Raw weigh-ins parsed from the activity stream, each tagged with the
    `pet_id` it's attributed to (None if no cat fits; see _attribute_weighins) —
    every one, or only `pet_id`'s.

    Includes weigh-ins marked invalid (flagged `invalid: true`) so the dashboard
    can still list and restore them; callers charting weight must skip those."""
    return [
        {**r, "pet_id": owner}
        for r, owner in _attributed_weighins(*_range("timestamp", start, end))
        if not pet_id or owner == pet_id
    ]


def _with_invalid(row: sqlite3.Row) -> dict[str, Any]:
    """Row -> dict with `invalid_at` folded into a boolean `invalid`."""
    d = dict(row)
    d["invalid"] = d.pop("invalid_at") is not None
    return d


# How far apart a raw weigh-in (activity stream) and its curated twin
# (pet.fetch_weight_history) can be. Whisker stamps the curated reading a few
# seconds after the raw one — same weight — so invalidating one must cover both,
# else the "Latest weight" stat keeps quoting the bad value.
_CURATED_MATCH_WINDOW = timedelta(minutes=2)


def set_weigh_in_invalid(activity_id: int, invalid: bool) -> dict[str, Any] | None:
    """Mark a raw weigh-in (an `activities` row with a weight) invalid, or
    restore it. The curated reading with the same weight within
    _CURATED_MATCH_WINDOW is flagged the same way. Returns the updated weigh-in
    as get_raw_weights() shapes it, or None if the id isn't a weigh-in."""
    stamp = _now() if invalid else None
    with connect() as conn:
        row = conn.execute(
            "SELECT id, robot_id, timestamp, weight_lbs FROM activities "
            "WHERE id = ? AND weight_lbs IS NOT NULL",
            [activity_id],
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE activities SET invalid_at = ? WHERE id = ?", [stamp, activity_id]
        )
        ts = _parse_ts(row["timestamp"])
        conn.execute(
            """UPDATE weight_readings SET invalid_at = ?
               WHERE weight_lbs = ? AND timestamp BETWEEN ? AND ?""",
            [
                stamp,
                row["weight_lbs"],
                (ts - _CURATED_MATCH_WINDOW).isoformat(),
                (ts + _CURATED_MATCH_WINDOW).isoformat(),
            ],
        )
        [owner] = _attribute_weighins([row], *_attribution_refs(conn))
    return {
        "id": row["id"],
        "robot_id": row["robot_id"],
        "timestamp": row["timestamp"],
        "weight_lbs": row["weight_lbs"],
        "invalid": invalid,
        "pet_id": owner,
    }


def get_usage(
    start: str | None = None, end: str | None = None
) -> list[dict[str, Any]]:
    """Per-day usage, all Litter-Robots together: clean cycles (from insights) +
    weigh-ins (from activities)."""
    cyc_where, cyc_params = _range("date", start, end)
    with connect() as conn:
        cycles = {
            r["date"]: r["cycles"]
            for r in conn.execute(
                f"""SELECT date, SUM(cycles) AS cycles FROM daily_usage{cyc_where}
                    GROUP BY date ORDER BY date""",
                cyc_params,
            ).fetchall()
        }
        w_where, w_params = _range("timestamp", start, end)
        w_clause = (
            " AND weight_lbs IS NOT NULL"
            if w_where
            else " WHERE weight_lbs IS NOT NULL"
        )
        weighins = {
            r["day"]: r["n"]
            for r in conn.execute(
                f"""SELECT substr(timestamp, 1, 10) AS day, COUNT(*) AS n
                    FROM activities{w_where}{w_clause} GROUP BY day""",
                w_params,
            ).fetchall()
        }
    days = sorted(set(cycles) | set(weighins))
    return [
        {"date": d, "cycles": cycles.get(d, 0), "weighins": weighins.get(d, 0)}
        for d in days
    ]


# Faults are LitterBoxStatus error events that arrive in the activity stream
# (Drawer Full, *Fault, Pinch Detect, ...). They are a view over `activities`,
# not a separate table — so the activity backfill captures them retroactively.
_FAULT_WHERE = (
    "(action LIKE '%Fault%' OR action LIKE 'Drawer %Full%' OR action LIKE 'Pinch Detect%')"
)

# Activity categories for the dashboard's multiselect filter: key -> SQL predicate.
# "other" (handled below) matches anything none of these do.
ACTIVITY_CATEGORIES = {
    "weigh_in": "action LIKE 'Pet Weight Recorded%'",
    "clean_cycle": "action LIKE 'Clean Cycle %'",
    "cat_detected": "action = 'Cat Detected'",
    "litter_dispensed": "action LIKE 'Litter Dispensed%'",
    "fault": _FAULT_WHERE,
}


def _category_clause(categories: list[str]) -> str:
    """Build an OR'd SQL predicate for the selected activity categories."""
    known = [ACTIVITY_CATEGORIES[c] for c in categories if c in ACTIVITY_CATEGORIES]
    conds = list(known)
    if "other" in categories:
        conds.append("NOT (" + " OR ".join(ACTIVITY_CATEGORIES.values()) + ")")
    return "(" + " OR ".join(conds) + ")" if conds else ""


def get_activities(
    start: str | None = None,
    end: str | None = None,
    limit: int = 200,
    categories: list[str] | None = None,
    pet_id: str | None = None,
) -> list[dict[str, Any]]:
    """Newest-first activity feed. Weigh-in rows carry the `pet_id` they're
    attributed to (None on every other row: box events belong to no cat).
    With `pet_id`, other cats' (and unattributable) weigh-ins drop out but the
    shared box events stay."""
    where, params = _range("timestamp", start, end)
    if categories and (clause := _category_clause(categories)):
        where = f"{where} AND {clause}" if where else f" WHERE {clause}"
    with connect() as conn:
        # Filtering by cat happens after attribution (in Python), so the SQL
        # LIMIT can't apply until then.
        rows = conn.execute(
            f"""SELECT a.id, a.robot_id, r.name AS robot_name, a.timestamp, a.action,
                       a.weight_lbs, a.invalid_at
                FROM activities a LEFT JOIN litter_robots r ON r.id = a.robot_id
                {where} ORDER BY a.timestamp DESC"""
            + ("" if pet_id else " LIMIT ?"),
            params if pet_id else [*params, limit],
        ).fetchall()
        weighed = [r for r in rows if r["weight_lbs"] is not None]
        owners = dict(
            zip((r["id"] for r in weighed), _attribute_weighins(weighed, *_attribution_refs(conn)))
        )
    out = []
    for r in rows:
        owner = owners.get(r["id"])
        if pet_id and r["weight_lbs"] is not None and owner != pet_id:
            continue
        out.append({**_with_invalid(r), "pet_id": owner})
        if len(out) >= limit:
            break
    return out


def get_faults(
    start: str | None = None, end: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    return get_activities(start=start, end=end, limit=limit, categories=["fault"])


def get_feedings(
    start: str | None = None,
    end: str | None = None,
    limit: int = 500,
    pet_id: str | None = None,
) -> list[dict[str, Any]]:
    where, params = _feeder_filter(*_range("timestamp", start, end), pet_id)
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT feeder_id, timestamp, type, amount_cups, name FROM feedings
                {where} ORDER BY timestamp DESC LIMIT ?""",
            [*params, limit],
        ).fetchall()
    return [dict(r) for r in rows]


def get_daily_food(
    start: str | None = None, end: str | None = None, pet_id: str | None = None
) -> list[dict[str, Any]]:
    """Total cups dispensed per day (from `pet_id`'s and shared feeders, if given)."""
    where, params = _feeder_filter(*_range("timestamp", start, end), pet_id)
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT substr(timestamp, 1, 10) AS date,
                       ROUND(SUM(amount_cups), 4) AS cups,
                       COUNT(*) AS feedings
                FROM feedings {where} GROUP BY date ORDER BY date""",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def get_food_levels(
    start: str | None = None, end: str | None = None, pet_id: str | None = None
) -> list[dict[str, Any]]:
    where, params = _feeder_filter(*_range("timestamp", start, end), pet_id)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT feeder_id, timestamp, level FROM food_level{where} ORDER BY timestamp",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


_VALID_WAIT_TIMES = (3, 7, 15, 25, 30)


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# A visit (and its pairing, wait time and weigh-in) belongs to one Litter-Robot;
# rows with robot_id NULL (unclaimed legacy) form their own group.
_Visit = tuple[str | None, datetime, float]  # (robot_id, clean-cycle time, gap secs)


def _pair_owners(pairs: list[_Visit]) -> list[str | None]:
    """The cat behind each visit: whoever made the latest weigh-in on the same
    robot within the visit itself (Cat Detected -> clean cycle, with a minute of
    slack before detection). A visit with no weigh-in (cat never settled on the
    scale) can't be attributed — it must not inherit an earlier visit's cat, nor
    a weigh-in from the other box."""
    by_robot: dict[str | None, tuple[list[datetime], list[str | None]]] = {}
    for r, owner in _attributed_weighins():
        times, owners = by_robot.setdefault(r["robot_id"], ([], []))
        times.append(_parse_ts(r["timestamp"]))
        owners.append(owner)
    out: list[str | None] = []
    for robot, when, gap in pairs:
        times, owners = by_robot.get(robot, ([], []))
        i = bisect_right(times, when)  # times[i - 1] is the latest at/before `when`
        ok = i > 0 and (when - times[i - 1]).total_seconds() <= gap + 60
        out.append(owners[i - 1] if ok else None)
    return out


def get_visit_durations(
    start: str | None = None, end: str | None = None, pet_id: str | None = None
) -> dict[str, Any]:
    """Approximate time-in-box per bathroom visit, across every Litter-Robot.

    A visit is `Cat Detected -> ... -> Clean Cycle In Progress` on one robot; the
    cycle fires `wait_time` minutes AFTER the cat leaves, so duration = (cycle
    start - cat detected) - wait_time. Wait time comes from that robot's
    recorded snapshots (back-extended from its first one — a robot added later
    has no seeded history); for visits with no snapshot at all it's inferred as
    the largest valid setting that fits under the gaps (a gap can't be shorter
    than the wait). Returns count + median/mean seconds (median is robust to odd
    long pairings). With `pet_id`, only visits whose weigh-in (the latest one in
    the visit, on the same robot) is attributed to that pet count.
    """
    where, params = _range("timestamp", start, end)
    cond = "(action = 'Cat Detected' OR action = 'Clean Cycle In Progress')"
    ev_where = f"{where} AND {cond}" if where else f" WHERE {cond}"
    with connect() as conn:
        events = conn.execute(
            f"SELECT robot_id, timestamp, action FROM activities{ev_where} ORDER BY timestamp",
            params,
        ).fetchall()
        waits = conn.execute(
            "SELECT robot_id, timestamp, minutes FROM wait_time ORDER BY timestamp"
        ).fetchall()
        oldest = conn.execute(
            "SELECT id FROM litter_robots ORDER BY setup_at IS NULL, setup_at, id LIMIT 1"
        ).fetchone()

    snaps: dict[str | None, list[tuple[datetime, int]]] = {}
    for w in waits:
        snaps.setdefault(w["robot_id"], []).append((_parse_ts(w["timestamp"]), w["minutes"]))

    def history(robot: str | None) -> list[tuple[datetime, int]]:
        # A robot's own snapshots; else unclaimed legacy ones (the original
        # box's, before claim_legacy_wait_times runs). Legacy activity rows no
        # robot claimed fall back to the oldest robot's, whose history that is.
        return (
            snaps.get(robot)
            or snaps.get(None)
            or (snaps.get(oldest["id"]) if robot is None and oldest else None)
            or []
        )

    # Pair each clean cycle with the same robot's most recent preceding detection
    # (within 30 min, so manual cycles with no recent cat are excluded). The two
    # boxes' streams interleave, so the pairing must never cross robots.
    pairs: list[_Visit] = []
    last_detect: dict[str | None, datetime | None] = {}
    for event in events:
        robot, when = event["robot_id"], _parse_ts(event["timestamp"])
        if event["action"] == "Cat Detected":
            last_detect[robot] = when
        else:  # Clean Cycle In Progress
            detected = last_detect.get(robot)
            if detected is not None:
                gap = (when - detected).total_seconds()
                if 0 < gap <= 1800:
                    pairs.append((robot, when, gap))
            last_detect[robot] = None

    owners = _pair_owners(pairs) if pairs else []
    if pet_id:
        kept = [(p, o) for p, o in zip(pairs, owners) if o == pet_id]
        pairs, owners = [p for p, _ in kept], [o for _, o in kept]

    if not pairs:
        return {"count": 0, "median_sec": None, "mean_sec": None}

    # Backstop for a group with no wait_time rows at all (e.g. legacy rows when
    # nothing is recorded): each gap is wait + duration, so the wait is the
    # largest valid setting that fits under it; take the mode across those
    # visits (robust to the odd bad pairing).
    def _snapped_wait(gap: float) -> int:
        fits = [m for m in _VALID_WAIT_TIMES if m * 60 <= gap]
        return fits[-1] if fits else _VALID_WAIT_TIMES[0]

    unsnapped = [gap for robot, _, gap in pairs if not history(robot)]
    inferred = (
        Counter(_snapped_wait(g) for g in unsnapped).most_common(1)[0][0]
        if unsnapped
        else _VALID_WAIT_TIMES[0]
    )

    def wait_at(robot: str | None, when: datetime) -> int:
        # The setting in effect then; before a robot's first snapshot, that
        # first one (a robot added later has no seeded history); else inferred.
        hist = history(robot)
        active = [m for ts, m in hist if ts <= when]
        if active:
            return active[-1]
        return hist[0][1] if hist else inferred

    # Drop zero-length results (gap <= wait time): pairing artifacts / near-instant
    # detections, not real time-in-box.
    samples = [
        (when, dur, owner)
        for (robot, when, gap), owner in zip(pairs, owners)
        if round(dur := max(0.0, gap - wait_at(robot, when) * 60)) > 0
    ]
    if not samples:
        return {"count": 0, "median_sec": None, "mean_sec": None, "samples": []}
    samples.sort(key=lambda s: s[0])
    durations = sorted(d for _, d, _ in samples)
    n = len(durations)
    median = durations[n // 2] if n % 2 else (durations[n // 2 - 1] + durations[n // 2]) / 2
    return {
        "count": n,
        "median_sec": round(median),
        "mean_sec": round(sum(durations) / n),
        # Per-visit (cycle timestamp, seconds, attributed pet_id or None) so the
        # dashboard can bucket the durations into a range band alongside the
        # visit-count bars, and split them per cat.
        "samples": [[when.isoformat(), round(dur), owner] for when, dur, owner in samples],
    }


def get_stats(pet_id: str | None = None) -> dict[str, Any]:
    with connect() as conn:
        # Invalidated readings are excluded from every weight figure.
        wclause, wparams = "WHERE invalid_at IS NULL", []
        if pet_id:
            wclause += " AND pet_id = ?"
            wparams = [pet_id]
        weight = conn.execute(
            f"""SELECT COUNT(*) AS count, MIN(weight_lbs) AS min, MAX(weight_lbs) AS max,
                       MIN(timestamp) AS first, MAX(timestamp) AS last
                FROM weight_readings {wclause}""",
            wparams,
        ).fetchone()

        latest = conn.execute(
            f"""SELECT weight_lbs FROM weight_readings {wclause}
                ORDER BY timestamp DESC LIMIT 1""",
            wparams,
        ).fetchone()
        earliest = conn.execute(
            f"""SELECT weight_lbs FROM weight_readings {wclause}
                ORDER BY timestamp ASC LIMIT 1""",
            wparams,
        ).fetchone()

        # Cycles are stored per robot per day; a day's usage is all robots'.
        usage = conn.execute(
            "SELECT COALESCE(SUM(cycles), 0) AS total, COUNT(DISTINCT date) AS days "
            "FROM daily_usage"
        ).fetchone()
        busiest = conn.execute(
            "SELECT date, SUM(cycles) AS cycles FROM daily_usage GROUP BY date "
            "ORDER BY cycles DESC, date DESC LIMIT 1"
        ).fetchone()

        # Feeder stats cover only the pet's own + shared feeders (all, with no pet).
        fwhere, fparams = _feeder_filter("", [], pet_id)
        since_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        feed = conn.execute(
            "SELECT COUNT(*) AS count, COALESCE(SUM(amount_cups), 0) AS total_cups "
            f"FROM feedings{fwhere}",
            fparams,
        ).fetchone()
        rwhere, rparams = _feeder_filter(" WHERE timestamp >= ?", [since_24h], pet_id)
        recent = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_cups), 0) AS cups "
            f"FROM feedings{rwhere}",
            rparams,
        ).fetchone()
        last_feeding = conn.execute(
            f"SELECT timestamp, type, amount_cups, name FROM feedings{fwhere} "
            "ORDER BY timestamp DESC LIMIT 1",
            fparams,
        ).fetchone()
        food = conn.execute(
            f"SELECT level, timestamp FROM food_level{fwhere} ORDER BY timestamp DESC LIMIT 1",
            fparams,
        ).fetchone()
        faults = conn.execute(
            f"SELECT COUNT(*) AS count FROM activities WHERE {_FAULT_WHERE}"
        ).fetchone()
        last_fault = conn.execute(
            f"SELECT a.timestamp, a.action, r.name AS robot_name FROM activities a "
            f"LEFT JOIN litter_robots r ON r.id = a.robot_id WHERE {_FAULT_WHERE} "
            "ORDER BY a.timestamp DESC LIMIT 1"
        ).fetchone()
        robots = _litter_robot_stats(conn)

    latest_w = latest["weight_lbs"] if latest else None
    earliest_w = earliest["weight_lbs"] if earliest else None
    change = (
        round(latest_w - earliest_w, 2)
        if latest_w is not None and earliest_w is not None
        else None
    )
    total_days = usage["days"] or 0
    return {
        "weight": {
            "count": weight["count"],
            "latest": latest_w,
            "min": weight["min"],
            "max": weight["max"],
            "change": change,
            "first": weight["first"],
            "last": weight["last"],
        },
        "usage": {
            "total_cycles": usage["total"],
            "days": total_days,
            "avg_cycles": round(usage["total"] / total_days, 2) if total_days else 0,
            "busiest_day": dict(busiest) if busiest else None,
        },
        "feeder": {
            "food_level": food["level"] if food else None,
            "feedings": feed["count"] if feed else 0,
            "total_cups": round(feed["total_cups"], 4) if feed else 0,
            "last_24h_cups": round(recent["cups"], 4) if recent else 0,
            "last_24h_feedings": recent["n"] if recent else 0,
            "last_feeding": dict(last_feeding) if last_feeding else None,
        },
        "faults": {
            "count": faults["count"] if faults else 0,
            "last": dict(last_fault) if last_fault else None,
        },
        # The same usage + fault figures for each Litter-Robot, oldest first.
        "litter_robots": robots,
    }


def _litter_robot_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute(
        "SELECT id, name FROM litter_robots ORDER BY setup_at IS NULL, setup_at, id"
    ).fetchall():
        usage = conn.execute(
            "SELECT COALESCE(SUM(cycles), 0) AS total, COUNT(*) AS days "
            "FROM daily_usage WHERE robot_id = ?",
            [r["id"]],
        ).fetchone()
        busiest = conn.execute(
            "SELECT date, cycles FROM daily_usage WHERE robot_id = ? "
            "ORDER BY cycles DESC, date DESC LIMIT 1",
            [r["id"]],
        ).fetchone()
        faults = conn.execute(
            f"SELECT COUNT(*) AS n FROM activities WHERE robot_id = ? AND {_FAULT_WHERE}",
            [r["id"]],
        ).fetchone()
        last_fault = conn.execute(
            f"SELECT timestamp, action FROM activities WHERE robot_id = ? AND {_FAULT_WHERE} "
            "ORDER BY timestamp DESC LIMIT 1",
            [r["id"]],
        ).fetchone()
        days = usage["days"] or 0
        out.append(
            {
                "id": r["id"],
                "name": r["name"],
                "usage": {
                    "total_cycles": usage["total"],
                    "days": days,
                    "avg_cycles": round(usage["total"] / days, 2) if days else 0,
                    "busiest_day": dict(busiest) if busiest else None,
                },
                "faults": {
                    "count": faults["n"],
                    "last": dict(last_fault) if last_fault else None,
                },
            }
        )
    return out


# --------------------------------------------------------------------------- #
# Web Push subscriptions (push.py)
# --------------------------------------------------------------------------- #
def save_push_subscription(
    *, endpoint: str, p256dh: str, auth: str, user_agent: str | None = None
) -> bool:
    """Idempotent: a browser re-posting the same subscription refreshes the
    row's keys rather than adding a second. Returns True when it was new."""
    with connect() as conn:
        known = conn.execute(
            "SELECT 1 FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        ).fetchone()
        conn.execute(
            """
            INSERT INTO push_subscriptions
                (endpoint, p256dh, auth, user_agent, created_at, last_error)
            VALUES (?, ?, ?, ?, ?, NULL)
            ON CONFLICT(endpoint) DO UPDATE SET
                p256dh = excluded.p256dh, auth = excluded.auth,
                user_agent = excluded.user_agent, last_error = NULL
            """,
            (endpoint, p256dh, auth, user_agent, _now()),
        )
    return known is None


def delete_push_subscription(endpoint: str) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
        return cur.rowcount > 0


def list_push_subscriptions() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT endpoint, p256dh, auth, user_agent, created_at, last_error, last_sent_at "
            "FROM push_subscriptions ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def count_push_subscriptions() -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]


def mark_push_result(endpoint: str, error: str | None) -> None:
    with connect() as conn:
        if error is None:
            conn.execute(
                "UPDATE push_subscriptions SET last_error = NULL, last_sent_at = ? WHERE endpoint = ?",
                (_now(), endpoint),
            )
        else:
            conn.execute(
                "UPDATE push_subscriptions SET last_error = ? WHERE endpoint = ?",
                (error, endpoint),
            )


# --------------------------------------------------------------------------- #
# Stuck-robot watchdog events (watchdog.py)
# --------------------------------------------------------------------------- #
def insert_watchdog_event(
    *, robot_id: str, robot_name: str | None, event: str, detail: str | None = None
) -> None:
    now = _now()
    with connect() as conn:
        conn.execute(
            "INSERT INTO watchdog_events (timestamp, robot_id, robot_name, event, detail, inserted_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (now, robot_id, robot_name, event, detail, now),
        )


def get_watchdog_events(limit: int = 20) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT timestamp, robot_id, robot_name, event, detail FROM watchdog_events "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]
