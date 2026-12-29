// The Find and Compare pages. Both keep the choice in the address, so it can be shared.
const asked = new URLSearchParams(location.search);
const remember = (parameters) => {
  const query = String(parameters).replaceAll("%2C", ",");
  history.replaceState(null, "", query ? `?${query}` : location.pathname);
};
const list = (name) => (asked.get(name) ?? "").split(",").filter(Boolean);

const needs = document.getElementById("needs");
if (needs) {
  const body = document.querySelector("#found tbody");
  const boxes = [...needs.querySelectorAll("[name=need]")];
  const picks = [...needs.querySelectorAll("[name=pick]")];
  const link = document.getElementById("compare");
  const words = { partial: "Partly", paid: "Paid", unknown: "Not known" };
  const systems = [...body.rows].map((row) => ({
    row,
    answers: Object.fromEntries(row.dataset.answers.trim().split(" ").map((answer) => answer.split(":"))),
  }));

  const apply = () => {
    const wanted = boxes.filter((box) => box.checked);
    const [mode, open] = [needs.elements.mode.value, needs.elements.open.value];
    const [sure, unsure] = [[], []];
    for (const { row, answers } of systems) {
      const doubts = { partial: [], paid: [], unknown: [] };
      for (const box of wanted) doubts[answers[box.value]]?.push(box.nextElementSibling.textContent);
      const text = Object.entries(doubts).filter(([, names]) => names.length);
      row.hidden =
        wanted.some((box) => answers[box.value] === "no") ||
        (mode && !row.dataset.mode.split(" ").includes(mode)) ||
        (open && row.dataset.open !== open);
      row.querySelector(".doubts").textContent = text
        .map(([answer, names]) => `${words[answer]}: ${names.join(", ")}`)
        .join(". ");
      if (!row.hidden) (text.length ? unsure : sure).push(row);
    }
    body.append(...sure, ...unsure);
    const count = sure.length + unsure.length;
    needs.querySelector("output").textContent = !wanted.length
      ? `${count} of ${systems.length} systems`
      : !count
        ? "No system fits. Untick something."
        : `${sure.length} of ${systems.length} systems have it all` +
          (unsure.length ? `, ${unsure.length} may fit` : "");

    const picked = picks.filter((box) => box.checked && !box.closest("tr").hidden);
    for (const box of picks) box.disabled = picked.length >= 3 && !box.checked;
    link.hidden = picked.length < 2;
    link.href = `compare.html?systems=${picked.map((box) => box.value).join(",")}`;

    const state = new URLSearchParams();
    if (wanted.length) state.set("needs", wanted.map((box) => box.value).join(","));
    if (mode) state.set("mode", mode);
    if (open) state.set("open", open);
    remember(state);
  };

  for (const box of boxes) box.checked = list("needs").includes(box.value);
  for (const name of ["mode", "open"]) needs.elements[name].value = asked.get(name) ?? "";
  if (matchMedia("(max-width: 45rem)").matches) {
    for (const group of needs.querySelectorAll("details")) {
      group.open = Boolean(group.querySelector(":checked"));
    }
  }
  needs.addEventListener("input", apply);
  needs.addEventListener("submit", (event) => event.preventDefault());
  needs.addEventListener("reset", () => setTimeout(apply));
  apply();
}

const choice = document.getElementById("choice");
if (choice) {
  const table = document.querySelector(".compare");
  const heads = [...table.tHead.rows[0].cells].slice(1);
  const selects = [...choice.querySelectorAll("select")];

  const apply = () => {
    const chosen = selects.map((select) => select.value).filter(Boolean);
    const columns = heads.flatMap((head, i) => (chosen.includes(head.dataset.system) ? [i + 1] : []));
    for (const select of selects) {
      for (const option of select.options) {
        option.disabled = option.value !== select.value && chosen.includes(option.value);
      }
    }
    for (const row of table.rows) {
      if (row.className === "part") continue;
      [...row.cells].forEach((cell, i) => (cell.hidden = i > 0 && !columns.includes(i)));
      if (row.parentElement === table.tHead) continue;
      const answers = columns.map((i) => (row.cells[i].querySelector(".value") ?? row.cells[i]).textContent.trim());
      row.hidden = choice.elements.differences.checked && columns.length > 1 && new Set(answers).size < 2;
    }
    for (const part of table.tBodies) part.hidden = [...part.rows].slice(1).every((row) => row.hidden);
    document.getElementById("compared").hidden = !columns.length;
    const kinds = new Set(columns.map((i) => heads[i - 1].dataset.kind).filter(Boolean));
    document.getElementById("kinds").hidden = kinds.size < 2;
    document.getElementById("nothing").hidden = columns.length > 0;
    document.getElementById("example").hidden = !example;
    if (!example) remember(new URLSearchParams(chosen.length ? { systems: chosen.join(",") } : {}));
    dispatchEvent(new Event("resize"));
  };

  const known = heads.map((head) => head.dataset.system);
  const wanted = [...new Set(list("systems"))].filter((id) => known.includes(id));
  let example = !wanted.length;
  const shown = example ? known.slice(0, 2) : wanted;
  selects.forEach((select, i) => (select.value = shown[i] ?? ""));
  choice.hidden = false;
  choice.addEventListener("input", () => {
    example = false;
    apply();
  });
  choice.addEventListener("submit", (event) => event.preventDefault());
  apply();
}
