<script>
  // "All cats" weight: one trend line per cat (median per bucket) on a single
  // lbs axis, each in its cat colour and labelled at its end. Outliers are
  // rejected per cat — pooling them would throw out the lighter cat's readings
  // as "outliers" of the heavier one's. Clicking a bucket lists its weigh-ins
  // with whose they were, and lets a bad one be marked invalid.
  import Chart from "./Chart.svelte";
  import Modal from "./Modal.svelte";
  import { bucketUnit, bucketBy, bucketStartMs, nearestBucketMs, fmtBucket, fmtLbs, fmtDateTime, median } from "./api.js";
  import { palette, baseOption, timeAxis, valueAxis } from "./echarts.js";
  import { themeState } from "./theme.svelte.js";
  import { catColor, catName, catVar, trendPoints } from "./cats.js";

  let { pets, weights, onToggleInvalid = null } = $props();

  const DAY = 86400000;

  const perCat = $derived(
    pets.map((p) => ({ pet: p, pts: trendPoints(weights?.raw, p.id) })).filter((x) => x.pts.length)
  );
  const allMs = $derived(perCat.flatMap((x) => [x.pts[0][0], x.pts.at(-1)[0]]));
  const unit = $derived(
    allMs.length ? bucketUnit((Math.max(...allMs) - Math.min(...allMs)) / DAY) : "day"
  );

  let clickedMs = $state(null);
  const bucketMs = $derived(clickedMs == null ? null : nearestBucketMs(clickedMs, unit));
  const detail = $derived.by(() => {
    if (bucketMs == null) return null;
    return (weights?.raw ?? [])
      .map((r) => ({ ...r, ms: new Date(r.timestamp).getTime() }))
      .filter((r) => bucketStartMs(r.ms, unit) === bucketMs)
      .sort((a, b) => a.ms - b.ms);
  });

  const option = $derived.by(() => {
    const c = palette(themeState.resolved);
    const base = baseOption(c);
    return {
      ...base,
      // Room on the right for the end-of-line cat names.
      grid: { ...base.grid, right: 84, top: 24 },
      legend: { show: false }, // every line carries its name at its end
      tooltip: {
        ...base.tooltip,
        formatter: (ps) => {
          const arr = Array.isArray(ps) ? ps : [ps];
          if (!arr.length) return "";
          const head = fmtBucket(bucketStartMs(arr[0].axisValue, unit), unit);
          return (
            head +
            "<br/>" +
            arr.map((p) => `${p.marker} ${p.seriesName}: <b>${fmtLbs(p.value[1])}</b>`).join("<br/>")
          );
        },
      },
      xAxis: timeAxis(c),
      yAxis: {
        ...valueAxis(c),
        scale: true,
        axisLabel: { ...valueAxis(c).axisLabel, formatter: "{value} lb" },
      },
      series: perCat.map(({ pet, pts }) => {
        const color = catColor(c, pets, pet.id);
        return {
          name: pet.name || pet.id,
          type: "line",
          data: bucketBy(pts, unit, median),
          smooth: 0.25,
          symbolSize: 5,
          showSymbol: unit !== "day",
          itemStyle: { color },
          lineStyle: { color, width: 2 },
          endLabel: { show: true, formatter: "{a}", color: c.text, fontWeight: 600 },
        };
      }),
    };
  });
</script>

{#if perCat.length}
  <Chart {option} onBucketClick={(ms) => (clickedMs = ms)} />
{:else}
  <div class="empty">No weigh-ins in this range.</div>
{/if}

{#if detail}
  <Modal title={fmtBucket(bucketMs, unit)} onClose={() => (clickedMs = null)}>
    {#if !detail.length}
      <div class="empty">No weigh-ins in this period.</div>
    {:else}
      <p class="modal-sub">Weigh-ins ({detail.length})</p>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>When</th>
              <th>Cat</th>
              <th class="num">Weight</th>
              {#if onToggleInvalid}<th class="num"></th>{/if}
            </tr>
          </thead>
          <tbody>
            {#each detail as w (w.id)}
              <tr class:invalid={w.invalid}>
                <td>{fmtDateTime(w.ms)}</td>
                <td>
                  <span class="cat-tag" style="--dot: {catVar(pets, w.pet_id)}">
                    <span class="cat-dot"></span>{catName(pets, w.pet_id)}
                  </span>
                </td>
                <td class="num"><span class="pill weight" class:invalid={w.invalid}>{fmtLbs(w.weight_lbs)}</span></td>
                {#if onToggleInvalid}
                  <td class="num">
                    <button class="link-btn" onclick={() => onToggleInvalid(w.id, !w.invalid)}>
                      {w.invalid ? "Restore" : "Mark invalid"}
                    </button>
                  </td>
                {/if}
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </Modal>
{/if}
