// The maps of the code. Every file is a tile as large as its share of the lines, inside its folders.
// layout() and the other functions above "The page" only calculate, so tests can run them.
const SHADES = {
  length: { steps: [100, 200, 400, 800], of: (n) => n.lines / n.files, unit: "lines per file" },
  comments: { steps: [5, 10, 20, 30], of: (n) => (100 * n.comments) / (n.lines + n.comments), unit: "% comments" },
  branches: { steps: [5, 10, 15, 25], of: (n) => (100 * n.branches) / n.lines, unit: "branches in 100 lines" },
  commits: { steps: [1, 3, 6, 12], of: (n) => n.commits / n.files, unit: "commits per file in 90 days" },
};
const HEADER = 20; // the height of a folder's name, the same as in style.css
const shadeOf = (node, by) => SHADES[by].steps.filter((step) => SHADES[by].of(node) >= step).length;

// Turns the packed files into folders with totals. A folder with only one folder in it is joined to it.
const unpack = (map) => {
  const open = (item, path) => {
    const [name, ...rest] = item;
    const here = path ? `${path}/${name}` : name;
    if (!Array.isArray(rest[0])) {
      const [language, lines, comments, branches, commits] = rest;
      return { name, path: here, lines, comments, branches, commits, files: 1, languages: new Map([[language, lines]]) };
    }
    return total(name, here, rest[0].map((each) => open(each, here)));
  };
  const total = (name, path, inside) => {
    if (inside.length === 1 && inside[0].inside && path) return { ...inside[0], name: `${name}/${inside[0].name}` };
    const node = { name, path, inside, languages: new Map() };
    for (const key of ["lines", "comments", "branches", "commits", "files"]) {
      node[key] = inside.reduce((sum, each) => sum + each[key], 0);
    }
    for (const each of inside) {
      for (const [language, lines] of each.languages) {
        node.languages.set(language, (node.languages.get(language) ?? 0) + lines);
      }
    }
    inside.sort((a, b) => b.lines - a.lines);
    return node;
  };
  return total(map.name, "", map.files.map((each) => open(each, "")));
};

// Rectangles as large as the sizes and as square as possible, for sizes that start with the largest.
const squares = (sizes, x, y, w, h) => {
  const scale = (w * h) / sizes.reduce((a, b) => a + b, 0);
  const found = [];
  let at = 0;
  while (at < sizes.length) {
    const side = Math.min(w, h);
    let [sum, worst, end] = [0, Infinity, at];
    while (end < sizes.length) {
      const next = sum + sizes[end] * scale;
      const thick = next / side;
      const ratio = Math.max((thick * side) / next, (sizes[at] * scale) / thick ** 2, thick ** 2 / (sizes[end] * scale));
      if (ratio > worst) break;
      [sum, worst, end] = [next, ratio, end + 1];
    }
    const thick = sum / side;
    let along = 0;
    for (; at < end; at++) {
      const length = (sizes[at] * scale) / thick;
      found.push(w >= h ? [x, y + along, thick, length] : [x + along, y, length, thick]);
      along += length;
    }
    if (w >= h) [x, w] = [x + thick, w - thick];
    else [y, h] = [y + thick, h - thick];
  }
  return found;
};

// The tiles of a folder. What would be too small to see is drawn together.
const layout = (folder, x, y, w, h) => {
  const least = (110 * folder.lines) / (w * h);
  let shown = folder.inside.filter((each) => each.lines >= least);
  const small = folder.inside.slice(shown.length);
  if (small.length === 1) shown = folder.inside;
  else if (small.length) {
    const rest = { path: folder.path, rest: small.length, languages: new Map() };
    rest.name = `${small.length} smaller`;
    for (const key of ["lines", "comments", "branches", "commits", "files"]) {
      rest[key] = small.reduce((sum, each) => sum + each[key], 0);
    }
    shown = [...shown, rest].sort((a, b) => b.lines - a.lines);
  }
  if (!shown.length) return [];
  const places = squares(shown.map((each) => each.lines), x, y, w, h);
  return shown.map((node, i) => {
    const [left, top, width, height] = places[i];
    const opened = node.inside && width > 84 && height > 52;
    const inside = opened ? layout(node, left + 1, top + HEADER, width - 2, height - HEADER - 1) : null;
    return { node, left, top, width, height, inside };
  });
};

// The page
const number = new Intl.NumberFormat("en", { maximumFractionDigits: 0 });
const short = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });
const plural = (count, noun) => `${number.format(count)} ${noun}${count === 1 ? "" : "s"}`;
const make = (tag, properties = {}, ...children) => {
  const element = Object.assign(document.createElement(tag), properties);
  element.append(...children);
  return element;
};
const loaded = {};
const load = (id, base) =>
  (loaded[id] ??= new Promise((done, failed) => {
    const script = make("script", { src: `${base}code/${id}.js` });
    script.onload = () => done(unpack(codeMaps[id]));
    script.onerror = () => failed(new Error(id));
    document.head.append(script);
  }));

