<script>
  // "All cats": one card per cat, side by side, so the household reads at a
  // glance and no figure blends two cats. Clicking a card opens that cat.
  import { catVar, catSummary, feedersFor, fmtChange, fmtDay, fmtSec, fmtAgo } from "./cats.js";

  let { pets, weights, samples = [], feeders = [], rangeStartMs = null, onPick } = $props();

  const seen = (p) => (p.first_seen ? new Date(p.first_seen).getTime() : null);

  const rows = $derived(
    pets.map((p) => ({
      pet: p,
      s: catSummary({ petId: p.id, weights, samples, rangeStartMs, firstSeenMs: seen(p) }),
      // No feeder rows (not loaded / failed) is unknown, not "by hand".
      feeders: feeders.length ? feedersFor(feeders, p.id).map((f) => f.name || "Feeder") : null,
    }))
  );
</script>

<section class="cat-cards">
  {#each rows as { pet, s, feeders: fed } (pet.id)}
    <button class="card cat-card" style="--dot: {catVar(pets, pet.id)}" onclick={() => onPick?.(pet.id)}>
      <div class="cat-card-head">
        <span class="cat-dot"></span>
        <span class="cat-card-name">{pet.name || pet.id}</span>
        <span class="cat-card-go" aria-hidden="true">›</span>
      </div>
      <div class="value">
        {s.latest ? s.latest.lbs.toFixed(2) : "—"}{#if s.latest}<small> lbs</small>{/if}
      </div>
      {#if s.change}
        <div class="delta {s.change.lbs > 0 ? 'up' : s.change.lbs < 0 ? 'down' : 'flat'}">
          {fmtChange(s.change.lbs)} since {fmtDay(s.change.sinceMs)}
        </div>
      {:else if s.latest}
        <div class="delta flat">weighed {fmtAgo(s.latest.ms)}</div>
      {/if}
      <dl class="cat-facts">
        <div>
          <dt>Visits</dt>
          <dd>
            {#if s.perDay != null}{s.perDay.toFixed(1)}/day{:else}—{/if}
            {#if s.medianSec != null}<span class="muted"> · {fmtSec(s.medianSec)}</span>{/if}
          </dd>
        </div>
        <div>
          <dt>Last visit</dt>
          <dd>{s.lastVisitMs ? fmtAgo(s.lastVisitMs) : "—"}</dd>
        </div>
        <div>
          <dt>Fed by</dt>
          <dd>{fed == null ? "—" : fed.length ? fed.join(", ") : "hand"}</dd>
        </div>
      </dl>
    </button>
  {/each}
</section>
