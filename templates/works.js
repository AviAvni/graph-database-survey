// Animated pictures of how a system stores, answers, shares and saves.
// A picture is a function that fills a Stage. It uses the example below, so that systems can be compared.
// Each person keeps one colour (p0 to p4) in every picture. A relationship has the colours of both its people (k0 to k4).
(() => {
const WIDTH = 480, HEIGHT = 360;
const PEOPLE = [["Ana", 31], ["Ben", 25], ["Cara", 42], ["Dan", 37], ["Eve", 29]];
const KNOWS = [[0, 1], [0, 2], [1, 3], [2, 3], [2, 4]];
const SPOTS = [[88, 62], [42, 168], [134, 168], [56, 278], [138, 278]];
const HOLD = 700, MOVE = 700;
const name = (i) => PEOPLE[i][0];

// Collects what is on the picture at each moment. A thing keeps its id, so that it can move.
// from: the thing it comes out of. lag: 0 to 1, how late it moves within the beat. fade: how visible it is.
class Stage {
  constructor() { this.now = new Map(); this.steps = []; }
  put(id, thing) { this.now.set(id, { ...this.now.get(id), from: undefined, lag: 0, lift: undefined, ...thing }); return this; }
  drop(...ids) { for (const id of ids) this.now.delete(id); return this; }
  dropAll(...starts) { for (const id of [...this.now.keys()]) if (starts.some((start) => id.startsWith(start))) this.now.delete(id); return this; }
  fade(fade, ...starts) { for (const [id, thing] of this.now) if (starts.some((start) => id.startsWith(start))) this.now.set(id, { ...thing, fade }); return this; }
  step() { this.steps.push([]); return this; }
  beat(hold = HOLD, move = MOVE) { this.steps.at(-1).push({ things: new Map(this.now), hold, move }); for (const [id, thing] of this.now) if (thing.from || thing.lag) this.now.set(id, { ...thing, from: undefined, lag: 0 }); return this; }
}
const box = (x, y, w, h, text = "", look = "") => ({ kind: "box", x, y, w, h, text, look, round: 5 });
const disc = (x, y, r, text, look) => ({ ...box(x - r, y - r, 2 * r, 2 * r, text, look), round: r });
const words = (x, y, text, look = "") => ({ kind: "text", x, y, w: 0, h: 0, text, look });
const line = (x, y, x2, y2, look = "") => ({ kind: "line", x, y, w: x2 - x, h: y2 - y, look });
const grid = (x, y, size, rows, columns) => ({ kind: "grid", x, y, w: columns * size, h: rows * size, rows, columns, look: "" });
const mark = (x, y, size, r, c, text = "", look = "") => { const gap = size > 18 ? 2 : 1.5; return { ...box(x + c * size + gap, y + r * size + gap, size - 2 * gap, size - 2 * gap, text, look), round: size > 18 ? 4 : 2.5 }; };

// A place where things live: memory, disk, or the client.
function zone(s, id, x, y, w, h, label, icon) {
  s.put(id, { ...box(x, y, w, h, "", "zone"), round: 10 }).put(`${id}icon`, { kind: "icon", x: x + 12, y: y + 9, w: 16, h: 16, icon, look: "" }).put(`${id}name`, words(x + 34, y + 21.5, label, "label"));
}

// The example graph. An arrow stops at the edge of the circle.
function graph(s) {
  KNOWS.forEach(([a, b], i) => {
    const [x, y] = SPOTS[a], [u, v] = SPOTS[b], far = Math.hypot(u - x, v - y), cut = 27 / far;
    s.put(`arrow${i}`, { ...line(x + (u - x) * cut, y + (v - y) * cut, u - (u - x) * cut, v - (v - y) * cut, "arrow"), lag: 0.4 + i * 0.12 });
  });
  PEOPLE.forEach(([who], i) => s.put(`person${i}`, { ...disc(...SPOTS[i], 23, who, `p${i}`), lag: i * 0.1 }));
}
const middle = (i) => { const [a, b] = KNOWS[i]; return [(SPOTS[a][0] + SPOTS[b][0]) / 2, (SPOTS[a][1] + SPOTS[b][1]) / 2]; };
const calm = (s) => KNOWS.forEach((_, i) => s.put(`arrow${i}`, { look: "arrow" }));

// The query in full, before it becomes a plan.
function query(s, lines) {
  const wide = Math.max(...lines.map((text) => text.length)) * 7.9 + 44, x = 240 - wide / 2, y = 170 - lines.length * 13.5;
  s.put("query", { ...box(x, y - 14, wide, lines.length * 27 + 28, "", "card"), round: 8 });
  lines.forEach((text, i) => s.put(`query${i}`, words(x + 22, y + 19 + i * 27, text, "code")));
  s.beat(1100, 400);
}

// "p0 Ana" is Ana's cell, "k0 Ana, Ben" that of their relationship. It comes from there in the drawing.
function cellOf(cell) {
  const found = /^(p[0-4]|k[0-4]) (.*)$/.exec(cell); if (!found) return { look: "cell tiny", text: cell };
  return { look: `${found[1]} tiny`, text: found[2], from: found[1][0] === "p" ? `person${found[1][1]}` : `arrow${found[1][1]}` };
}

const pictures = {
  // Storing: matrices, with the properties apart.
  matrix(s) {
    const X = 242, Y = 66, S = 25;
    s.step(); graph(s); s.beat(350, 900);
    zone(s, "memory", 184, 10, 286, 340, "Memory", "chip");
    s.put("knows", grid(X, Y, S, 5, 5)).put("knowsname", words(X + 62, Y + 5 * S + 18, "KNOWS", "small mid")).beat(200, 500);
    PEOPLE.forEach((_, i) => {
      s.put(`number${i}`, { ...disc(SPOTS[i][0] + (i % 2 ? -22 : 22), SPOTS[i][1] - 13, 9, `${i}`, "badge"), lag: i * 0.15 });
      s.put(`row${i}`, { ...disc(X - 13, Y + i * S + S / 2, 8.5, `${i}`, `p${i} tiny`), from: `person${i}`, lag: i * 0.2 });
      s.put(`column${i}`, { ...disc(X + i * S + S / 2, Y - 13, 8.5, `${i}`, `p${i} tiny`), from: `person${i}`, lag: i * 0.2 });
    });
    s.beat(HOLD, 1300);
    s.step();
    s.put("down", { ...box(X, Y, S, 5 * S, "", "beam"), round: 3, fade: 0 }).put("across", { ...box(X, Y, 5 * S, S, "", "beam"), round: 3, fade: 0 });
    KNOWS.forEach(([a, b], i) => {
      const [x, y] = middle(i); calm(s);
      s.put(`arrow${i}`, { look: "arrow lit" }).put(`entry${i}`, { ...disc(x, y, 11, `${i}`, `k${i} tiny`), lag: 0.2 });
      s.put("across", { ...box(X, Y + a * S, 5 * S, S, "", "beam"), round: 3, fade: 1 }).put("down", { ...box(X + b * S, Y, S, 5 * S, "", "beam"), round: 3, fade: 1 }).beat(180, 340);
      s.put(`entry${i}`, { ...mark(X, Y, S, a, b, `${i}`, `k${i} tiny`), lift: 18 }).beat(140, 620);
    });
    calm(s); s.drop("down", "across").beat(200, 300);
    s.step();
    s.put("back", grid(386, Y, 15, 5, 5)).put("backname", words(423.5, Y + 93, "Turned round", "small mid"));
    KNOWS.forEach(([a, b], i) => s.put(`back${i}`, { ...mark(386, Y, 15, b, a, "", `k${i}`), from: `entry${i}`, lag: 0.2 + i * 0.15 }));
    s.beat(HOLD, 1500);
    s.step();
    s.put("label", grid(206, 240, 16, 5, 5)).put("labelname", words(246, 338, "Person", "small mid")).beat(100, 350);
    PEOPLE.forEach((_, i) => s.put(`label${i}`, { ...mark(206, 240, 16, i, i, "", `p${i}`), from: `person${i}`, lag: i * 0.2 }));
    s.beat(HOLD, 1300);
    s.step();
    s.put("block", { ...box(304, 236, 156, 88, "", "card"), round: 6 }).put("blockname", words(382, 338, "Properties, a block of 64", "small mid")).beat(100, 350);
    PEOPLE.forEach(([who, age], i) => s.put(`values${i}`, { ...box(308, 240 + i * 16.2, 148, 15, `${who}, ${age}`, `p${i} tiny`), round: 3, from: `person${i}`, lag: i * 0.2 }));
    s.beat(HOLD, 1300);
  },

  // Storing: one record of a fixed size for each node.
  records(s) {
    const X = 214, W = 124, H = 30, top = (i) => 58 + i * 35;
    s.step(); graph(s); s.beat(350, 900);
    zone(s, "disk", 184, 10, 286, 340, "Disk", "disk"); s.beat(100, 400);
    PEOPLE.forEach((_, i) => {
      s.put(`number${i}`, { ...disc(X - 14, top(i) + H / 2, 8.5, `${i}`, `p${i} tiny`), from: `person${i}`, lag: i * 0.2 });
      s.put(`left${i}`, { ...box(X, top(i), W, H, "", "card"), round: 4, lag: 0.1 + i * 0.2 }).put(`right${i}`, { ...box(X + W + 2, top(i), W, H, "", "card"), round: 4, lag: 0.1 + i * 0.2 });
    });
    s.beat(HOLD, 1500);
    s.step();
    s.put("leftname", words(X + W / 2, 50, "Label, properties", "small mid"));
    PEOPLE.forEach(([who, age], i) => s.put(`values${i}`, { ...box(X + 4, top(i) + 4, W - 8, H - 8, `Person ${who}, ${age}`, `p${i}`), round: 3, from: `person${i}`, lag: i * 0.2 }));
    s.beat(HOLD, 1400);
    s.step();
    s.put("rightname", words(X + W + 2 + W / 2, 50, "Relationships", "small mid"));
    const used = [0, 0, 0, 0, 0], at = (who) => X + W + 6 + 39.5 * used[who]++;
    KNOWS.forEach(([a, b], i) => {
      const [x, y] = middle(i); calm(s);
      s.put(`arrow${i}`, { look: "arrow lit" }).put(`out${i}`, { ...box(x - 18, y - 24, 37, 22, `→ ${b}`, `p${b} tiny`), round: 3 }).put(`in${i}`, { ...box(x - 18, y + 1, 37, 22, `← ${a}`, `p${a} tiny`), round: 3 }).beat(160, 340);
      s.put(`out${i}`, { ...box(at(a), top(a) + 4, 37, 22, `→ ${b}`), look: `p${b} tiny`, round: 3, lift: 18 }).put(`in${i}`, { ...box(at(b), top(b) + 4, 37, 22, `← ${a}`), look: `p${a} tiny`, round: 3, lift: 18, lag: 0.3 }).beat(140, 760);
    });
    calm(s); s.beat(100, 250);
    s.step();
    s.put("large", { ...box(196, 250, 132, 92, "", "card"), round: 6 }).put("largename", words(262, 334, "Larger records", "small mid")).beat(150, 400);
    s.put("way", { ...line(230, top(4) + H, 230, 262, "arrow lit"), lag: 0.4 }).put("extra", { ...box(204, 262, 116, 52, "Eve’s long story", "p4"), round: 4, from: "values4" }).put("values4", { text: "Person, see below", look: "p4 pale" }).beat(HOLD, 1000);
    s.step();
    s.put("trees", { ...box(334, 250, 128, 92, "", "card"), round: 6 }).put("treename", words(398, 334, "Relationship tree", "small mid")).beat(150, 400);
    s.put("root", { ...box(382, 258, 32, 15, "", "plain"), round: 3 });
    [0, 1, 2].forEach((i) => s.put(`twig${i}`, { ...line(398, 273, 359 + i * 39, 291, "thin bend"), lag: 0.2 }).put(`many${i}`, { ...box(342 + i * 39, 291, 35, 23, ["5", "90", "700"][i], "p2 tiny"), round: 3, from: "in1", lag: 0.2 + i * 0.25 }));
    s.beat(HOLD, 1300);
  },

  // Asking: batches of rows, multiplied by a matrix.
  batches(s, p) {
    const S = 22, Y = 90, F = 22, K = 190, R = 350, chips = ["Index", "Follow KNOWS", "Follow KNOWS", "Read names"], widths = [66, 116, 116, 94];
    const light = (on) => { let x = 11; chips.forEach((chip, i) => { s.put(`chip${i}`, { ...box(x, 14, widths[i], 28, chip, i === on ? "op on" : "op"), round: 14 }); if (i) s.put(`link${i}`, line(x - 20, 28, x - 4, 28, "arrow")); x += widths[i] + 22; }); };
    const heads = (id, x) => PEOPLE.forEach((_, i) => s.put(`${id}head${i}`, disc(x + i * S + S / 2, Y - 12, 8, name(i)[0], `p${i} tiny`)));
    const table = (columns, rows, from) => {
      s.dropAll("row", "top");
      columns.forEach((column, c) => s.put(`top${c}`, words(70 + c * 100, 256, column, "small mid")));
      rows.forEach((row, r) => row.forEach((person, c) => s.put(`row${r}${c}`, { ...box(24 + c * 100, 264 + r * 27, 92, 23, name(person), `p${person}${c < row.length - 1 ? " pale" : ""}`), round: 4, from: c === row.length - 1 ? from(r) : undefined, lag: r * 0.25 })));
      s.put("tray", { ...box(12, 234, 456, 114, "", "zone"), round: 10 }).put("batchname", words(456, 256, `${rows.length} of up to 1,024 rows`, "small end"));
    };
    s.step(); query(s, p.query);
    light(-1);
    chips.forEach((_, i) => s.put(`chip${i}`, { from: ["query0", "query1", "query1", "query2"][i], lag: i * 0.25 })); s.beat(HOLD, 1200);
    s.step(); light(0); s.dropAll("query");
    s.put("index", { ...box(150, 66, 180, 154, "", "card"), round: 8 }).put("indexname", words(240, 86, "Index on name", "small mid"));
    PEOPLE.forEach(([who], i) => s.put(`found${i}`, { ...box(160, 95 + i * 24, 160, 20, `${who} is ${i}`, `p${i} tiny`), round: 3, lag: i * 0.12 })); s.beat(300, 700);
    [1, 2, 3, 4].forEach((i) => s.put(`found${i}`, { look: `p${i} tiny pale`, fade: 0.7 })); s.put("found0", { look: "p0 tiny hot" }).beat(300, 400);
    table(["a"], [[0]], () => "found0"); s.beat();
    s.step(); light(1); s.dropAll("index", "found");
    s.put("knows", grid(K, Y, S, 5, 5)).put("knowsname", words(K + 55, Y + 5 * S + 17, "KNOWS", "small mid")); heads("knows", K);
    PEOPLE.forEach((_, i) => s.put(`side${i}`, disc(K - 12, Y + i * S + S / 2, 8, name(i)[0], `p${i} tiny`)));
    KNOWS.forEach(([a, b], i) => s.put(`entry${i}`, { ...mark(K, Y, S, a, b, "", `k${i}`), lag: i * 0.1 })); s.beat(350);
    const multiply = (sources, results) => {
      s.dropAll("left", "right", "seed", "hit");
      s.put("left", grid(F, Y, S, sources.length, 5)).put("leftname", words(F + 55, Y + sources.length * S + 17, "Batch", "small mid")); heads("left", F); s.put("times", words(F + 5 * S + 18, Y + 17, "×", "sign mid"));
      sources.forEach((person, r) => s.put(`seed${r}`, { ...mark(F, Y, S, r, person, "", `p${person}`), from: `row${r}${results[0].length - 2}`, lag: r * 0.3 })); s.beat(400, 900);
      sources.forEach((person, r) => {
        KNOWS.forEach(([a], i) => s.put(`entry${i}`, { fade: a === person ? 1 : 0.25 }));
        PEOPLE.forEach((_, i) => s.put(`side${i}`, { fade: i === person ? 1 : 0.35 }));
        s.put("band", { ...box(K - 24, Y + person * S - 1, 5 * S + 27, S + 2, "", `frame f${person}`), round: 6 });
        s.put("beam", line(F + person * S + S / 2, Y + r * S + S / 2, K - 25, Y + person * S + S / 2, `curve f${person}`));
        if (!r) { s.put("right", grid(R, Y, S, sources.length, 5)).put("rightname", words(R + 55, Y + sources.length * S + 17, "New batch", "small mid")); heads("right", R); s.put("equals", words(R - 20, Y + 17, "=", "sign mid")); }
        s.beat(350, 520);
        KNOWS.forEach(([a, b], i) => { if (a === person) s.put(`hit${r}${b}`, { ...mark(R, Y, S, r, b, "", `p${b}`), from: `entry${i}`, lag: b * 0.12 }); }); s.beat(350, 800);
      });
      s.drop("band", "beam").fade(1, "entry", "side");
      table(["a", "b", "c"].slice(0, results[0].length), results, (r) => `hit${results.length === 2 ? 0 : Number(r > 0)}${results[r].at(-1)}`); s.beat(HOLD, 1000);
    };
    multiply([0], [[0, 1], [0, 2]]);
    s.step(); light(2);
    multiply([1, 2], [[0, 1, 3], [0, 2, 3], [0, 2, 4]]);
    s.step(); light(3); s.dropAll("left", "right", "seed", "hit", "knows", "entry", "side", "times", "equals");
    s.put("block", { ...box(24, 60, 192, 160, "", "card"), round: 8 }).put("blockname", words(120, 81, "Properties", "small mid"));
    PEOPLE.forEach(([who, age], i) => s.put(`value${i}`, { ...box(34, 91 + i * 24, 172, 20, `${who}, ${age}`, `p${i} tiny${i > 2 ? "" : " pale"}`), round: 3, fade: i > 2 ? 1 : 0.7, lag: i * 0.1 }));
    zone(s, "client", 300, 60, 168, 160, "Client", "client"); s.beat(400);
    const answer = [3, 3, 4];
    s.put("top3", words(370, 256, "name", "small mid")).drop("batchname"); answer.forEach((person, r) => s.put(`name${r}`, { ...box(324, 264 + r * 27, 92, 23, name(person), `p${person}`), round: 4, from: `value${person}`, lag: r * 0.2 }).put(`row${r}2`, { look: `p${person} pale` })); s.beat(400, 900);
    answer.forEach((person, r) => s.put(`name${r}`, { ...box(314, 98 + r * 37, 140, 30), text: name(person), look: `p${person}` })); s.drop("top3").beat(HOLD, 1000);
  },

  // Storing: tables of any kind. Rows of a table, keys with values, lists and arrays all have this shape.
  // A cell is "p0 text" in the colour of a person, "k0 text" in the colours of a relationship, or plain text.
  tables(s, p) {
    const blocks = new Map(), X = 194, Y = 40, W = 266, H = 302;
    for (const step of p.steps) for (const table of step.show) {
      const block = blocks.get(table.id) ?? { ...table, rows: 0, chars: [] }; blocks.set(table.id, block);
      block.rows += table.rows.length;
      for (const row of [table.head ?? [], ...table.rows]) row.forEach((cell, c) => { block.chars[c] = Math.max(block.chars[c] ?? 0, cellOf(cell).text.length, 2); });
    }
    const lines = []; for (const block of blocks.values()) if (block.beside) lines.at(-1).push(block); else lines.push([block]);
    const tall = (block, unit) => 17 + (block.head ? 13 : 0) + block.rows * unit, sum = (unit) => lines.reduce((all, line) => all + Math.max(...line.map((block) => tall(block, unit))) + 9, -9);
    let unit = 25; while (unit > 16.5 && sum(unit) > H) unit -= 0.5;
    if (sum(unit) > H) throw new Error("too many rows to read");
    let y = Y + 2; for (const line of lines) {
      const chars = line.map((block) => block.chars.reduce((a, b) => a + b + 2, 0)), all = chars.reduce((a, b) => a + b, 0), room = W - 10 * (line.length - 1); let x = X;
      line.forEach((block, i) => { block.x = x; block.y = y; block.w = (room * chars[i]) / all; x += block.w + 10; block.filled = 0; const total = chars[i]; let at = block.x; block.columns = block.chars.map((n) => { const w = (block.w * (n + 2)) / total, column = [at, w]; at += w; return column; }); });
      y += Math.max(...line.map((block) => tall(block, unit))) + 9;
    }
    p.steps.forEach((step, k) => {
      s.step();
      if (!k) { graph(s); s.beat(350, 900); zone(s, "place", 184, 10, 286, 340, p.zone, p.zone === "Memory" ? "chip" : "disk"); s.beat(100, 400); }
      const flying = [];
      for (const { id, rows } of step.show) {
        const block = blocks.get(id), top = block.y + 17 + (block.head ? 13 : 0);
        if (!block.filled) {
          s.put(`${id}name`, words(block.x + 1, block.y + 11, block.name, "small"));
          block.head?.forEach((text, c) => s.put(`${id}head${c}`, words(block.columns[c][0] + 4, block.y + 25, text, "faint")));
        }
        for (const row of rows) {
          const r = block.filled++, at = top + r * unit;
          s.put(`${id}row${r}`, { ...box(block.x, at, block.w, unit - 2, "", "card"), round: 4, lag: Math.min(0.8, r * 0.1) });
          row.forEach((cell, c) => { const { look, text, from } = cellOf(cell); if (!text) return; const [x, w] = block.columns[c]; flying.push([`${id}cell${r}c${c}`, { ...box(x + 2, at + 1.5, w - 4, unit - 5, text, look), round: 3, from }]); });
        }
      }
      s.beat(80, 450);
      flying.forEach(([id, thing], i) => s.put(id, { ...thing, lag: Math.min(1, i / Math.max(8, flying.length)) })); s.beat(HOLD, 1000 + Math.min(1200, flying.length * 70));
    });
  },

  // Asking: a plan that is pulled row by row, or handed batches of rows. Each hop reads rows of the stored data.
  plan(s, p) {
    const ops = [...p.plan].reverse(), n = ops.length, X = 12, W = 138, pitch = Math.min(84, 296 / (n - 1)), at = (i) => 166 + (i - (n - 1) / 2) * pitch, last = n - 1, gap = pitch - 28;
    const spot = (role) => ops.findIndex((op) => op.does === role), rows = p.data.rows, batch = p.style === "batch";
    const D = batch ? 178 : 196, high = Math.min(32, (D - 40) / rows.length), top = (r) => 42 + r * high, width = p.data.widths ?? rows[0].cells.map(() => 1), all = width.reduce((a, b) => a + b, 0);
    const light = (on) => ops.forEach((op, i) => { s.put(`op${i}`, { ...box(X, at(i), W, 28, op.name, i === on ? "op on" : "op"), round: 14 }); if (i) s.put(`link${i}`, line(X + W / 2, at(i) - 3, X + W / 2, at(i - 1) + 31, "arrow")); });
    const stored = () => {
      zone(s, "disk", 174, 10, 296, D, p.data.name, p.data.zone === "Memory" ? "chip" : "disk");
      rows.forEach((row, r) => {
        s.put(`record${r}`, { ...box(182, top(r), 280, high - 4, "", "card"), round: 4 }); let x = 184;
        row.cells.forEach((cell, c) => { const { look, text } = cellOf(cell), w = (276 * width[c]) / all; if (text) s.put(`cell${r}c${c}`, { ...box(x + 1, top(r) + 2, w - 2, high - 8, text, c ? `${look} pale` : look), round: 3, lag: 0.3 }); x += w; });
      });
    };
    const mine = (people) => rows.flatMap((row, r) => (people.includes(row.of) ? [r] : []));
    const read = (people) => {
      s.fade(0.35, "record", "cell").dropAll("frame");
      for (const person of people) { const own = mine([person]); if (!own.length) continue; for (const id of [...s.now.keys()]) if (own.some((r) => id === `record${r}` || id.startsWith(`cell${r}c`))) s.put(id, { fade: 1 }); s.put(`frame${people.indexOf(person)}`, { ...box(180, top(own[0]) - 2, 284, high * own.length, "", `frame f${person}`), round: 6 }); }
    };
    const calm = () => s.dropAll("frame").fade(1, "record", "cell");
    // The place in the stored data that names the person at the other end.
    const target = (from, to) => { for (const r of mine([from])) for (let c = rows[r].cells.length - 1; c > 0; c--) { const { look } = cellOf(rows[r].cells[c]); if (look.startsWith(`p${to}`) || KNOWS.some(([a, b], i) => a === from && b === to && look.startsWith(`k${i}`))) return `cell${r}c${c}`; } return `cell${mine([from])[0]}c0`; };
    const hot = (id, on) => { const thing = s.now.get(id); if (thing) s.put(id, { look: on ? `${thing.look.replace(" pale", "")} hot` : `${thing.look.replace(" hot", "")} pale` }); };
    const first = () => (mine([0]).length ? `cell${mine([0])[0]}c0` : "op" + last);
    const answers = (y) => zone(s, "client", 174, y, 296, 350 - y, "Client", "client");
    const start = () => {
      query(s, p.query); s.dropAll("query"); light(-1);
      ops.forEach((op, i) => s.put(`op${i}`, { from: `query${Math.min(p.query.length - 1, op.does === "find" ? 0 : op.does === "hop1" || op.does === "hop2" ? 1 : p.query.length - 1)}`, lag: ((last - i) * 0.8) / n })); stored();
    };
    if (batch) {
      const cell = (r, c) => [248 + c * 72, 206 + r * 27], RESULTS = [[0, 1, 3], [0, 2, 3], [0, 2, 4]];
      const table = (found, from) => { s.dropAll("row"); found.forEach((row, r) => row.forEach((person, c) => { const [x, y] = cell(r, c); s.put(`row${r}${c}`, { ...box(x, y, 68, 23, name(person), `p${person}${c < row.length - 1 ? " pale" : ""}`), round: 4, from: c === row.length - 1 ? from(row, r) : undefined, lag: r * 0.25 }); })); };
      const hop = (op, found, from) => { light(op); const ends = [...new Set(found.map((row) => row.at(-2)))]; read(ends); s.beat(400, 500); const cells = [...new Set(found.map((row) => target(row.at(-2), row.at(-1))))]; cells.forEach((id) => hot(id, true)); s.beat(300, 250); table(found, from); s.beat(500, 1000); cells.forEach((id) => hot(id, false)); calm(); s.beat(300, 300); };
      const does = {
        plan() { start(); if (p.tray?.length > 5) throw new Error(`"${p.tray}" is too long for a tray`); zone(s, "tray", 174, 194, 296, 98, p.tray ?? "Batch", "row"); if (p.size === "all") s.put("traysize", words(186, 240, "all rows", "faint")); else if (p.size) s.put("traylimit", words(186, 240, "up to", "faint")).put("traysize", words(186, 254, `${p.size} rows`, "faint")); answers(300); s.beat(HOLD, 1200); },
        find() { light(spot("find")); read([0]); s.beat(300, 450); table([[0]], () => first()); s.beat(); calm(); s.beat(100, 250); },
        hop1() { hop(spot("hop1"), [[0, 1], [0, 2]], (row) => target(0, row[1])); },
        hop2() { hop(spot("hop2"), RESULTS, (row) => target(row[1], row[2])); },
        give() { light(Math.max(0, spot("give"))); RESULTS.forEach((row, r) => s.put(`out${r}`, { ...box(252 + r * 71, 313, 64, 26, name(row[2]), `p${row[2]}`), round: 4, from: `row${r}2`, lag: r * 0.25 })); s.beat(HOLD, 1100); light(-1); s.beat(100, 200); },
      };
      p.steps.forEach((step) => { s.step(); for (const act of step.show) does[act](); }); return;
    }
    const slot = (i, person, from) => s.put(`slot${i}`, { ...box(252 + i * 71, 235, 64, 26, name(person), `p${person}`), round: 4, from });
    const ask = (from, to) => { for (let i = from; i < to; i++) s.put("ask", { ...box(X + W / 2 - 23, at(i) + 28 + gap / 2 - 9, 46, 18, "next", "note tiny"), round: 9, fade: i === to - 1 ? 0 : 1 }).beat(40, 210); s.drop("ask"); };
    const follow = (role, from, to, i) => { light(spot(role)); read([from]); s.beat(280, 460); const id = target(from, to); hot(id, true); s.beat(200, 200); slot(i, to, id); s.beat(280, 700); hot(id, false); };
    const given = [];
    const climb = (person) => {
      const y = (i) => at(i) + 28 + gap / 2 - 10; let i = spot("hop2") - 1;
      calm(); s.put("up", { ...box(X + W / 2 - 25, y(i), 50, 20, name(person), `p${person} tiny`), round: 10, from: "slot2" }); light(-1); s.beat(60, 600);
      for (; i > 0; i--) { light(i); s.put("up", { y: y(i - 1) }).beat(100, 340); }
      light(0); const twice = p.set && given.includes(person); if (!twice) given.push(person); s.drop("up").put(`out${twice ? given.indexOf(person) : given.length - 1}`, { ...box(252 + (twice ? given.indexOf(person) : given.length - 1) * 71, 303, 64, 26, name(person), `p${person}`), round: 4, ...(!twice && { from: "up" }) }).beat(300, 700); light(-1); s.drop("slot2").beat(200, 250);
    };
    const does = {
      plan() { start(); zone(s, "tray", 174, 214, 296, 60, p.tray ?? "Row", "row"); [0, 1, 2].forEach((i) => s.put(`hole${i}`, { ...box(250 + i * 71, 233, 68, 30, "", "slot"), round: 5 }).put(`hole${i}name`, words(284 + i * 71, 228, "abc"[i], "small mid"))); answers(282); if (p.set) s.put("clientname", { text: "Set" }); s.beat(HOLD, 1200); },
      find() { ask(0, last); light(last); read([0]); s.beat(200, 400); slot(0, 0, first()); s.beat(); },
      row1() { follow("hop1", 0, 1, 1); follow("hop2", 1, 3, 2); climb(3); },
      row2() { const [h1, h2] = [spot("hop1"), spot("hop2")]; ask(0, h2); light(h2); read([1]); s.beat(500); ask(h2, h1); s.drop("slot1"); follow("hop1", 0, 2, 1); follow("hop2", 2, 3, 2); climb(3); },
      row3() { ask(0, spot("hop2")); follow("hop2", 2, 4, 2); climb(4); ask(0, last); if (p.set) s.put("clientname", { text: "Client" }); s.beat(500, 200); },
    };
    p.steps.forEach((step) => { s.step(); for (const act of step.show) does[act](); });
  },

  // Sharing: a long read and three writes. What each does is told by the system's data.
  // keeps: "versions" of the whole graph, "values" with older values kept, or "one" copy.
  // locks: "record", "all" or "none". reads: "snapshot" or "latest".
  clients(s, p) {
    const WRITES = { first: [0, 32], second: [1, 26], third: [0, 40] }, was = [31, 25], now = [31, 25], x = (time) => 100 + time * 68;
    const order = ["read", "first", "second", "third"], y = (lane) => 166 + order.indexOf(lane) * 48, open = new Map(), look = (lane) => (lane === "read" ? "" : `p${WRITES[lane][0]}`), chip = (who, value) => `${name(who)} ${value}`;
    let time = 0, seen = 0, version = 1, current = 1, tries = 0; const kept = [[31], [25]], mine = new Map(), held = new Map();
    order.forEach((lane) => s.put(`track${lane}`, { ...box(100, y(lane), 368, 30, "", "track"), round: 5 }).put(`lane${lane}`, { ...words(90, y(lane) + 19.5, lane === "read" ? "Long read" : `${name(WRITES[lane][0])} to ${WRITES[lane][1]}`, "end"), fade: 0.45 }));
    const draw = (lane, { part, from, id }) => { const wait = part === "wait"; s.put(id, { ...box(x(from), y(lane), Math.max(2, x(time) - x(from)), 30, wait && time - from > 0.7 ? "waits" : "", wait ? "wait tiny" : `bar ${look(lane)}`), round: 5 }); };
    const to = (next) => { time = next; s.put("clock", line(x(time), 152, x(time), 348, "clock")); for (const [lane, piece] of open) draw(lane, piece); };
    const begin = (lane, part) => { to(time); s.put(`lane${lane}`, { fade: 1 }); const piece = { part, from: time, id: `${part}${lane}${tries++}` }; open.set(lane, piece); draw(lane, piece); };
    const finish = (lane, sign) => { to(time); open.delete(lane); s.put(`end${lane}${tries++}`, { ...disc(x(time), y(lane) + 15, 9, sign, sign === "✓" ? "note tiny" : "bad tiny"), lag: 0.4 }); };
    const left = (n) => 12 + (n - 1) * 116, side = (who) => (who ? 250 : 24), step = (n) => 24 + n * 84, row = (who) => (who ? 44 : 87); // Ana's values stand next to the clients
    const card = (n, from) => {
      const v = from && `v${from}`; s.put(`v${n}`, { ...box(left(n), 12, 108, 116, "", "zone"), round: 10, from: v }).put(`v${n}name`, { ...words(left(n) + 12, 32, `Version ${n}`, "label"), from: v && `${v}name` });
      [0, 1].forEach((who) => s.put(`v${n}w${who}`, { ...box(left(n) + 8, 42 + who * 30, 92, 26, chip(who, now[who]), `p${who}${from ? " pale" : ""}`), round: 4, from: v && `${v}w${who}` }));
    };
    const pill = () => s.put("current", { ...box(left(current) + 8, 103, 92, 18, "current", "note tiny"), round: 9 });
    const value = (who, more = "") => s.put(`value${who}`, { ...box(side(who), 44, 96, 72, chip(who, now[who]), `p${who} big ${more}`), round: 7 });
    const old = (who, n) => n < kept[who].length - 1 && !(p.both && n > 0);
    const chain = (who) => kept[who].forEach((age, n) => s.put(`old${who}${n}`, { ...box(step(n), row(who), 78, 32, chip(who, age), `p${who}${old(who, n) ? " pale" : ""}`), round: 5 }));
    const lock = (lane, from) => {
      if (p.locks === "none") return; const who = WRITES[lane][0], all = p.locks === "all"; held.set(lane, true);
      if (p.keeps === "one") s.put(`lock${lane}`, { ...(all ? box(18, 38, 444, 84, "", "frame white") : box(side(who) - 6, 38, 212, 84, "", `frame f${who}`)), round: 11 }).put(`lockicon${lane}`, { kind: "icon", x: side(who) + 108, y: 50, w: 14, h: 14, icon: "lock", look: "" }).put(`lockname${lane}`, words(side(who) + 127, 61.5, all ? "all locked" : "locked", "small"));
      else if (p.keeps === "values") s.put(`lock${lane}`, { ...(all ? box(18, 40, 444, 86, "", "frame white") : box(18, row(who) - 4, 444, 40, "", `frame f${who}`)), round: 8 }).put(`lockicon${lane}`, { kind: "icon", x: 388, y: row(who) + 9, w: 14, h: 14, icon: "lock", look: "" }).put(`lockname${lane}`, words(408, row(who) + 20.5, "locked", "small"));
      else s.put(`lockicon${lane}`, { kind: "icon", x: left(version) + 86, y: 19, w: 13, h: 13, icon: "lock", look: "" });
    };
    const unlock = (lane) => s.drop(`lock${lane}`, `lockicon${lane}`, `lockname${lane}`);
    const does = {
      read() { begin("read", "bar"); was.splice(0, 2, ...now); to(time + 0.5); if (p.reads === "snapshot") s.put("hold", p.keeps === "versions" ? line(left(current) + 54, 129, x(time), y("read") - 2, "bend f0") : p.keeps === "values" ? line(step(kept[0].length - 1) + 39, 120, x(time), y("read") - 2, "bend f0") : line(side(0) + 48, 117, x(time), y("read") - 2, "bend f0")); does.see(); },
      see() { const age = p.reads === "snapshot" ? was[0] : now[0], source = p.keeps === "versions" ? `v${p.reads === "snapshot" ? 1 : current}w0` : p.keeps === "values" ? `old0${p.reads === "snapshot" ? 0 : kept[0].length - 1}` : "value0"; const at = seen++ ? Math.min(x(time) - 60, 408) : x(0.12); if (seen > 1) s.put(source, { look: `${(s.now.get(source)?.look ?? "p0").replace(" pale", "")} hot` }); s.put(`saw${seen}`, { ...box(at, y("read") + 4, 52, 22, chip(0, age), "p0 tiny"), round: 4, from: source, lag: 0.3 }); },
      start(lane) { begin(lane, "bar"); does.work(lane); },
      go(lane) { begin(lane, "bar"); does.work(lane); },
      wait(lane) { begin(lane, "wait"); },
      work(lane) {
        const [who, age] = WRITES[lane]; mine.set(lane, true); lock(lane);
        if (p.keeps === "versions") { const from = current; version += 1; card(version, from); mine.set(lane, version); s.beat(150, 600); s.put(`v${version}w${who}`, { ...box(left(version) + 8, 42 + who * 30, 92, 26, chip(who, age), `p${who} hot`), round: 4 }); }
        else if (p.keeps === "values") { const n = kept[who].length + [...mine.keys()].filter((other) => other !== lane && WRITES[other][0] === who).length; s.put(`own${lane}`, { ...box(step(n) + 2, row(who) + 1, 74, 30, `to ${age}`, `p${who} change`), round: 5, from: open.get(lane).id, lag: 0.3 }); }
        else { const above = [...mine.keys()].some((other) => other !== lane && WRITES[other][0] === who); s.put(`own${lane}`, { ...box(side(who) + 106, above ? 40 : 74, 90, 32, `to ${age}`, `p${who} change`), round: 5, from: open.get(lane).id, lag: 0.3 }); }
      },
      commit(lane) {
        const [who, age] = WRITES[lane]; finish(lane, "✓"); now[who] = age; unlock(lane);
        if (p.keeps === "versions") { current = mine.get(lane); s.put(`v${current}w${who}`, { look: `p${who}` }); pill(); }
        else if (p.keeps === "values") { kept[who].push(age); s.put(`old${who}${kept[who].length - 1}`, { ...box(0, 0, 1, 1), from: `own${lane}` }); chain(who); s.put(`old${who}${kept[who].length - 1}`, { from: `own${lane}` }).drop(`own${lane}`); }
        else { s.put(`own${lane}`, { ...box(side(who), 44, 96, 72, chip(who, age), `p${who} big hot`), round: 7 }).beat(300); s.drop(`own${lane}`); value(who); }
        mine.delete(lane);
      },
      fail(lane) { s.put(`lane${lane}`, { fade: 1 }); finish(lane, "✕"); unlock(lane); if (p.keeps === "versions") { s.dropAll(`v${mine.get(lane)}`); version -= 1; } s.drop(`own${lane}`); mine.delete(lane); },
      forget() { if (p.keeps === "versions") { for (let n = 1; n < current; n++) if (n > 1 || !open.has("read")) s.dropAll(`v${n}`); } else if (p.keeps === "values") { for (const who of [0, 1]) for (let n = 0; n < kept[who].length - 1; n++) if (n > 0 || who || !open.has("read")) s.drop(`old${who}${n}`); } },
      end() { finish("read", "✓"); s.drop("hold"); for (const [id, thing] of s.now) if (thing.look?.includes(" hot")) s.put(id, { look: thing.look.replace(" hot", "") }); kept[0].forEach((_, n) => { if (old(0, n) && s.now.has(`old0${n}`)) s.put(`old0${n}`, { look: "p0 pale" }); }); },
    };
    const total = p.steps.length, each = 5.3 / total;
    p.steps.forEach((part, k) => {
      s.step();
      if (!k) { if (p.keeps === "versions") { card(1); pill(); } else { zone(s, "data", 12, 10, 456, 122, p.label ?? (p.keeps === "one" ? "One copy of the data" : "Values, with older ones kept"), "row"); if (p.keeps === "one") { value(0); value(1); } else { chain(0); chain(1); } } s.beat(300); }
      const until = (k + 1) * each, turns = part.show;
      turns.forEach((turn, i) => { const from = time; for (const act of turn.split(" + ")) { const [verb, lane] = act.split(" "); does[verb](lane); } const next = Math.max(time, from + (until - from) / (turns.length - i)); if (turns.length > 1 || k) s.beat(150, 450); to(i === turns.length - 1 ? until : next); s.beat(i === turns.length - 1 ? HOLD : 250, 700); });
    });
  },

  // Saving: what is in memory and what is on disk, and when the client is told.
  // files: the data file first, then the log. A log can be off until a step switches it on.
  disk(s, p) {
    const [data, log] = [p.files.find((file) => file.holds === "data"), p.files.find((file) => file.holds === "log")];
    zone(s, "client", 10, 10, 134, 184, "Client", "client"); zone(s, "ram", 156, 10, 314, 184, "Memory", "chip"); zone(s, "plate", 10, 216, 460, 134, data || log ? "Disk" : "Disk, not used", "disk");
    s.put("memory", { ...box(176, 62, 124, 44, "Ana 31", "p0 big"), round: 6 });
    [1, 2, 3, 4].forEach((i) => s.put(`rest${i}`, { ...box(i % 2 ? 320 : 390, i < 3 ? 62 : 86, 66, 20, `${name(i)} ${PEOPLE[i][1]}`, `p${i} tiny pale`), round: 3 }));
    if (data) s.put("file1", { ...box(30, 282, 190, 46, "Ana 31", "p0 big"), round: 6 }).put("file1name", words(30, 270, data.name, "small"));
    const off = log?.off ? 0.45 : 1;
    if (log) s.put("file2", { ...box(258, 282, 196, 46, "", "slot"), round: 6, fade: off }).put("file2rule", { ...line(356, 282, 356, 328, "thin"), fade: off }).put("file2name", words(258, 270, log.off ? `${log.name}, off` : log.name, "small"));
    if (!data && log?.whole) s.put("file2name", { text: log.name });
    // What a restart would find: the file, and what is safe in the log. told is whether the client has its answer.
    let age = 31, ram = 31, filed = data || log ? 31 : null, safe = null, told = false, slots = 0, how = "", asked = 0;
    const cool = () => { for (const [id, thing] of s.now) if (thing.look?.includes(" hot")) s.put(id, { look: thing.look.replace(" hot", "") }); };
    const does = {
      change() { cool(); age = age === 31 ? 32 : 33; told = false; asked = age; s.drop("done").put("ask", box(22, 62, 110, 44, `Ana to ${age}`, "p0 change")).beat(400, 400); },
      // The change waits in memory, seen by nobody else.
      hold() { s.put("ask", { ...box(176, 126, 124, 34), text: `Ana to ${age}`, look: "p0 change", lift: 14 }).put("askname", { ...words(310, 147, "not committed", "small"), lag: 0.6 }).beat(400, 900); },
      apply() { cool(); const logged = s.now.has(`log${slots}`); if (s.now.has("ask")) s.put("ask", { ...box(176, 62, 124, 44), text: `Ana to ${age}`, look: "p0 change", lift: 14 }).drop("askname").beat(80, 800); else if (logged) s.put("ask", { ...box(176, 62, 124, 44, `Ana to ${age}`, "p0 change"), from: `log${slots}` }).beat(80, 900); s.drop("ask").put("memory", { text: `Ana ${age}`, look: "p0 big hot" }).beat(400); ram = age; },
      // Written to the log, but possibly still in the computer's own memory.
      log() { cool(); slots += 1; const source = s.now.has("ask") && ram !== age ? "ask" : "memory"; s.put(`log${slots}`, { ...box(263 + ((slots - 1) % 2) * 96, 287, 90, 36, `Ana to ${age}`, "p0 change loose"), from: source, lag: 0.1 }).put("loosename", { ...(s.now.has(`log${slots - 1}`) ? words(258, 343, "not forced yet", "faint") : words(slots % 2 ? 364 : 268, 309, "not forced yet", "faint")), lag: 0.7 }); if (source === "ask" && s.now.get("ask").y > 100) s.drop("ask", "askname"); s.beat(300, 1200); },
      force() { s.drop("loosename"); for (const [id, thing] of s.now) if (id.startsWith("log")) s.put(id, { look: thing.look.replace(" loose", "") }); s.put(`log${slots}`, { look: "p0 change hot" }).beat(500, 350); safe = age; how = "log"; },
      answer() { cool(); told = true; s.put("done", { ...box(200, 68, 76, 30, "✓ done", "note"), round: 15, from: "memory" }).beat(80, 300); s.put("done", { ...box(39, 134, 76, 30, "✓ done", "note"), round: 15, lift: -16 }).beat(HOLD, 800); },
      file() { cool(); s.put("copy", { ...box(176, 62, 124, 44, `Ana ${ram}`, "p0 big"), from: "memory" }).beat(150, 200); s.put("copy", { ...box(30, 282, 190, 46), text: `Ana ${ram}`, look: "p0 big", lift: 0 }).beat(150, 1200); s.drop("copy").put("file1", { text: `Ana ${ram}`, look: "p0 big hot" }).beat(500); filed = ram; if (safe === null || safe <= ram) how = "file"; },
      // The log is no longer needed up to here.
      clear() { if (slots) s.drop("loosename").put("check", { ...box(359, 287, 90, 36, "checkpoint", "note"), from: "file1" }).beat(); },
      empty() { s.dropAll("log", "loosename"); slots = 0; s.beat(300); },
      on() { cool(); s.fade(1, "file2").put("file2name", { text: `${log.name}, on` }).beat(200, 300); },
    };
    p.steps.forEach((step) => {
      s.step(); s.beat(200, 200); for (const act of step.show) does[act]();
      const found = safe === null ? filed : filed === null ? safe : Math.max(safe, filed), kept = found === age;
      const word = kept ? (how === "file" ? `${data.name.startsWith("Snapshot") ? "The snapshot has" : "The data on disk has"} the change.` : "The change is read back from the log.") : told ? "The change is lost, although the client was told that it was made." : "The change is lost, but the client had no answer yet.";
      s.steps.at(-1).left = [found, step.after ?? (asked ? word : "Nothing was changed yet.")]; s.steps.at(-1).via = kept && how === "log" ? `log${slots}` : "file1";
    });
  },
};

const afterwards = ([age, text]) => `${age === null ? "After the restart the graph is empty" : `After the restart Ana is ${age}`}. ${text}`;
function build(picture) { const s = new Stage(); pictures[picture.kind](s, picture); return s.steps; }

// Pulls the plug after a step, and shows what a restart finds.
function cut(steps, k) {
  const last = steps[k].at(-1).things, { left: [age], via } = steps[k], s = new Stage(), gone = ["memory", "ask", "askname", "done"];
  s.now = new Map(last); s.step(); for (const id of gone) if (!s.now.has(id) || s.now.get(id).y < 200) s.drop(id);
  for (const [id, thing] of s.now) if (id === "loosename" || thing.look?.includes("loose")) s.drop(id);
  const rest = [1, 2, 3, 4].map((i) => [`rest${i}`, s.now.get(`rest${i}`)]); s.dropAll("rest");
  s.put("ram", { look: "zone dead" }).put("ramicon", { fade: 0.35 }).put("ramname", { text: "Memory, no power", fade: 0.6 }).beat(1000, 220);
  s.put("ram", { look: "zone" }).put("ramicon", { fade: 1 }).put("ramname", { text: age === null ? "Memory, restarted, empty" : "Memory, restarted", fade: 1 });
  if (age !== null) {
    const source = s.now.has("file1") ? "file1" : "file2"; for (const [id, thing] of rest) s.put(id, { ...thing, from: source, lag: 0.3 });
    s.put("memory", { ...box(176, 62, 124, 44, `Ana ${age}`, "p0 big hot"), round: 6, from: s.now.has(via) ? via : source });
  }
  return s.beat(HOLD, 1200).steps[0];
}

const ICONS = {
  chip: "M4.5 4.5h7v7h-7zM6.5 1.5v3M9.5 1.5v3M6.5 11.5v3M9.5 11.5v3M1.5 6.5h3M1.5 9.5h3M11.5 6.5h3M11.5 9.5h3",
  disk: "M2 4c0-1.2 2.7-2.1 6-2.1s6 .9 6 2.1-2.7 2.1-6 2.1S2 5.200 2 4zM2 4v8c0 1.200 2.700 2.100 6 2.100s6-.9 6-2.100V4M2 8c0 1.200 2.700 2.100 6 2.100s6-.9 6-2.100",
  client: "M2 2.500h12v8.500H2zM5.500 14h5M8 11v3",
  row: "M1.500 5h13v6h-13zM5.800 5v6M10.200 5v6",
  lock: "M3.500 7.500h9v6.500h-9zM5.500 7.500V5a2.500 2.500 0 0 1 5 0v2.500",
};
const SVG = "http://www.w3.org/2000/svg";
const make = (tag, look, parent) => { const el = document.createElementNS(SVG, tag); if (look) el.setAttribute("class", look); parent.append(el); return el; };
const set = (el, values) => { for (const key in values) el.setAttribute(key, values[key]); };
const ease = (u) => (u < 0.5 ? 4 * u * u * u : 1 - (-2 * u + 2) ** 3 / 2);
const mix = (a, b, u) => a + (b - a) * u;
const LAYERS = ["back", "grid", "beam", "line", "front", "top"];
const layer = (thing) => (thing.kind === "line" ? (thing.look.includes("clock") ? "top" : "line") : thing.kind === "grid" ? "grid" : thing.kind !== "box" ? "top" : /zone|card|track|slot/.test(thing.look) ? "back" : /beam|bar|wait/.test(thing.look) ? "beam" : /frame/.test(thing.look) ? "top" : "front");

// Draws the state between two moments. Everything is worked out from u, so it can also run backwards.
class Canvas {
  constructor(svg) { this.parts = new Map(); this.layers = new Map(LAYERS.map((id) => [id, make("g", "", svg)])); }
  draw(before, after, u) {
    const seen = new Set();
    for (const [id, to] of after) {
      const own = to.lag ? Math.max(0, Math.min(1, (u - to.lag * 0.55) / (1 - Math.min(1, to.lag) * 0.55))) : u, e = ease(own);
      const old = before.get(id), source = old || (to.from && before.get(to.from)), fade = to.fade ?? 1;
      const from = !source ? to : source.kind === to.kind ? source : { x: source.x + source.w / 2, y: source.y + source.h / 2, w: 0, h: 0 };
      const lift = to.lift ?? (!old && source && to.kind === "box" ? 14 : 0);
      this.part(id, to, from, e, old ? mix(old.fade ?? 1, fade, e) : (source ? Math.min(1, own * 4) : e) * fade, lift * Math.sin(Math.PI * e)); seen.add(id);
    }
    for (const [id, was] of before) if (!after.has(id) && u < 1) { this.part(id, was, was, 1, (1 - ease(Math.min(1, u * 1.6))) * (was.fade ?? 1), 0); seen.add(id); }
    for (const [id, part] of this.parts) if (!seen.has(id)) { part.g.remove(); this.parts.delete(id); }
  }
  part(id, to, from, e, shown, lift) {
    let part = this.parts.get(id);
    if (!part || part.kind !== to.kind) {
      part?.g.remove(); const g = make("g", "", this.layers.get(layer(to))); part = { kind: to.kind, g };
      if (to.kind === "box") part.shape = make("rect", "", g); else if (to.kind !== "text") part.shape = make("path", "", g);
      if (to.kind === "box" || to.kind === "text") part.text = make("text", "", g);
      this.parts.set(id, part);
    }
    const x = mix(from.x, to.x, e), y = mix(from.y, to.y, e) - lift, w = mix(from.w, to.w, e), h = mix(from.h, to.h, e);
    set(part.g, { class: `thing ${to.kind} ${to.look || ""}`, opacity: shown });
    if (to.kind === "line") return set(part.shape, { d: to.look.includes("curve") ? `M${x} ${y}C${x + w / 2} ${y} ${x + w / 2} ${y + h} ${x + w} ${y + h}` : to.look.includes("bend") ? `M${x} ${y}C${x} ${y + h / 2} ${x + w} ${y + h / 2} ${x + w} ${y + h}` : `M${x} ${y}l${w} ${h}` });
    if (to.kind === "icon") return set(part.shape, { d: ICONS[to.icon], transform: `translate(${x} ${y}) scale(${to.w / 16})` });
    if (to.kind === "grid") { let d = ""; for (let r = 0; r <= to.rows; r++) d += `M${x} ${y + (h * r) / to.rows}h${w}`; for (let c = 0; c <= to.columns; c++) d += `M${x + (w * c) / to.columns} ${y}v${h}`; return set(part.shape, { d }); }
    if (part.text.textContent !== to.text) part.text.textContent = to.text;
    if (to.kind === "text") return set(part.text, { x, y });
    set(part.shape, { x, y, width: Math.max(0, w), height: Math.max(0, h), rx: mix(from.round ?? to.round, to.round, e) });
    set(part.text, { x: x + w / 2, y: y + h / 2 });
  }
}

// One question, for every system shown. They share the buttons and move from step to step together.
class Scene {
  constructor(root, player) {
    this.root = root; this.player = player; this.step = 0; this.time = 0; this.playing = false;
    this.sides = [...root.querySelectorAll("[data-picture]")].map((el) => ({ el, steps: build(JSON.parse(el.dataset.picture)), canvas: new Canvas(el.querySelector("svg")), items: [...el.querySelectorAll("li")], told: el.querySelector("[role=status]") }));
    const bar = root.querySelector(".progress"); bar.replaceChildren(...Array.from({ length: Math.max(...this.sides.map((side) => side.steps.length)) }, (_, i) => { const part = document.createElement("button"); part.type = "button"; part.setAttribute("aria-label", `Step ${i + 1}`); part.append(document.createElement("i")); return part; }));
    this.parts = [...bar.children]; this.done = this.parts.map((part) => part.querySelector("i")); this.place = root.querySelector(".place");
    this.count = Math.max(...this.sides.map((side) => side.steps.length));
    const button = (name) => root.querySelector(`[data-do=${name}]`);
    [this.play, this.back, this.next, this.cutter] = ["play", "back", "next", "cut"].map(button);
    this.play.onclick = () => (this.playing ? this.stop() : this.start());
    this.back.onclick = () => this.show(this.step - 1);
    this.next.onclick = () => { if (this.step < this.count - 1) { this.set(this.step + 1); this.run(true); } };
    if (this.cutter) this.cutter.onclick = () => { this.outage = this.sides.map((side) => cut(side.steps, this.at(side))); this.time = 0; this.run(true); };
    this.parts.forEach((part, i) => { part.onclick = () => { this.set(i); this.run(true); }; });
    root.querySelector(".controls").hidden = false; root.classList.add("live"); this.show(0);
  }
  at(side) { return Math.min(this.step, side.steps.length - 1); }
  beats(side, i) { return this.outage ? this.outage[i] : this.step < side.steps.length ? side.steps[this.step] : [{ things: side.steps.at(-1).at(-1).things, hold: 0, move: 0 }]; }
  // The words need time to be read, whatever the length of the movement.
  length() { const words = Math.max(...this.sides.map((s) => s.items[this.step]?.textContent.length || 0), 0); const moves = Math.max(...this.sides.map((side, i) => this.beats(side, i).reduce((sum, beat) => sum + beat.move + beat.hold, 0))); return this.single ? moves : Math.max(moves + 900, 1200 + words * 42); }
  set(step) { this.outage = null; this.step = Math.max(0, Math.min(this.count - 1, step)); this.time = 0; }
  show(step) { this.stop(); this.set(step); this.time = Infinity; this.draw(); }
  start() { if (this.outage || (this.step === 0 && this.time === Infinity) || (this.step === this.count - 1 && this.time >= this.length())) this.set(0); this.run(false); }
  run(single) {
    this.player.only(this); this.single = single; this.playing = true;
    if (this.player.still) { this.time = Infinity; if (single) return this.stop(); }
    this.last = undefined; this.draw(); cancelAnimationFrame(this.frame); this.frame = requestAnimationFrame((now) => this.tick(now));
  }
  stop() { this.playing = false; cancelAnimationFrame(this.frame); this.draw(); }
  tick(now) {
    if (this.player.still) { this.waited = (this.waited || 0) + Math.min(100, now - (this.last ?? now)); this.last = now; if (this.waited > 4500) { this.waited = 0; if (this.step === this.count - 1) return this.stop(); this.set(this.step + 1); this.time = Infinity; this.draw(); } this.frame = requestAnimationFrame((t) => this.tick(t)); return; }
    this.time += Math.min(100, now - (this.last ?? now)) * this.player.speed; this.last = now;
    if (this.time >= this.length()) { if (this.single || this.step === this.count - 1) { if (!this.outage) this.time = Infinity; return this.stop(); } this.set(this.step + 1); }
    this.draw(); this.frame = requestAnimationFrame((t) => this.tick(t));
  }
  draw() {
    this.sides.forEach((side, i) => {
      const beats = this.beats(side, i); let before = this.outage ? side.steps[this.at(side)].at(-1).things : this.step ? side.steps[Math.min(this.step, side.steps.length) - 1].at(-1).things : new Map(), left = this.time, k = 0;
      while (k < beats.length - 1 && left >= beats[k].move + beats[k].hold) { left -= beats[k].move + beats[k].hold; before = beats[k].things; k++; }
      side.canvas.draw(before, beats[k].things, beats[k].move ? Math.min(1, left / beats[k].move) : 1);
      side.items.forEach((item, n) => { if (n === this.at(side)) item.setAttribute("aria-current", "step"); else item.removeAttribute("aria-current"); });
      if (side.told) { const text = this.outage && k === beats.length - 1 ? afterwards(side.steps[this.at(side)].left) : ""; if (side.told.textContent !== text) side.told.textContent = text; }
    });
    const over = this.step === this.count - 1 && (this.time >= this.length() || this.outage), label = this.playing && !this.single ? "Pause" : over ? "Play again" : "Play";
    if (this.play.getAttribute("aria-label") !== label) { this.play.setAttribute("aria-label", label); this.play.title = label; this.play.dataset.icon = label.toLowerCase().replace(" ", "-"); }
    const part = this.outage || this.time === Infinity ? 1 : Math.min(1, this.time / this.length());
    this.parts.forEach((button, i) => { if (i === this.step) button.setAttribute("aria-current", "step"); else button.removeAttribute("aria-current"); this.done[i].style.transform = `scaleX(${i < this.step ? 1 : i > this.step ? 0 : part})`; });
    const place = `${this.step + 1} of ${this.count}`; if (this.place.textContent !== place) this.place.textContent = place;
    this.back.disabled = this.step === 0; this.next.disabled = this.step === this.count - 1;
  }
}

const player = { speed: 1, still: false, scenes: [], only(scene) { for (const other of this.scenes) if (other !== scene && other.playing) other.stop(); } };
globalThis.works = Object.assign(player, { build, WIDTH, HEIGHT });
if (!globalThis.document) return;
const still = matchMedia("(prefers-reduced-motion: reduce)"); player.still = still.matches; still.onchange = () => { player.still = still.matches; };
const tabs = [...document.querySelectorAll("#works [role=tab]")], choice = document.querySelector("#works-choice"), asked = new URLSearchParams(location.search);
player.ready = () => {
  const open = tabs.find((tab) => tab.getAttribute("aria-selected") === "true")?.dataset.scene;
  for (const scene of player.scenes) scene.stop();
  player.scenes = [...document.querySelectorAll("#works .scene")].map((root) => new Scene(root, player));
  if (open) player.open(open, false);
};
for (const select of document.querySelectorAll(".speed")) select.onchange = () => { player.speed = Number(select.value); for (const other of document.querySelectorAll(".speed")) other.value = select.value; };
// One question at a time, chosen by its tab.
player.open = (id, play) => {
  const chosen = tabs.some((tab) => tab.dataset.scene === id) ? id : tabs[0].dataset.scene;
  for (const tab of tabs) { const on = tab.dataset.scene === chosen; tab.setAttribute("aria-selected", on); tab.tabIndex = on ? 0 : -1; }
  for (const scene of player.scenes) { scene.root.hidden = scene.root.id !== chosen; if (scene.root.hidden) scene.stop(); else if (play && !player.still) { scene.set(0); scene.run(false); } }
};
tabs.forEach((tab, i) => {
  tab.onclick = () => { history.replaceState(null, "", `${location.search}#${tab.dataset.scene}`); player.open(tab.dataset.scene, true); };
  tab.onkeydown = (event) => { const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[event.key]; if (to === undefined) return; event.preventDefault(); const next = tabs[(to + tabs.length) % tabs.length]; next.focus(); next.click(); };
});
const every = document.querySelector("#every"); every.onchange = () => document.body.classList.toggle("every", every.checked);
addEventListener("hashchange", () => { if (tabs.some((tab) => tab.dataset.scene === location.hash.slice(1))) player.open(location.hash.slice(1), true); });
document.querySelector("#works [role=tablist]").hidden = false; every.parentElement.hidden = false;
if (choice) {
  const selects = [...choice.querySelectorAll("select")], known = new Set([...selects[0].options].map((option) => option.value));
  const fetched = (id) => globalThis.howTheyWork?.[id] ? Promise.resolve() : new Promise((done, failed) => { const script = document.createElement("script"); script.src = `works/${id}.js`; script.onload = done; script.onerror = failed; document.head.append(script); });
  const show = async () => {
    const ids = [...new Set(selects.map((select) => select.value).filter(Boolean))];
    for (const select of selects) for (const option of select.options) option.disabled = option.value !== "" && option.value !== select.value && ids.includes(option.value);
    await Promise.all(ids.map(fetched)); if (ids.join() !== [...new Set(selects.map((select) => select.value).filter(Boolean))].join()) return;
    for (const root of document.querySelectorAll("#works .scene")) root.querySelector(".sides").innerHTML = ids.map((id) => globalThis.howTheyWork[id][root.id]).join("");
    document.querySelector("#works").classList.toggle("one", ids.length === 1); player.ready(); if (!player.scenes.some((scene) => !scene.root.hidden)) player.open(location.hash.slice(1), false);
  };
  const wanted = (asked.get("systems") ?? "").split(",").filter((id) => known.has(id)), first = wanted.length ? wanted : choice.dataset.example.split(" ");
  selects.forEach((select, i) => { select.value = first[i] ?? ""; });
  choice.onchange = () => { history.replaceState(null, "", `?systems=${selects.map((select) => select.value).filter(Boolean).join(",")}${location.hash}`); show(); };
  choice.onsubmit = (event) => event.preventDefault(); choice.hidden = false; show();
} else { player.ready(); player.open(location.hash.slice(1), false); }
// On the page of its own the picture starts by itself, once, when it comes into view.
if (choice && !player.still) new IntersectionObserver((seen, watch) => { const scene = player.scenes.find((each) => !each.root.hidden); if (scene && seen.some((entry) => entry.isIntersecting)) { watch.disconnect(); if (!player.scenes.some((each) => each.playing)) scene.start(); } }, { threshold: 0.3 }).observe(document.querySelector("#works"));
})();
