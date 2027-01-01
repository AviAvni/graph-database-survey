# Editing the survey data

Each system has one file in [`systems/`](../systems). The features it can list are defined in [`features.yaml`](../features.yaml).

Check your changes before opening a pull request:

```sh
uv run survey validate
uv run pytest
```

## Adding a feature entry

Replace `features: {}` with entries like these. The key is the feature's `id` from `features.yaml`.

```yaml
features:
  vector_index:
    value: yes
    version: "1.2.3"
    checked: 2027-01-10
    evidence: https://example.org/docs/vector
  sharding:
    value: no
    version: "1.2.3"
    checked: 2027-01-10
    evidence: https://example.org/docs/limits
    note: The limits page says a graph must fit on one machine.
```

| Value | Use it when | Also needs |
|---|---|---|
| `yes` | The free edition meets the definition. | version, evidence, quote |
| `partial` | It meets the "partial" definition, or only part of the full one. | version, evidence, quote, note |
| `paid` | Only a paid edition or hosted service has it. | version, evidence, quote, note |
| `no` | A source says or clearly shows it is missing. | version, evidence, quote, note |
| `unknown` | You looked and could not tell. | note saying where you looked |

- **Silence is not a "no".** If nothing you can read settles it, use `unknown`, even when you are fairly sure. A wrong `no` does a project more harm than an `unknown`. The quoted passage alone must convince a reader who expects the feature to exist. These can:
  - The project says it is missing, unsupported, given up on purpose, or planned for later.
  - A list that says or clearly means it is complete leaves it out: all commands, value types, constraint kinds or interfaces. A list of examples, highlights or release files is not enough.
  - For exactly this need, the documentation sends readers to something outside the database, such as disk encryption.
  - The source code at that version fixes it, such as a constant or a check that is switched off, and the quoted lines show it.
  - For Bolt, an HTTP API and encryption in transit: the project says the library opens no port or has no network layer.
- A feature that is not listed has not been checked yet. The report shows it as unknown too.
- Some features take a list (`[Python, Rust]`) or one of a few options (`snapshot`). See `kind` in `features.yaml`.
- Put versions in quotes. Without them, `1.10` is read as the number 1.1.
- `quote` is the passage the answer rests on: exact words from the page, 8 to 250 characters. The weekly check reports it when the page no longer contains it.
- Prefer official documentation to blog posts, and link to the exact page.
- Set `confirmed_by_run: true` only if a probe confirms the entry on that version.

### Judging every system the same way

- **Judge the version in `data/facts/`,** and the free edition. If only a paid edition or the hosted service has a feature, use `paid`.
- **Tools and libraries by the same project count,** even if installed separately. Say so in the note. Work by others does not count: at most `partial` if the project's own documentation recommends it.
- **Systems built on another database** (Apache AGE, DuckPGQ, GraphQLite, AgensGraph, and FalkorDB inside Redis or Valkey) get credit for what that database gives to graph data, such as PostgreSQL's replication. Start the note with "From PostgreSQL", "From DuckDB", "From SQLite" or "From Redis".
- **Where the definition says "the project maintains" or "publishes",** only the project's own work counts, even for those systems. `psql`, `sqlite3` and `redis-cli` belong to other projects.
- **Preview, beta and experimental features** are `partial`.
- **ACID transactions** are `partial` if, with the default settings, a power loss can lose commits that were already confirmed.
- **Server** is `partial` for a library that needs a separate or unpublished program of the project to be reached over a network.
- **User-defined functions** are `partial` if they need a custom build of the database, or can be added from only one of a library's languages.
- **Read replicas, failover, sharding and distributed queries** are about several machines. Several processes on one machine do not count.
- **On-disk storage** is `partial` if the whole graph must fit in memory, however it is saved.
- **Vector index** is `yes` only for an approximate index such as HNSW. A scan over all vectors is `partial`.
- **Property indexes** are `partial` if the database builds them only by itself and users cannot create one.
- **Slow-query log** is `partial` for a profiler that shows timings only while someone has it switched on.
- **openCypher** is `yes` for a language that runs openCypher reads and writes. It is `partial` if the project itself calls its support a subset, or limits it to reading.
- **Visual interface** is `partial` for a browser playground that cannot open a user's own database.
- **Embedded** means inside the application's process. A package that starts a separate server process is a `no`.
- **A general claim is not evidence for a detail.** "Enterprise-grade security" does not show encryption at rest.
- **Do not reason from the architecture.** There are two exceptions, where the project's own description is the source for `no`: the scaling features of a library described as embedded or single-process, and **embedded** for a system documented only as a server.

