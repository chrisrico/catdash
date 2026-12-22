"""Two Litter-Robots on one account: each robot's activity, daily cycle counts
and wait time are stored apart and combined only when read, and a DB from before
robots were told apart is migrated and its rows claimed without duplicates.

Mirrors the real account: "Poodini" (since 2025-09) plus "Upstairs" (added
2026-12-18), both on a 15-min wait time.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = str(Path(_TMP.name) / "test.db")

from catdash import db  # noqa: E402
from catdash.config import get_settings  # noqa: E402

get_settings.cache_clear()

A, B = "poodini", "upstairs"


def _act(robot, ts, action, weight=None):
    return {"robot_id": robot, "timestamp": ts, "action": action, "weight_lbs": weight}


def _reset():
    path = Path(os.environ["DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


class TwoRobotsTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        _TMP.cleanup()

    def setUp(self):
        _reset()
        db.init_db()
        db.upsert_litter_robots(
            [
                {"id": A, "name": "Poodini", "setup_at": "2025-09-22T00:00:00+00:00"},
                {"id": B, "name": "Upstairs", "setup_at": "2026-12-18T00:00:00+00:00"},
            ]
        )
        db.claim_legacy_wait_times(A)
        db.record_wait_time(A, 15)
        db.record_wait_time(B, 15)

    def test_cursors_are_per_robot(self):
        db.upsert_activities([_act(A, "2026-12-21T16:39:02+00:00", "Clean Cycle In Progress")])
        self.assertEqual(db.latest_activity_timestamp(A), "2026-12-21T16:39:02+00:00")
        self.assertIsNone(db.latest_activity_timestamp(B))  # B still gets a full backfill

    def test_same_event_on_both_robots_is_kept_twice(self):
        rows = [_act(r, "2026-12-21T16:00:00+00:00", "Clean Cycle Complete") for r in (A, B)]
        self.assertEqual(db.upsert_activities(rows), 2)
        self.assertEqual(db.upsert_activities(rows), 0)  # and re-collection dedups

    def test_daily_cycles_add_up_across_robots(self):
        db.upsert_daily_usage(A, [{"date": "2026-12-21", "cycles": 4}])
        db.upsert_daily_usage(B, [{"date": "2026-12-21", "cycles": 2}])
        db.upsert_daily_usage(A, [{"date": "2026-12-21", "cycles": 4}])  # re-collect
        usage = {d["date"]: d["cycles"] for d in db.get_usage()}
        self.assertEqual(usage["2026-12-21"], 6)
        stats = db.get_stats()["usage"]
        self.assertEqual((stats["total_cycles"], stats["days"]), (6, 1))
        self.assertEqual(stats["busiest_day"], {"date": "2026-12-21", "cycles": 6})
        self.assertEqual(db.latest_usage_date(B), "2026-12-21")

    def test_stats_break_usage_and_faults_down_by_robot(self):
        db.upsert_daily_usage(A, [{"date": "2026-12-20", "cycles": 2}, {"date": "2026-12-21", "cycles": 4}])
        db.upsert_daily_usage(B, [{"date": "2026-12-21", "cycles": 2}])
        db.upsert_activities([_act(B, "2026-12-21T10:00:00+00:00", "Drawer Full")])
        a, b = db.get_stats()["litter_robots"]
        self.assertEqual((a["name"], a["usage"]["total_cycles"], a["usage"]["avg_cycles"]), ("Poodini", 6, 3.0))
        self.assertEqual((b["name"], b["usage"]["total_cycles"], b["faults"]["count"]), ("Upstairs", 2, 1))
        self.assertEqual(a["faults"], {"count": 0, "last": None})
        self.assertEqual(b["faults"]["last"]["action"], "Drawer Full")

    def test_activity_feed_names_the_robot(self):
        db.upsert_activities([_act(B, "2026-12-21T16:43:18+00:00", "Clean Cycle In Progress")])
        (row,) = db.get_activities()
        self.assertEqual((row["robot_id"], row["robot_name"]), (B, "Upstairs"))

    def test_wait_time_is_tracked_per_robot(self):
        # Different settings on the two boxes must not flip-flop new rows in.
        db.record_wait_time(B, 7)
        self.assertFalse(db.record_wait_time(A, 15))
        self.assertFalse(db.record_wait_time(B, 7))

    def test_interleaved_visits_pair_within_each_robot(self):
        # Real 2026-12-21 sequence: Poodini's visit overlaps Upstairs'.
        db.upsert_activities(
            [
                _act(A, "2026-12-21T16:22:52+00:00", "Cat Detected"),
                _act(A, "2026-12-21T16:24:02+00:00", "Pet Weight Recorded: 11.34 lbs", 11.34),
                _act(B, "2026-12-21T16:28:12+00:00", "Cat Detected"),
                _act(A, "2026-12-21T16:39:02+00:00", "Clean Cycle In Progress"),
                _act(B, "2026-12-21T16:43:18+00:00", "Clean Cycle In Progress"),
            ]
        )
        samples = {ts: secs for ts, secs, _ in db.get_visit_durations()["samples"]}
        # A: 16:10 gap - 15:00 wait = 70s.  B: 15:06 gap - 15:00 = 6s.
        self.assertEqual(samples["2026-12-21T16:39:02+00:00"], 70)
        self.assertEqual(samples["2026-12-21T16:43:18+00:00"], 6)

    def test_new_robot_uses_its_own_first_wait_time_before_it(self):
        # B's first snapshot is "now", after this visit; it must not fall back
        # to Poodini's seeded 7-min era or the inferred value.
        db.record_wait_time(B, 7)  # B's latest is 7, but its first was 15
        db.upsert_activities(
            [
                _act(B, "2026-12-19T10:00:00+00:00", "Cat Detected"),
                _act(B, "2026-12-19T10:16:00+00:00", "Clean Cycle In Progress"),
            ]
        )
        samples = {ts: secs for ts, secs, _ in db.get_visit_durations()["samples"]}
        self.assertEqual(samples["2026-12-19T10:16:00+00:00"], 60)

    def test_per_cat_visit_needs_a_weigh_in_on_the_same_robot(self):
        db.upsert_pets([{"id": "sat", "name": "Satoshi"}, {"id": "lily", "name": "Lilybug"}])
        db.upsert_weight_readings(
            [
                {"pet_id": "sat", "timestamp": "2026-12-21T16:24:05+00:00", "weight_lbs": 11.34},
                {"pet_id": "lily", "timestamp": "2026-12-21T15:00:00+00:00", "weight_lbs": 9.4},
            ]
        )
        db.upsert_activities(
            [
                _act(A, "2026-12-21T16:22:52+00:00", "Cat Detected"),
                # Satoshi weighs in on A during B's visit window, too.
                _act(B, "2026-12-21T16:23:00+00:00", "Cat Detected"),
                _act(A, "2026-12-21T16:24:02+00:00", "Pet Weight Recorded: 11.34 lbs", 11.34),
                _act(A, "2026-12-21T16:39:02+00:00", "Clean Cycle In Progress"),
                _act(B, "2026-12-21T16:40:00+00:00", "Clean Cycle In Progress"),
            ]
        )
        sat = {ts: secs for ts, secs, _ in db.get_visit_durations(pet_id="sat")["samples"]}
        self.assertEqual(list(sat), ["2026-12-21T16:39:02+00:00"])  # not B's visit
        # All cats: B's visit is counted but belongs to no cat.
        owners = {ts: pet for ts, _, pet in db.get_visit_durations()["samples"]}
        self.assertEqual(
            owners, {"2026-12-21T16:39:02+00:00": "sat", "2026-12-21T16:40:00+00:00": None}
        )


class LegacyMigrationTest(unittest.TestCase):
    """A DB written before robot_id existed: one merged stream, date-keyed
    cycle counts, one global wait-time series."""

    def setUp(self):
        _reset()
        conn = sqlite3.connect(os.environ["DB_PATH"])
        conn.executescript(
            """
            CREATE TABLE activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                action TEXT NOT NULL, weight_lbs REAL, inserted_at TEXT NOT NULL,
                invalid_at TEXT, UNIQUE (timestamp, action));
            CREATE TABLE daily_usage (
                date TEXT PRIMARY KEY, cycles INTEGER, updated_at TEXT NOT NULL);
            CREATE TABLE wait_time (
                timestamp TEXT PRIMARY KEY, minutes INTEGER, inserted_at TEXT NOT NULL);
            INSERT INTO activities VALUES
                (10, '2025-10-01T10:00:00+00:00', 'Clean Cycle Complete', NULL, 'x', NULL),
                (11, '2026-12-21T15:29:47+00:00', 'Pet Weight Recorded: 9.4 lbs', 9.4, 'x', 'flagged'),
                (12, '2026-12-21T16:39:02+00:00', 'Clean Cycles: 750', NULL, 'x', NULL),
                (13, '2026-12-21T16:43:18+00:00', 'Clean Cycles: 11', NULL, 'x', NULL);
            -- 2026-12-21 held only one robot's count (the last one collected).
            INSERT INTO daily_usage VALUES ('2025-10-01', 2, 'x'), ('2026-12-21', 3, 'x');
            INSERT INTO wait_time VALUES ('2026-06-14T06:57:33+00:00', 15, 'x');
            """
        )
        conn.commit()
        conn.close()
        db.init_db()

    def test_migration_keeps_rows_ids_and_flags(self):
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, robot_id, invalid_at FROM activities ORDER BY id"
            ).fetchall()
        self.assertEqual([r["id"] for r in rows], [10, 11, 12, 13])
        self.assertTrue(all(r["robot_id"] is None for r in rows))
        self.assertEqual(rows[1]["invalid_at"], "flagged")
        self.assertEqual({d["date"]: d["cycles"] for d in db.get_usage()}["2025-10-01"], 2)

    def test_each_robot_claims_its_own_legacy_rows(self):
        new_a = db.upsert_activities(
            [
                _act(A, "2025-10-01T10:00:00+00:00", "Clean Cycle Complete"),
                _act(A, "2026-12-21T15:29:47+00:00", "Pet Weight Recorded: 9.4 lbs", 9.4),
                _act(A, "2026-12-21T16:39:02+00:00", "Clean Cycles: 750"),
                _act(A, "2026-12-21T23:53:17+00:00", "Clean Cycles: 752"),  # genuinely new
            ]
        )
        new_b = db.upsert_activities([_act(B, "2026-12-21T16:43:18+00:00", "Clean Cycles: 11")])
        self.assertEqual((new_a, new_b), (1, 0))
        with db.connect() as conn:
            owner = dict(conn.execute("SELECT id, robot_id FROM activities").fetchall())
            invalid = conn.execute("SELECT invalid_at FROM activities WHERE id = 11").fetchone()[0]
        self.assertEqual((owner[10], owner[11], owner[12], owner[13]), (A, A, A, B))
        self.assertEqual(invalid, "flagged")  # claiming keeps the flag

    def test_rows_too_old_to_re_fetch_go_to_the_robot_that_existed_then(self):
        # Whisker no longer returns 2025-10-01, so no re-fetch claims row 10;
        # it predates Upstairs' setup, so it's Poodini's. Row 13 (after B's
        # setup, never re-fetched here) could be either robot's: left NULL.
        db.claim_legacy_activities(A, "2026-12-18T18:15:18.336Z")
        with db.connect() as conn:
            owner = dict(conn.execute("SELECT id, robot_id FROM activities").fetchall())
        self.assertEqual((owner[10], owner[13]), (A, None))
        db.claim_legacy_activities(A, None)  # a single-robot account owns all
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM activities WHERE robot_id IS NULL").fetchone()
            )

    def test_legacy_days_before_the_second_robot_are_the_oldest_robots(self):
        db.upsert_litter_robots([{"id": A, "name": "Poodini"}])
        db.claim_legacy_usage(A, "2026-12-18T18:15:18.336Z")
        with db.connect() as conn:
            owner = dict(conn.execute("SELECT date, robot_id FROM daily_usage").fetchall())
        self.assertEqual(owner, {"2025-10-01": A, "2026-12-21": None})

    def test_per_robot_counts_replace_the_overwritten_legacy_day(self):
        db.upsert_daily_usage(A, [{"date": "2026-12-21", "cycles": 4}])
        db.upsert_daily_usage(B, [{"date": "2026-12-21", "cycles": 2}])
        usage = {d["date"]: d["cycles"] for d in db.get_usage()}
        self.assertEqual(usage["2026-12-21"], 6)  # not 3 + 4 + 2
        self.assertEqual(usage["2025-10-01"], 2)  # legacy day nobody re-reports stays

    def test_wait_time_seed_is_not_re_added_after_claim(self):
        db.claim_legacy_wait_times(A)
        db.init_db()  # every startup re-runs the seed
        db.init_db()
        with db.connect() as conn:
            rows = conn.execute("SELECT robot_id, timestamp FROM wait_time").fetchall()
        self.assertEqual(len(rows), 3)  # live snapshot + 2 seeds, all A's
        self.assertTrue(all(r["robot_id"] == A for r in rows))


if __name__ == "__main__":
    unittest.main()