class CodeMap {
  constructor(figure, id, top) {
    Object.assign(this, { figure, top, id, known: codeMaps[id], at: top, by: "length", scale: 1 });
    this.trail = figure.querySelector(".trail");
    this.area = figure.querySelector(".map");
    const from = (event) => event.target.closest("[data-tile]");
    this.area.addEventListener("pointermove", (event) => {
      if (from(event)) this.say(from(event), event.clientX, event.clientY);
      else hint.hidden = true;
    });
    this.area.addEventListener("pointerleave", () => (hint.hidden = true));
    this.area.addEventListener("focusin", (event) => {
      const { left, bottom } = event.target.getBoundingClientRect();
      if (event.target.matches(":focus-visible")) this.say(from(event), left, bottom - 14);
    });
    this.area.addEventListener("focusout", () => (hint.hidden = true));
    this.area.addEventListener("click", (event) => {
      const tile = event.target.closest("button[data-tile]");
      if (tile) this.go(this.tiles[tile.dataset.tile]);
    });
  }

  address(node) {
    const kind = node.inside || node.rest ? "tree" : "blob";
    const path = node.path.split("/").map(encodeURIComponent).join("/");
    return `https://github.com/${this.known.repo}/${kind}/${this.known.commit}/${path}`;
  }

  go(node) {
    this.at = node;
    hint.hidden = true;
    this.draw();
    (this.trail.querySelector("[aria-current]") ?? this.area.firstElementChild).focus({ preventScroll: true });
  }

  // The folders from the top down to the one that fills the map.
  chain() {
    const found = [this.top];
    while (found.at(-1) !== this.at) {
      const next = found.at(-1).inside.find((each) => each === this.at || this.at.path.startsWith(`${each.path}/`));
      if (!next) break;
      found.push(next);
    }
    return found;
  }

  draw() {
    const chain = this.chain();
    this.trail.replaceChildren(
      ...(chain.length > 1 ? chain : []).flatMap((node, i) => {
        if (i === chain.length - 1) return [make("b", { textContent: node.name, tabIndex: -1, ariaCurrent: "true" })];
        const back = make("button", { type: "button", textContent: node.name });
        back.onclick = () => this.go(node);
        return [back, " / "];
      }),
      make("span", { textContent: `${plural(this.at.lines, "line")} in ${plural(this.at.files, "file")}` }),
      make("a", { href: this.address(this.at), textContent: "Open on GitHub" }),
    );
    this.tiles = [];
    // A map on a shared scale gets smaller, but not one that was opened to see more.
    const factor = this.at === this.top ? Math.sqrt(this.scale) : 1;
    const [w, h] = [this.area.clientWidth * factor, this.area.clientHeight * factor];
    this.area.replaceChildren(...this.elements(layout(this.at, 0, 0, w, h)));
  }

  elements(tiles) {
    return tiles.flatMap(({ node, left, top, width, height, inside }) => {
      const place = `left:${left}px;top:${top}px;width:${width}px;height:${height}px`;
      const own = this.tiles.push(node) - 1;
      const tile = node.inside
        ? make("button", { type: "button" })
        : node.rest
          ? make("span")
          : make("a", { href: this.address(node) });
      tile.dataset.tile = own;
      tile.style = place;
      tile.className = `tile ${inside ? "group" : `shade${shadeOf(node, this.by)}`}${node.inside ? " folder" : ""}`;
      tile.ariaLabel = `${node.name}, ${plural(node.lines, "line")}`;
      if (width > 34 && height > 17) {
        tile.classList.add("told");
        tile.append(make("b", { textContent: node.name }));
        if (inside || height > 34) tile.append(make("span", { textContent: short.format(node.lines) }));
      }
      return [tile, ...(inside ? this.elements(inside) : [])];
    });
  }

  say(tile, x, y) {
    const node = this.tiles[tile.dataset.tile];
    const languages = [...node.languages].sort((a, b) => b[1] - a[1]).slice(0, 4);
    const lines = [
      node.rest ? `${node.path || node.name}: ${node.rest} smaller files and folders` : node.path,
      `${plural(node.lines, "line")}, ${((100 * node.lines) / this.top.lines).toFixed(1)}% of ${this.known.name}`,
      node.files > 1 ? `${plural(node.files, "file")}, ${number.format(node.lines / node.files)} lines per file` : "",
      `${SHADES.comments.of(node).toFixed(0)}% comments, ${SHADES.branches.of(node).toFixed(1)} branches in 100 lines`,
      node.files > 1
        ? `${SHADES.commits.of(node).toFixed(1)} commits per file in 90 days`
        : `${plural(node.commits, "commit")} in 90 days`,
      languages.map(([id, count]) => `${this.known.languages[id]} ${Math.max(1, Math.round((100 * count) / node.lines))}%`).join(", "),
    ];
    hint.replaceChildren(...lines.filter(Boolean).map((text, i) => make(i ? "span" : "b", { textContent: text })));
    hint.hidden = false;
    const { width, height } = hint.getBoundingClientRect();
    hint.style.left = `${Math.max(8, Math.min(x + 14, document.documentElement.clientWidth - width - 8))}px`;
    hint.style.top = `${y + 18 + height > innerHeight ? Math.max(8, y - height - 12) : y + 18}px`;
  }
}

