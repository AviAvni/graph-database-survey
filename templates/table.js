// Sorting and filtering. Without JavaScript the tables still show everything.
const value = (row, column) => {
  const cell = row.cells[column];
  return cell.dataset.sort ?? cell.textContent.trim();
};

for (const table of document.querySelectorAll("table")) {
  const body = table.tBodies[0];
  for (const button of table.querySelectorAll("thead button")) {
    button.addEventListener("click", () => {
      const head = button.closest("th");
      const opposite = { ascending: "descending", descending: "ascending" };
      const order = opposite[head.getAttribute("aria-sort")] ?? button.dataset.first;
      table.querySelector("th[aria-sort]")?.removeAttribute("aria-sort");
      head.setAttribute("aria-sort", order);
      const sign = order === "ascending" ? 1 : -1;
      const rows = [...body.rows].sort((a, b) => {
        const [x, y] = [value(a, head.cellIndex), value(b, head.cellIndex)];
        const numbers = x !== "" && y !== "" && !isNaN(x) && !isNaN(y);
        return sign * (numbers ? x - y : x.localeCompare(y, "en", { numeric: true }));
      });
      body.append(...rows);
    });
  }
}

for (const form of document.querySelectorAll("[data-filters]")) {
  const tables = form.dataset.filters.split(" ").map((id) => document.getElementById(id));
  const rows = tables.flatMap((table) => [...table.tBodies[0].rows]);
  const name = (row) => row.cells[0].textContent.trim();
  const all = new Set(rows.map(name));
  const apply = () => {
    const { text, mode, open } = Object.fromEntries(new FormData(form));
    const shown = new Set();
    for (const row of rows) {
      const visible =
        row.textContent.toLowerCase().includes(text.trim().toLowerCase()) &&
        (!mode || row.dataset.mode.split(" ").includes(mode)) &&
        (!open || row.dataset.open === open);
      row.hidden = !visible;
      if (visible) shown.add(name(row));
    }
    form.querySelector("output").textContent =
      shown.size === all.size ? "" : `${shown.size} of ${all.size} shown`;
  };
  form.hidden = false;
  form.addEventListener("input", apply);
  form.addEventListener("submit", (event) => event.preventDefault());
  apply();
}

// Pointing at a month shows its numbers in the line above the chart.
for (const chart of document.querySelectorAll(".months")) {
  const reading = chart.previousElementSibling;
  chart.addEventListener("pointerover", (event) => {
    const month = event.target.closest("[data-text]");
    if (month) reading.textContent = month.dataset.text;
  });
  chart.addEventListener("pointerleave", () => {
    reading.textContent = reading.dataset.rest;
  });
}

// A table that fits needs no box to scroll in, and then its headings can stay in view.
const fit = () => {
  for (const box of document.querySelectorAll(".scroll")) {
    box.classList.remove("fits");
    box.classList.toggle("fits", box.scrollWidth <= box.clientWidth);
  }
};
fit();
addEventListener("resize", fit);