### Architecture

`architecture` answers four questions. Entries follow the same rules as features, but the value is a phrase of at most 80 characters. Describe the default of the free edition, and put other modes in the note. If half of an answer comes from a second page, the note names that page.

| Key | Question |
|---|---|
| `storage` | How are nodes and relationships laid out? |
| `engine` | Whose storage engine is it: its own, or a borrowed one such as RocksDB? |
| `writers` | What happens when two transactions write at once? |
| `execution` | How does one query run: row by row or in batches, on one processor or several? |

### How it works

The animated pictures come from [`works/`](../works) and have [their own guide](WORKS.md).

### Probes

A probe is a small function in `probes/probe_<system>.py` that runs the database. Its name is the feature's `id`, and it confirms the recorded value, whatever that is: for a `no` or `partial` it shows what is missing. The tests check that every entry marked `confirmed_by_run` has a probe, that every probe has such an entry, and that the versions agree. Run one with:

```sh
uv run probes/probe_falkordb.py
uv run probes/probe_falkordb.py acid bolt   # only these features
```

Servers run in Docker, and a few probes need `openssl`. Probes of embedded libraries and command-line programs download released Linux builds, some of them for x86-64 only, so on another machine run those in a Linux container.

The `probe` workflow finds the scripts by itself. A pull request runs the systems whose entry or probe it changes, and all of them if it changes a shared file. When a probe fails, find out whether the entry or the probe is wrong before changing either.

LatticeDB and TurboLynx have no probe, because no build of the described version has been published.

## Version source

`version_source` says how to find the current version, because GitHub's "latest release" is often wrong.

- `type: tag` picks the highest version among tags matching `pattern`. The pattern must cover the whole tag and mark the version with `(?P<version>...)`. Leave out pre-releases unless nothing else exists.
- `type: file` reads the version from a file in a GitHub repository, for projects that release without tags. It needs `repo` and `path`, and the pattern must match a whole line. The release date is then unknown.
- `type: commit` uses the newest commit, for projects without tags.

## Licence

`reviewed_blob` is the Git id of the licence file you read. CI compares it with the current file and opens an issue when they differ. After reviewing a new licence, update it:

```sh
gh api repos/OWNER/REPO/contents/LICENSE --jq .sha
```

## Counting code

CI counts lines at each project's latest commit and sorts files into four groups: product, support (tests, documentation, examples, scripts, proofs), vendored and generated. The default rules are in [`code.py`](../src/graphsurvey/code.py). If they get a project wrong, correct it in its system file:

```yaml
code:
  vendored: [src/core/lmdb/]        # a folder ends in /
  generated: ['*/parser_tables.c']  # anything else is a wildcard for the whole path
  languages: {'*.pl': Prolog}       # for an ending that several languages share, here with Perl
  note: Shown on the system's page.
```

The files that remain as the system's own code are in `data/code/<system>.csv`, with their lines, comments, branches and the commits of the last 90 days. The [code maps](https://aviavni.github.io/graph-database-survey/maps.html) draw them, which is also the quickest way to see if something is counted that should not be.

## History

The Trends page counts commits per month on the default branch. Months from before the repository was created are shown in gray and are not credited to the project. If a repository also holds commits from a project it was forked from, say so:

```yaml
history:
  own_commits_from: 2025-07-01   # optional: earlier months are gray too
  note: A fork of PostgreSQL. Gray months are mostly PostgreSQL's commits.
```

The version pattern also decides which tags count as releases there, so it should match every numbering scheme the project used in the last three years. The highest version is still the current one.

## Facts

Do not edit `data/`. CI writes it every week. To collect it yourself, install [scc](https://github.com/boyter/scc) 4.1.0 and run:

```sh
GITHUB_TOKEN=$(gh auth token) uv run survey collect
uv run survey build     # writes _site/index.html
uv run survey stale     # lists data that may be out of date
```

If a source fails, its old values stay, with the date they were collected.
