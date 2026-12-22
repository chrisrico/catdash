<script>
  // The shared devices: the litter box (no cat of its own) and each feeder,
  // with who it feeds. These used to sit among a cat's cards, where a fault
  // count or a hopper level read as if it were that cat's.
  //   stats: /api/stats with no pet filter (household-wide).
  //   foodLevels: /api/food levels for the selected range; rows carry feeder_id.
  import { fmtDateTime, fmtCups, dayToLocalTime } from "./api.js";
  import { catVar, fmtDay } from "./cats.js";

  let { stats, feeders = [], pets = [], foodLevels = [], onAssignFeeder = null } = $props();

  // One card per Litter-Robot when there are several (each with its own
  // cycles and faults); a single box keeps the household-wide "Litter box" card.
  const boxes = $derived(
    (stats?.litter_robots?.length ?? 0) > 1
      ? stats.litter_robots
      : [{ id: "all", name: "Litter box", usage: stats?.usage, faults: stats?.faults }]
  );

  // Hopper sparkline for one feeder: its level snapshots in range, carried to
  // now. With none in range, the current level (stats, which aren't
  // range-limited) still shows, without a line — only knowable when it's the
  // one feeder, since stats report a single level.
  function hopper(feederId) {
    const lv = (foodLevels ?? []).filter((l) => l.feeder_id === feederId && l.level != null);
    if (!lv.length) {
      const now = solo ? stats?.feeder?.food_level : null;
      return now == null ? null : { level: now, path: null };
    }
    const pts = lv.map((l) => [new Date(l.timestamp).getTime(), l.level]);
    pts.push([Date.now(), pts.at(-1)[1]]);
    const W = 120,
      H = 28;
    const minx = pts[0][0],
      maxx = pts.at(-1)[0];
    const path = pts
      .map((p, i) => {
        const x = maxx > minx ? ((p[0] - minx) / (maxx - minx)) * W : (i / Math.max(1, pts.length - 1)) * W;
        return `${i ? "L" : "M"}${x.toFixed(1)},${(H - (p[1] / 100) * H).toFixed(1)}`;
      })
      .join(" ");
    return { level: pts.at(-1)[1], path, W, H };
  }

  // Last-feeding / last-24h figures in /api/stats span every feeder, so they
  // only describe a feeder's own card when it's the only one.
  const solo = $derived(feeders.length === 1);
</script>

<section class="household">
  {#each boxes as box (box.id)}
    {@const usage = box.usage}
    {@const fault = box.faults ?? { count: 0, last: null }}
    <div class="card">
      <div class="label">{box.name || "Litter box"}</div>
      <div class="value">
        {usage ? usage.avg_cycles.toFixed(1) : "—"}<small> cycles / day</small>
      </div>
      <div class="delta flat">
        {#if usage?.busiest_day}all-time average · busiest: {usage.busiest_day.cycles} on {fmtDay(dayToLocalTime(usage.busiest_day.date))}{/if}
      </div>
      <div class="house-row">
        <span>Faults</span>
        <span class:bad={fault.count > 0}>
          {fault.count}{#if fault.last}{" · "}last {fault.last.action}, {fmtDateTime(fault.last.timestamp)}{/if}
        </span>
      </div>
    </div>
  {/each}

  {#each feeders as f (f.id)}
    {@const h = hopper(f.id)}
    <div class="card">
      <div class="label">{f.name || "Feeder"}</div>
      <div class="hopper">
        <div class="value">{h ? h.level : "—"}<small>% in hopper</small></div>
        {#if h?.path}
          <svg class="sparkline" viewBox="0 0 {h.W} {h.H}" preserveAspectRatio="none" aria-hidden="true">
            <path d={h.path} fill="none" />
          </svg>
        {/if}
      </div>
      {#if solo && stats?.feeder}
        <div class="delta flat">
          {fmtCups(stats.feeder.last_24h_cups)} in last 24h{#if stats.feeder.last_feeding}{" · "}last {stats.feeder.last_feeding.name || stats.feeder.last_feeding.type}, {fmtDateTime(stats.feeder.last_feeding.timestamp)}{/if}
        </div>
      {/if}
      {#if pets.length > 1 && onAssignFeeder}
        <label class="house-row">
          <span>Feeds</span>
          <span class="feeds-pick" style="--dot: {f.pet_id ? catVar(pets, f.pet_id) : 'transparent'}">
            <span class="cat-dot"></span>
            <select
              value={f.pet_id ?? ""}
              onchange={async (e) => {
                const el = e.currentTarget;
                // A failed save leaves `feeders` unchanged, so Svelte won't reset
                // the DOM value itself; put the saved assignment back by hand.
                if (!(await onAssignFeeder(f.id, el.value))) el.value = f.pet_id ?? "";
              }}
            >
              <option value="">Every cat (shared)</option>
              {#each pets as p (p.id)}
                <option value={p.id}>{p.name || p.id}</option>
              {/each}
            </select>
          </span>
        </label>
      {/if}
    </div>
  {/each}
</section>
