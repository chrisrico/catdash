<script>
  import { fmtLbs, fmtDateTime } from "./api.js";
  import { catName, catVar } from "./cats.js";

  // onToggleInvalid(id, invalid), when given, adds a per-weigh-in action to flag
  // a bad reading (or restore one). Flagged rows stay in the feed, struck through.
  // With several cats, each weigh-in names the cat it's attributed to (pets
  // gives names and colours); other events are the box's own and name none.
  // showRobot adds a column naming the Litter-Robot (accounts with more than one).
  let { activities, onToggleInvalid = null, pets = [], showRobot = false } = $props();
  const showCat = $derived(pets.length > 1);
  const cols = $derived(3 + (onToggleInvalid ? 1 : 0) + (showCat ? 1 : 0) + (showRobot ? 1 : 0));
</script>

<div class="table-wrap">
  <table>
    <thead>
      <tr>
        <th>When</th>
        {#if showRobot}<th>Robot</th>{/if}
        <th>Event</th>
        {#if showCat}<th>Cat</th>{/if}
        <th class="num">Weight</th>
        {#if onToggleInvalid}<th class="num"></th>{/if}
      </tr>
    </thead>
    <tbody>
      {#if !activities.length}
        <tr><td colspan={cols} class="empty">No matching activity</td></tr>
      {:else}
        {#each activities as r}
          <tr class:invalid={r.invalid}>
            <td>{fmtDateTime(r.timestamp)}</td>
            {#if showRobot}<td>{r.robot_name ?? "—"}</td>{/if}
            <td>{r.weight_lbs != null ? r.action.replace(/:.*$/, "") : r.action}</td>
            {#if showCat}
              <td>
                {#if r.weight_lbs != null}
                  <span class="cat-tag" style="--dot: {catVar(pets, r.pet_id)}">
                    <span class="cat-dot"></span>{catName(pets, r.pet_id)}
                  </span>
                {/if}
              </td>
            {/if}
            <td class="num">
              {#if r.weight_lbs != null}
                <span class="pill weight" class:invalid={r.invalid}>{fmtLbs(r.weight_lbs)}</span>
              {/if}
            </td>
            {#if onToggleInvalid}
              <td class="num">
                {#if r.weight_lbs != null}
                  <button class="link-btn" onclick={() => onToggleInvalid(r.id, !r.invalid)}>
                    {r.invalid ? "Restore" : "Mark invalid"}
                  </button>
                {/if}
              </td>
            {/if}
          </tr>
        {/each}
      {/if}
    </tbody>
  </table>
</div>