const start = () => {
  const maps = document.getElementById("maps");
  if (!maps) return;
  const { base } = maps.dataset;
  const options = document.getElementById("shading");
  const legend = document.getElementById("shades");
  const asked = new URLSearchParams(location.search);
  const selects = [...options.querySelectorAll("[name=system]")];
  const figures = [...maps.querySelectorAll("figure")];
  const shown = figures.map(() => null);

  const paint = () => {
    const by = options.elements.shade.value;
    const { steps, unit } = SHADES[by];
    const names = [`under ${steps[0]}`, ...steps.slice(1).map((step, i) => `${steps[i]} to ${step}`), `${steps.at(-1)} or more`];
    legend.replaceChildren(
      make("span", { textContent: unit[0] === "%" ? "Comments, in %" : unit[0].toUpperCase() + unit.slice(1) }),
      ...names.map((name, i) => make("span", { className: `shade${i}`, textContent: name })),
    );
    const largest = Math.max(...shown.map((map) => map?.top.lines ?? 0));
    for (const map of shown.filter(Boolean)) {
      map.by = by;
      map.scale = options.elements.scale?.checked ? map.top.lines / largest : 1;
      map.draw();
    }
  };

  const apply = async () => {
    const chosen = selects.length ? selects.map((select) => select.value) : [maps.dataset.system];
    for (const select of selects) {
      for (const option of select.options) {
        option.disabled = option.value !== select.value && chosen.includes(option.value) && option.value !== "";
      }
    }
    await Promise.all(
      figures.map(async (figure, i) => {
        const id = chosen[i];
        figure.hidden = !id;
        if (!id) return (shown[i] = null);
        if (shown[i]?.id === id) return;
        try {
          const top = await load(id, base);
          if (selects.length && selects[i].value !== id) return; // another one was chosen meanwhile
          const fresh = figure.cloneNode(true); // without the listeners of the map before
          figures[i].replaceWith(fresh);
          figures[i] = fresh;
          shown[i] = new CodeMap(fresh, id, top);
          const name = fresh.querySelector("figcaption a");
          if (name) Object.assign(name, { textContent: codeMaps[id].name, href: `systems/${id}.html#map` });
        } catch {
          shown[i] = null;
          figure.querySelector(".trail").textContent = "This map could not be loaded. Reload the page to try again.";
          figure.querySelector(".map").replaceChildren();
        }
      }),
    );
    for (const row of document.querySelectorAll("tr[data-system]")) {
      row.classList.toggle("chosen", chosen.includes(row.dataset.system));
    }
    paint();
  };

  const remember = () => {
    const state = new URLSearchParams();
    const chosen = selects.map((select) => select.value).filter(Boolean);
    if (chosen.length) state.set("systems", chosen.join(","));
    if (options.elements.shade.value !== "length") state.set("shade", options.elements.shade.value);
    if (options.elements.scale && !options.elements.scale.checked) state.set("scale", "own");
    const query = String(state).replaceAll("%2C", ",");
    history.replaceState(null, "", (query ? `?${query}` : location.pathname) + location.hash);
  };

  if (asked.get("shade") in SHADES) options.elements.shade.value = asked.get("shade");
  if (options.elements.scale) options.elements.scale.checked = asked.get("scale") !== "own";
  if (selects.length) {
    const known = [...selects[0].options].map((option) => option.value).filter(Boolean);
    const wanted = [...new Set((asked.get("systems") ?? "").split(","))].filter((id) => known.includes(id));
    if (wanted.length === 1) wanted.push(known.find((id) => id !== wanted[0]));
    const first = wanted.length ? wanted : maps.dataset.example.split(" ");
    selects.forEach((select, i) => (select.value = first[i] ?? ""));
  }
  options.hidden = maps.hidden = legend.hidden = false;
  options.addEventListener("input", () => {
    remember();
    apply();
  });
  options.addEventListener("submit", (event) => event.preventDefault());
  let width = innerWidth;
  addEventListener("resize", () => {
    if (innerWidth !== width) paint(); // phones also send this when the address bar moves
    width = innerWidth;
  });
  addEventListener("scroll", () => (hint.hidden = true), { passive: true });
  apply();
};

const hint = globalThis.document?.querySelector(".hint");
if (globalThis.document) start();
else globalThis.testing = { layout, shadeOf, squares, unpack };
