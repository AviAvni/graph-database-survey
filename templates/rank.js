// The ranking that a reader makes. The points of each system come with the page, and this adds them
// up. The choice is kept in the address, so it can be shared.
(() => {
  const rank = (points, weights) => {
    const chosen = Object.entries(weights).filter(([, weight]) => weight > 0);
    const all = chosen.reduce((sum, [, weight]) => sum + weight, 0);
    const found = Object.entries(points).map(([id, own]) => {
      let sure = 0;
      let open = 0;
      for (const [criterion, weight] of chosen) {
        const [value] = own[criterion];
        if (value === null) open += weight * 100;
        else sure += weight * value;
      }
      return { id, score: all ? sure / all : 0, most: all ? (sure + open) / all : 0 };
    });
    // Equal points share a place. What could still be reached does not count.
    found.sort((a, b) => b.score - a.score || a.id.localeCompare(b.id, "en"));
    for (const item of found) item.place = 1 + found.filter((other) => Math.round(other.score) > Math.round(item.score)).length;
    return found;
  };
  globalThis.ranking = { rank };
  if (!globalThis.document) return;

  const form = document.getElementById("ranking");
  const points = JSON.parse(document.getElementById("points").textContent);
  const table = document.getElementById("ranks");
  const rows = new Map([...table.tBodies[0].rows].map((row) => [row.dataset.system, row]));
  const names = new Map([...form.querySelectorAll("fieldset")].map((field) => [field.elements[0].name, field.querySelector("legend").textContent]));
  const words = ["", "Nice to have", "Important", "Very important"];
  const best = document.getElementById("best");

  const why = (row, weights) => {
    const lines = Object.entries(weights).sort(([, a], [, b]) => b - a);
    row.querySelector("tbody").replaceChildren(
      ...lines.map(([id, weight]) => {
        const line = document.createElement("tr");
        const [value, text] = points[row.dataset.system][id];
        for (const told of [names.get(id), text, value === null ? "Up to 100" : String(value), words[weight]]) {
          line.insertCell().textContent = told;
        }
        return line;
      }),
    );
  };

  const apply = (keep = true) => {
    const mode = form.elements.mode.value;
    const weights = {};
    for (const id of names.keys()) {
      const weight = Number(form.elements[id].value);
      if (weight) weights[id] = weight;
    }
    for (const group of form.querySelectorAll(".wants details")) {
      const count = [...group.querySelectorAll("fieldset")].filter((field) => weights[field.elements[0].name]).length;
      group.querySelector(".chosen-count").textContent = count ? `${count} chosen` : "";
    }
    const count = Object.keys(weights).length;
    const taking = Object.fromEntries(Object.entries(points).filter(([id]) => !mode || rows.get(id).dataset.mode.split(" ").includes(mode)));
    const found = rank(taking, weights);
    for (const row of rows.values()) row.hidden = true;
    for (const { id, score, most, place } of found) {
      const row = rows.get(id);
      row.hidden = false;
      row.querySelector(".place").textContent = place;
      row.querySelector(".total b").style.width = `${score}%`;
      row.querySelector(".total i").style.width = `${most - score}%`;
      const [low, high] = [Math.round(score), Math.round(most)];
      row.querySelector(".points").textContent = low === high ? low : `${low}, at most ${high}`;
      why(row, weights);
      table.tBodies[0].append(row);
    }
    table.hidden = !count;
    form.querySelector(".to-ranks").hidden = !count;
    form.querySelector(".empty").hidden = count > 0;
    form.querySelector(".legend-note").hidden = !count;
    form.querySelector("output").textContent = count ? `${found.length} systems, by ${count} ${count === 1 ? "thing" : "things"} that matter${count === 1 ? "s" : ""} to you` : "Nothing chosen yet";
    best.hidden = !count || found.length < 2;
    best.href = `compare.html?systems=${found.slice(0, 3).map((item) => item.id).join(",")}`;
    if (!keep) return;
    const state = new URLSearchParams();
    if (count) state.set("matters", Object.entries(weights).map(([id, weight]) => `${id}:${weight}`).join(","));
    if (mode) state.set("mode", mode);
    const query = String(state).replaceAll("%2C", ",").replaceAll("%3A", ":");
    history.replaceState(null, "", query ? `?${query}` : location.pathname);
  };

  const asked = new URLSearchParams(location.search);
  for (const part of (asked.get("matters") ?? "").split(",")) {
    const [id, weight] = part.split(":");
    if (names.has(id) && ["1", "2", "3"].includes(weight)) form.elements[id].value = weight;
  }
  if (["embedded", "server", "extension"].includes(asked.get("mode"))) form.elements.mode.value = asked.get("mode");
  const small = matchMedia("(max-width: 45rem)").matches;
  for (const group of form.querySelectorAll(".wants details")) {
    const used = [...group.querySelectorAll("fieldset")].some((field) => form.elements[field.elements[0].name].value !== "0");
    if (small || used) group.open = used;
  }
  form.hidden = false;
  form.addEventListener("change", () => apply());
  form.addEventListener("submit", (event) => event.preventDefault());
  form.addEventListener("reset", () => setTimeout(apply));
  apply(false);
})();
