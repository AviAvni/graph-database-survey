# How a system works

`works/<system>.yaml` explains one system in four animated pictures. They appear on the system's page and side by side on “How they work”. `uv run survey validate` checks the file, `uv run survey lines --only <system>` looks up every cited line on GitHub, and `uv run pytest tests/test_works.py` draws every picture.

## Rules

- **Only source code is evidence.** Every step cites one to three places in the code of the version described: the lines that do the work, not a comment, a documentation page, a test or a constant's name. If the code does not show something, leave it out.
- **Describe the default** of the free edition in `version`, the version in `data/facts/`. A server is described as its own default configuration starts it, an embedded library as its own default options open it. Another setting that matters goes in the step's text or in `note`.
- **Follow the call.** Before writing “forced to disk”, find who calls the sync and with which default. Before writing “sees a snapshot”, find where the read takes its version. Many projects have code that nothing calls.
- **Code of a borrowed part** (PostgreSQL, RocksDB, SQLite, redb…) counts at the version the system uses. Give its `repo` and `ref`. Prefer the system's own line that calls or configures it.
- **Write for somebody who has never seen the system.** One to three short sentences, at most 260 characters. Say what happens to Ana. No praise, no judgement, no comparison with other systems. Names of functions belong in the code, not in the text.
- `line` is the number of the first line of `text`, which is copied exactly. It may be a part of a line. Several lines keep their indentation (`text: |-`).

The example is always the same. Ana (31) knows Ben (25) and Cara (42). Ben knows Dan (37). Cara knows Dan and Eve (29).

## File

```yaml
version: "1.2.3"
repo: owner/name
ref: v1.2.3            # the tag, or the commit if there is none
checked: 2027-01-10
storing:               # and asking, sharing, saving
  title: One record for each node    # at most 75 characters
  picture: {kind: tables, zone: Disk}
  steps:               # three to seven
    - text: Every person gets a record in a file.
      show: [...]      # what moves in the picture, see below
      code:
        - {file: src/store.rs, line: 250, text: 'let page = id >> PAGE_SHIFT;'}
  note:                # optional, for one important exception
    about: With a vector index it is different
    text: ...
    code: [...]
```

A cell in a picture is text with a colour in front: `p0 Ana` has Ana's colour (p0 Ana, p1 Ben, p2 Cara, p3 Dan, p4 Eve), and `k0 0, 1` the colours of a relationship (k0 Ana–Ben, k1 Ana–Cara, k2 Ben–Dan, k3 Cara–Dan, k4 Cara–Eve). Without one it is plain.

## storing: where is the graph kept?

`{kind: tables, zone: Disk}` or `zone: Memory`. A table can be a table, sorted keys with values, a list of neighbours, or an array. Each step shows one or more. A table with an `id` that was already used gets more rows.

```yaml
show:
  - id: people
    name: People
    head: [id, name, age]        # optional
    rows: [["0", p0 Ana, p0 31], ["1", p1 Ben, p1 25]]
  - id: index
    name: Index on name
    beside: true                 # next to the table before it
    rows: [[p0 Ana, "0"]]
```

All tables of all steps share one area, so use at most 15 rows in all when stacked, and at most about 38 characters in a row (18 when two stand side by side). Show real shapes: the keys as the code builds them, both directions if both are stored.

## asking: how is a question answered?

The question is always whom the people Ana knows know, in the system's own language.

```yaml
picture:
  kind: plan
  style: row                     # pulled one row at a time, or batch
  size: "2,048"                  # batch only: the most rows in one batch, or all
  set: true                      # row only: results are collected first, and each is kept once
  tray: Batch                    # what the rows on their way are called, at most 5 characters
  query: ["MATCH (a:Person {name: 'Ana'})", "      -[:KNOWS]->(b)-[:KNOWS]->(c)", RETURN c.name]
  plan:                          # from first to last, four to six, names of at most 19 characters
    - {does: find, name: Index}
    - {does: hop1, name: Follow KNOWS}
    - {does: hop2, name: Follow KNOWS}
    - {does: other, name: Not the same twice?}
    - {does: give, name: Read names}
  data:                          # what a hop reads, in rows that belong to a person
    name: Relationships, sorted
    zone: Disk
    widths: [2, 1, 2]            # optional
    rows:
      - {of: 0, cells: [p0 Ana, KNOWS, p1 Ben]}
      - {of: 0, cells: [p0 Ana, KNOWS, p2 Cara]}
```

Rows of one person stand together, five to seven rows in all. The first cell names whose row it is, and the others name whom they lead to. Exactly one `find`, `hop1`, `hop2` and `give`. `show` for `style: row`: `[plan]`, `[find]`, `[row1]`, `[row2]`, `[row3]`. For `style: batch`: `[plan]`, `[find]`, `[hop1]`, `[hop2]`, `[give]`. Also use `batch` for systems that finish one stage before the next. A step can show two of them, but all are shown, in this order.

## sharing: what if several clients come at once?

One long read looks at Ana twice. `first` sets Ana to 32, `second` sets Ben to 26, `third` sets Ana to 40.

```yaml
picture:
  kind: clients
  keeps: values      # one: a single copy. values: older values are kept. versions: whole versions of the graph
  both: true         # values only: a commit leaves the committed values before it in place
  locks: record      # what a writer locks: record, all, or none
  reads: snapshot    # what the second look finds: snapshot (31) or latest
  label: Values, with older ones kept
```

Actions, in order of time. Several in one step follow each other, and `a + b` happens at once:

| Action | Meaning |
|---|---|
| `read` | the long read starts and sees Ana, always in the first step |
| `start first` | a writer begins and does its work |
| `wait third` | a writer comes and must wait |
| `go third` | a waiting writer gets its turn |
| `commit first` | its change becomes visible |
| `fail third` | it is refused, and the client has to try again |
| `see` | the long read looks at Ana again |
| `end` | the long read ends |
| `forget` | older values are thrown away |

If readers hold up writers, writers `wait` until `end`. Every writer ends with `commit` or `fail`, and `read`, `see` and `end` each happen once. `versions` allows one writer at a time.

## saving: when is a change safe?

Ana's age is changed from 31 to 32, and the viewer can cut the power after any step. The picture works out what a restart finds.

```yaml
picture:
  kind: disk
  files:             # none, one or both. off: true if the default does not use it
    - {name: Data files, holds: data}
    - {name: Write-ahead log, holds: log}
```

| Action | Meaning |
|---|---|
| `change` | a client sends a change, first to 32, a second time to 33 |
| `hold` | it waits in memory, not committed |
| `apply` | the value in memory changes |
| `log` | it is written to the log, but the computer may still hold it in its own memory |
| `force` | the log is forced to disk (fsync) and survives a power cut |
| `answer` | the client is told |
| `file` | the value in memory is written to the data file, and survives |
| `clear`, `empty` | a checkpoint is noted in the log, or the log is emptied |
| `on` | the log that was off is switched on |

`after: ...` in a step replaces the sentence about what the restart found.
