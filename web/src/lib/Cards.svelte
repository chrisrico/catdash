<script>
  // Headline cards for ONE cat. Only things that belong to the cat live here —
  // the box's faults and the feeder's hopper are household facts (Household).
  //   summary: catSummary() for this cat over the loaded range.
  //   food:    /api/food for this cat (its own + shared feeders), or null.
  //   feederNames: names of the feeders it eats from; [] = fed by hand.
  import { fmtChange, fmtDay, fmtSec, fmtAgo, spanDays } from "./cats.js";
  import { dayToLocalTime } from "./api.js";

  let { summary, food = null, feederNames = [], rangeStartMs = null } = $props();

  const DAY = 86400000;

  // Cups per day over the range, averaged over calendar days (like visits), and
  // what went out in the last 24 hours.
  const eating = $derived.by(() => {
    if (!feederNames.length) return null;
    const daily = food?.daily ?? [];
    const total = daily.reduce((a, d) => a + d.cups, 0);
    const days = spanDays(daily.length ? dayToLocalTime(daily[0].date) : null, rangeStartMs);
    const since = Date.now() - DAY;
    const last24 = (food?.feedings ?? [])
      .filter((f) => new Date(f.timestamp).getTime() >= since)
      .reduce((a, f) => a + (f.amount_cups ?? 0), 0);
    return { perDay: days ? total / days : null, last24 };
  });

  const cards = $derived.by(() => {
    const s = summary;
    const out = [
      {
        label: "Weight",
        value: s.latest ? s.latest.lbs.toFixed(2) : "—",
        unit: s.latest ? " lbs" : "",
        delta: s.change
          ? {
              cls: s.change.lbs > 0 ? "up" : s.change.lbs < 0 ? "down" : "flat",
              text: `${fmtChange(s.change.lbs)} since ${fmtDay(s.change.sinceMs)}`,
            }
          : s.latest
            ? { cls: "flat", text: `weighed ${fmtAgo(s.latest.ms)}` }
            : { cls: "flat", text: "no readings in range" },
      },
      {
        label: "Bathroom visits",
        value: s.perDay != null ? s.perDay.toFixed(1) : "—",
        unit: s.perDay != null ? " / day" : "",
        delta: {
          cls: "flat",
          text: s.visits
            ? [`last ${fmtAgo(s.lastVisitMs)}`, s.medianSec != null && `${fmtSec(s.medianSec)} in box`]
                .filter(Boolean)
                .join(" · ")
            : "none in range",
        },
      },
    ];
    if (eating) {
      out.push({
        label: "Food",
        value: eating.perDay != null ? eating.perDay.toFixed(2) : "—",
        unit: " cups / day",
        delta: { cls: "flat", text: `${eating.last24.toFixed(2)} cups in last 24h · ${feederNames.join(", ")}` },
      });
    } else {
      out.push({
        label: "Food",
        value: "By hand",
        delta: { cls: "flat", text: "no feeder assigned" },
      });
    }
    return out;
  });
</script>

<section class="cards">
  {#each cards as c}
    <div class="card">
      <div class="label">{c.label}</div>
      <div class="value">{c.value}{#if c.unit}<small>{c.unit}</small>{/if}</div>
      {#if c.delta}
        <div class="delta {c.delta.cls}">{c.delta.text}</div>
      {/if}
    </div>
  {/each}
</section>
