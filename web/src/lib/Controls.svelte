<script>
  // Cat + range pickers. With several cats the cat picker is a segmented
  // control ("All cats" = the household overview), each cat tagged with its
  // chart colour so the swatch you click is the line you'll see.
  import { catVar } from "./cats.js";

  let { pets, petId = $bindable(), range = $bindable() } = $props();
</script>

<section class="controls">
  {#if pets.length > 1}
    <div class="ctl">
      <span id="cat-label">Cat</span>
      <div class="seg" role="radiogroup" aria-labelledby="cat-label">
        <button role="radio" aria-checked={!petId} class:on={!petId} onclick={() => (petId = "")}>
          All cats
        </button>
        {#each pets as p (p.id)}
          <button
            role="radio"
            aria-checked={petId === p.id}
            class:on={petId === p.id}
            onclick={() => (petId = p.id)}
          >
            <span class="cat-dot" style="--dot: {catVar(pets, p.id)}"></span>
            {p.name || p.id}
          </button>
        {/each}
      </div>
    </div>
  {/if}
  <label class="ctl">
    <span>Range</span>
    <select bind:value={range}>
      <option value="30">Last 30 days</option>
      <option value="90">Last 90 days</option>
      <option value="180">Last 6 months</option>
      <option value="365">Last year</option>
      <option value="all">All time</option>
    </select>
  </label>
</section>
