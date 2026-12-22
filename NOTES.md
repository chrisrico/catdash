# Catdash notes

Decision log / gotchas that git history can't tell you. Read before proposing approaches.

## Whisker activity limit (2026-11-17)

- **`getLitterRobot4Activity` caps `limit` at 10000** (enforced from ~2026-11-13;
  50000 had worked before). Over the cap it returns `errors` + null data, and
  the collector used to treat that as "0 new activities", so litter visits
  silently stopped for 4 days while weights (a different endpoint) kept coming.
  Now clamped, and GraphQL errors raise. See `tests/test_activity_fetch.py`.
- Rows come back **newest-first**, so a limit truncates the *oldest* rows. A
  from-scratch backfill only gets the latest 10000 (~a year at ~30 rows/day).

## Per-cat data (2026-10-07)

Account: Satoshi (~11 lb) + Lilybug (~7.5 lb, joined ~Oct 2026), two shared
Litter-Robots ("Poodini"; "Upstairs" since 2026-12-18), ONE feeder ("Foodboi"). Lilybug is fed by hand, so a cat
can have no feeder at all; the UI then hides the food series.

- **Litter-box activity has no pet field.** `getLitterRobot4Activity` rows are just
  "Pet Weight Recorded: N lbs". Per-cat visits are inferred by matching Whisker's
  curated per-pet readings (`weight_readings`), which are the same weigh-in stamped
  a few seconds later. See `db._attribute_weighins`, tested in `tests/test_pet_attribution.py`.
- **Whisker's curated pet weight history is rolling (~5 days).** On 2026-10-07,
  `fetch_weight_history(limit=5000)` returned only 5–7 readings per cat. Our DB is
  the only long-term copy. Older raw weigh-ins fall back to the nearest weight,
  but only among cats already tracked at that time. Without that guard, a 6.3 lb
  January reading went to Lilybug, who wasn't around yet.
- **Feedings had no feeder_id before this change.** NULL never collides in
  UNIQUE(feeder_id, timestamp, type), so each feeder's first full re-fetch would
  duplicate the legacy rows. `upsert_feedings` instead claims a matching NULL row
  (same timestamp + type). Tried first and dropped: bulk-claiming every NULL row
  for the sole feeder. It still duplicates when 2+ feeders exist at upgrade, and
  it mislabels a replaced unit's history. Hopper snapshots can't be re-fetched,
  so those are still bulk-claimed, and only when there's exactly one feeder.
  Verified on a copy of the real DB: 6445 legacy + 271 new = 6716 rows, 0 NULL, 0 dupes.
- Unassigned feeder = shared (it shows for every cat) rather than "nobody's", so
  the single-cat / never-configured case behaves the same as before.

## Multi-cat dashboard (2026-11-13)

"All cats" is an overview (a card + a weight line per cat, visits stacked by
cat, a Household section for the box and feeders), not a pooled view. Gotchas:

- **Never pool two cats' weigh-ins.** `rejectWeightOutliers` uses a rolling
  median with 15% tolerance: Satoshi (~11 lb) and Lilybug (~8 lb) differ ~30%, so
  pooled, the minority cat's readings were silently discarded as outliers and the
  old "All cats" weight line was really just Satoshi. Filter per cat first
  (`cats.js trendPoints`).
- **Old stat cards blended cats.** `/api/stats` weight `change` was the first
  reading of one cat minus the latest of another (−2.25 lbs), labelled "over
  range" though stats ignore range. Weight change is now computed client-side per
  cat over the loaded range; `/api/stats` is only used household-wide.
- **ECharts stacks bars by data index, not x value.** Per-cat visit series with
  different bucket sets misalign (segments float on the wrong bars). Every
  stacked series gets the same zero-filled bucket list (HabitsChart byCat).
- **Visits/day averages over calendar days**, not days with a visit: Lilybug
  wasn't weighed Oct 10–28, and days-with-visits made her look like 1.7/day.
- **Cat colour = join order** (`get_pets` orders by first weight reading), so a
  new cat never repaints the existing ones. Palette validated with the dataviz
  validator; `--cat-N` in app.css mirrors `cats` in echarts.js.

## Second Litter-Robot (2026-12-22)

"Upstairs" (LR4S1322354) joined Poodini on 2026-12-18. Until then nothing stored
which box an event came from, so:
- `activities` merged both streams (dedup key `(timestamp, action)`, one shared
  incremental cursor); visit pairing crossed boxes (Poodini's 16:39 cycle paired
  with Upstairs' 16:28 detection, Upstairs' 16:43 cycle dropped).
- `daily_usage` was keyed by date: each run the last robot collected overwrote the
  other's count (12-21 stored 3, real total 5).
- `wait_time` was one global series — two different delays would flip-flop.

Now all three carry `robot_id` (migration rebuilds the tables, keeping activity ids
and invalid flags). Legacy rows (robot_id NULL) are claimed like legacy feedings:
each robot's first run re-fetches its full history and claims the matching NULL
row. Gotchas:
- **Whisker's activity history now reaches back only ~13 months** (to 2025-11-21 on
  2026-12-22), so Poodini's first two months can't be re-fetched. NULL rows older
  than the second robot's setup are given to the oldest robot
  (`claim_legacy_activities`); later ones a re-fetch didn't claim stay NULL.
- Seeded wait-time history is Poodini's; it's seeded NULL and claimed by the
  oldest robot. A robot added later back-extends its first snapshot.
- The insight window is clamped to setup + 1 day, so a robot's setup day has no
  daily cycle count (Upstairs: 12-18). Its activity rows are still there.
- Verified on a copy of the real DB: 4680 legacy + 6 new = 4686 rows, 0 NULL,
  0 dupes, 5 invalid flags kept; second run incremental per robot, 0 new.

## Change log
- 2026-10-07 → per-cat feeders + weigh-in attribution → (see `git log --grep=feeder`)
- 2026-12-22 → per-robot Litter-Robot data → (see `git log --grep=Litter-Robot`)
