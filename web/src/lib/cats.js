// Per-cat helpers shared by the overview and the single-cat view, so a cat's
// numbers read the same wherever they appear.
import { median, rejectWeightOutliers } from "./api.js";

const DAY = 86400000;
const ms = (ts) => new Date(ts).getTime();

// A cat's colour slot is its position in /api/pets, which the server orders by
// when each cat joined: colour follows the cat, so filtering to one cat or
// adding a new one never repaints the others. -1 = unattributed.
export const catSlot = (pets, petId) => pets.findIndex((p) => p.id === petId);

export const catColor = (c, pets, petId) => {
  const i = catSlot(pets, petId);
  return i < 0 ? c.unknownCat : c.cats[i % c.cats.length];
};

// The same colour as a CSS custom property (--cat-N / --cat-none in app.css),
// for dots and tags outside the charts.
export const catVar = (pets, petId) => {
  const i = catSlot(pets, petId);
  return i < 0 ? "var(--cat-none)" : `var(--cat-${i % 4})`;
};

export const catName = (pets, petId) =>
  pets.find((p) => p.id === petId)?.name || "Unknown";

// Feeders a cat eats from: its own plus shared (unassigned) ones.
export const feedersFor = (feeders, petId) =>
  feeders.filter((f) => !f.pet_id || f.pet_id === petId);

// [ms, lbs] weigh-ins that count toward a weight trend: the cat's own, not
// flagged invalid, outlier-rejected. Run per cat — two cats' readings in one
// series would have the lighter cat rejected as "outliers" of the heavier.
export function trendPoints(raw, petId) {
  return rejectWeightOutliers(
    (raw ?? [])
      .filter((r) => (petId === undefined || r.pet_id === petId) && !r.invalid)
      .map((r) => [ms(r.timestamp), r.weight_lbs])
  );
}

// Days a per-day rate is averaged over: the calendar span from the later of
// the range start and when the cat (or data) first appears, to now. Gaps count
// as zero days; averaging over days-with-a-visit hides a cat that's off the
// scale for weeks. `firstMs` = the cat's first-ever reading (pets.first_seen)
// or the first data point in range; a cat that joined mid-range isn't diluted
// by days before it arrived.
export function spanDays(firstMs, rangeStartMs) {
  const from = Math.max(rangeStartMs ?? -Infinity, firstMs ?? -Infinity);
  return from === -Infinity ? 0 : Math.max(1, (Date.now() - from) / DAY);
}

// When a cat joined: the earlier of its first curated reading (first_seen) and
// its first weigh-in — curated history can start later than the raw stream
// (Whisker keeps only days of it), so first_seen alone can be months late.
export const joinedMs = (firstSeenMs, firstVisitMs) => {
  const xs = [firstSeenMs, firstVisitMs].filter((x) => x != null);
  return xs.length ? Math.min(...xs) : null;
};

// Start of the selected range in ms (null = all time). Computed locally, not
// from rangeToStart's UTC date string, which reads a day late west of UTC.
export const rangeStartOf = (range) =>
  range === "all" ? null : Date.now() - Number(range) * DAY;

// Headline numbers for one cat over the loaded range.
//   weights: /api/weights ({curated, raw}); raw rows carry pet_id.
//   samples: /api/habits duration.samples ([ts, sec, pet_id]).
export function catSummary({ petId, weights, samples = [], rangeStartMs = null, firstSeenMs = null }) {
  const raw = (weights?.raw ?? []).filter((r) => r.pet_id === petId);
  const pts = trendPoints(raw, petId);
  const curated = (weights?.curated ?? []).filter((r) => r.pet_id === petId && !r.invalid);

  // Latest weight: Whisker's own per-pet reading when there is one (it's what
  // the app shows), else the newest weigh-in that survived outlier rejection.
  const last = curated.at(-1);
  const latest = last
    ? { lbs: last.weight_lbs, ms: ms(last.timestamp) }
    : pts.length
      ? { lbs: pts.at(-1)[1], ms: pts.at(-1)[0] }
      : null;

  // Change across the range: the first week's median vs the last week's, so a
  // single noisy weigh-in at either end can't swing it. Needs two weeks of span.
  let change = null;
  if (pts.length >= 2 && pts.at(-1)[0] - pts[0][0] >= 14 * DAY) {
    const t0 = pts[0][0];
    const t1 = pts.at(-1)[0];
    const first = median(pts.filter((p) => p[0] < t0 + 7 * DAY).map((p) => p[1]));
    const end = median(pts.filter((p) => p[0] > t1 - 7 * DAY).map((p) => p[1]));
    change = { lbs: Math.round((end - first) * 100) / 100, sinceMs: t0 };
  }

  // Every weigh-in is a visit, including ones flagged invalid (the cat was
  // there; only the weight was bad).
  const visitMs = raw.map((r) => ms(r.timestamp));
  const days = spanDays(joinedMs(firstSeenMs, visitMs[0]), rangeStartMs);
  const durs = samples.filter((s) => s[2] === petId).map((s) => s[1]);

  return {
    latest,
    change,
    visits: visitMs.length,
    perDay: days ? visitMs.length / days : null,
    lastVisitMs: visitMs.at(-1) ?? null,
    medianSec: durs.length ? median(durs) : null,
  };
}

export const fmtSec = (sec) =>
  sec == null ? null : sec < 90 ? `~${Math.round(sec)}s` : `~${(sec / 60).toFixed(1)} min`;

export const fmtChange = (lbs) =>
  `${lbs > 0 ? "▲" : lbs < 0 ? "▼" : "■"} ${Math.abs(lbs).toFixed(2)} lbs`;

// "Oct 6", or "Sep 25, 2025" when it isn't this year.
export const fmtDay = (msVal) => {
  const d = new Date(msVal);
  const opts = { month: "short", day: "numeric" };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";
  return d.toLocaleDateString(undefined, opts);
};

// "3h ago" / "2d ago" — for "last visit", where recency is the point.
export function fmtAgo(msVal) {
  const mins = Math.round((Date.now() - msVal) / 60000);
  if (mins < 60) return `${Math.max(1, mins)}m ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 36) return `${hrs}h ago`;
  return `${Math.round(hrs / 24)}d ago`;
}
