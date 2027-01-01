# Plan: a graph database survey that keeps itself current

Status: phases 1, 2 and 4 are built. The features of all 37 systems have been assessed. The benchmark of phases 3 and 5 runs 33 systems. The report shows which workloads each one gets right, and how long 31 of them took on the small and the medium graph. They have also been timed on the large graph, with many clients at once, and those with a vector index of their own on vector search. The report is on [GitHub Pages](https://aviavni.github.io/graph-database-survey/). Dated editions are published every month from January 2027.
Repository facts in this document were read on 2026-12-27, those of Oxigraph and capillary on 2026-12-31, and those of TerminusDB on 2027-01-01.

## 1. Goal

Compare 37 graph databases from several angles, from popularity and code size to licences, features and measured performance. The report is generated from data in this repository and refreshed by CI.

Principles:

- **Several comparisons, no overall winner.** Each comparison stands alone. They are never combined into one score.
- **Everything is traceable.** A number links to the run or API that produced it. A feature claim links to its documentation, with the version and date checked.
- **Unknown is a valid answer.** Missing information is shown as unknown, never as "no" or 0.

**Disclosure:** the maintainer of this survey works on FalkorDB, one of the systems compared. Section 7 lists the safeguards.

## 2. Systems

| System | How it runs | Query language | Licence | Stars | Last commit |
|---|---|---|---|---:|---|
| [SurrealDB](https://github.com/surrealdb/surrealdb) | embedded, server | SurrealQL, GraphQL, GQL, SQL dialects | BSL-1.1 | 33,487 | 2026-11-17 |
| [Dgraph](https://github.com/dgraph-io/dgraph) | server | DQL, GraphQL | Apache-2.0 | 21,871 | 2026-12-19 |
| [Neo4j](https://github.com/neo4j/neo4j) | embedded, server | Cypher | GPL-3.0 (community) | 17,638 | 2026-12-08 |
| [ArangoDB](https://github.com/arangodb/arangodb) | server | AQL | BSL-1.1 | 14,317 | 2026-12-24 |
| [HydraDB](https://github.com/hydra-db/hydradb) | server | Cypher subset, GQL | Elastic-2.0 | 13,149 | 2026-12-25 |
| [NebulaGraph](https://github.com/vesoft-inc/nebula) | distributed server | nGQL, Cypher-compatible | Apache-2.0 | 12,507 | 2026-09-08 |
| [FalkorDB](https://github.com/FalkorDB/FalkorDB) | server | Cypher | SSPL-1.0 or AGPL-3.0 | 10,590 | 2026-12-27 |
| [HelixDB](https://github.com/HelixDB/helix-db) | embedded, server | own SDK queries, Cypher subset, SQL | Apache-2.0 | 6,411 | 2026-12-24 |
| [JanusGraph](https://github.com/JanusGraph/janusgraph) | embedded, server | Gremlin | Apache-2.0 | 5,877 | 2026-10-28 |
| [OrientDB](https://github.com/orientechnologies/orientdb) | embedded, server | SQL dialect, Gremlin | Apache-2.0 | 5,006 | 2026-12-26 |
| [Apache AGE](https://github.com/apache/age) | PostgreSQL extension | Cypher within SQL | Apache-2.0 | 4,987 | 2026-11-23 |
| [Memgraph](https://github.com/memgraph/memgraph) | server | Cypher | BSL-1.1 and Memgraph Enterprise | 4,715 | 2026-12-24 |
| [TypeDB](https://github.com/typedb/typedb) | server | TypeQL | MPL-2.0 | 4,560 | 2026-12-27 |
| [CozoDB](https://github.com/cozodb/cozo) | embedded, server | Datalog | MPL-2.0 | 4,162 | 2024-12-04 |
| [Kuzu](https://github.com/kuzudb/kuzu) | embedded | Cypher | MIT | 4,026 | 2025-10-10, archived |
| [Omnigraph](https://github.com/ModernRelay/omnigraph) | embedded, server | own language (`.gq`) | MIT | 3,606 | 2026-12-27 |
| [TerminusDB](https://github.com/terminusdb/terminusdb) | server | WOQL, GraphQL | Apache-2.0 | 3,520 | 2026-12-31 |
| [Apache HugeGraph](https://github.com/apache/hugegraph) | server | Gremlin, Cypher | Apache-2.0 | 3,243 | 2026-12-27 |
| [Oxigraph](https://github.com/oxigraph/oxigraph) | embedded, server | SPARQL | Apache-2.0 or MIT | 2,146 | 2026-12-29 |
| [LadybugDB](https://github.com/LadybugDB/ladybug) | embedded | Cypher | MIT | 2,048 | 2026-12-25 |
| [TuGraph](https://github.com/TuGraph-family/tugraph-db) | server | Cypher, GQL | Apache-2.0 | 1,764 | 2026-05-11 |
| [AgensGraph](https://github.com/skaiworldwide-oss/agensgraph) | server, a PostgreSQL fork | openCypher, GQL, SQL | Apache-2.0 | 1,523 | 2026-10-29 |
| [ArcadeDB](https://github.com/ArcadeData/arcadedb) | embedded, server | SQL dialect, Cypher, Gremlin, GraphQL | Apache-2.0 | 1,320 | 2026-12-27 |
| [Relate](https://github.com/relatedb/relate) | embedded, server | Cypher | Apache-2.0 | 970 | 2026-12-26 |
| [NornicDB](https://github.com/orneryd/NornicDB) | server, embedded in Go | Cypher, GraphQL | MIT | 950 | 2026-12-26 |
| [Grafeo](https://github.com/GrafeoDB/grafeo) | embedded, server | GQL, Cypher, Gremlin, SPARQL, others | Apache-2.0 | 903 | 2026-12-26 |
| [LatticeDB](https://github.com/jeffhajewski/latticedb) | embedded | Cypher | MIT | 772 | 2026-12-27 |
| [GraphQLite](https://github.com/colliery-io/graphqlite) | SQLite extension | Cypher | MIT | 551 | 2026-12-10 |
| [DuckPGQ](https://github.com/cwida/duckpgq-extension) | DuckDB extension | SQL/PGQ | MIT | 525 | 2026-12-24 |
| [Samyama](https://github.com/samyama-ai/samyama-graph) | embedded, server | Cypher, SPARQL | Apache-2.0 | 202 | 2026-12-24 |
| [TuringDB](https://github.com/turing-db/turingdb) | embedded, server | Cypher | BSL-1.1 and TuringDB Enterprise | 194 | 2026-12-23 |
| [SparrowDB](https://github.com/ryaker/SparrowDB) | embedded | Cypher | MIT | 85 | 2026-10-09 |
| [OverGraph](https://github.com/bhensley5/overgraph) | embedded | GQL | Apache-2.0 or MIT | 68 | 2026-11-27 |
| [TurboLynx](https://github.com/turbolynx-dslab/TurboLynx) | embedded | Cypher | MIT | 41 | 2026-08-18 |
| [froGQL](https://github.com/pleiad/frogql) | embedded | GQL | MIT | 16 | 2026-12-23 |
| [IssunDB](https://github.com/IssunDB/issun-db) | embedded, server | Cypher | Apache-2.0 or MIT | 11 | 2026-11-11 |
| [capillary](https://github.com/MiraBuildsAI/capillary) | embedded | Cypher | MIT | 2 | 2026-12-31 |

The evidence for how each system runs, its query languages and its licence is in [`systems/`](../systems). "Last commit" is on the default branch.

Archived and dormant projects stay in the report, clearly marked, because people still run them.

### Not included

- **Most RDF stores,** such as [QLever](https://github.com/ad-freiburg/qlever) and [Apache Jena](https://github.com/apache/jena) use a different data model and SPARQL. Oxigraph stands for them in this edition. It gets the same graph as RDF, and has no shortest path query.
- **Inactive projects:** Cayley and IndraDB have had no commits on their default branch for over a year. RyuGraph, another Kuzu fork, has had none since December 2025. RedisGraph was succeeded by FalkorDB.

## 3. What the report will compare

| Comparison | What it shows | Source |
|---|---|---|
| **Popularity** | Stars and their growth, forks, contributors | collected by CI |
| **Activity** | Commits, releases, project age, open and closed issues, archived or dormant status | collected by CI |
| **Trends** | Commits per month and releases over three years, one chart per project. Star history joins once our weekly counts cover enough time | collected by CI |
| **Codebase** | Lines of code by language, split into product, tests and vendored code | counted by CI |
| **Licence** | Licence, whether it is OSI-approved, limits on hosting or commercial use, paid editions | recorded by a person; CI watches for changes |
| **Features** | The checklist below | documentation, confirmed by running the system where possible |
| **Architecture** | Storage design, own or borrowed storage engine, concurrency, distribution, query execution | documentation |
| **Benchmarks** | Load time, query latency, throughput, memory and disk use | measured by this project |

The report also has a page on what changed, a ranking that each reader makes from what matters to them, a one-page profile per system, a guide to choosing by need, and CSV and JSON downloads.

### Feature checklist

| Group | Features |
|---|---|
| Data model | Property graph, RDF, typed schema, constraints, nested and list values, temporal and spatial types |
| Querying | openCypher, GQL, other languages, variable-length paths, shortest paths, user-defined functions, built-in graph algorithms |
| Search and AI | Vector index, full-text index, combined graph and vector queries, MCP server |
| Storage | On-disk, in-memory, object storage, property indexes, time travel, branching |
| Transactions | ACID transactions, isolation level, concurrent writers, durability settings |
| Running it | Embedded, server, container image, Linux, macOS, Windows, WebAssembly, managed cloud |
| Scaling | Read replicas, automatic failover, sharding, distributed queries |
| Operations | Online backup, bulk import, export, metrics, query plans, slow-query log |
| Security | Authentication, role-based access, encryption in transit, encryption at rest, audit log |
| Integration | Bolt, HTTP API, official client languages, command line, visual interface, change stream |

Each entry is **yes**, **partial**, **paid edition only**, **no** or **unknown**, or a value such as an isolation level. The report can be filtered by embedded or server, since a missing cluster feature means little for an embedded library.

```yaml
vector_index:
  value: yes                # yes | partial | paid | no | unknown
  version: "1.2.3"
  checked: 2027-01-10
  evidence: https://example.org/docs/vector
  confirmed_by_run: false
  note: HNSW, cosine and L2
```

## 4. Collecting the numbers

| Topic | Problem found | Handling |
|---|---|---|
| Lines of code | Kuzu has 585,000 lines of code, but only 172,000 are its own product code. Two-thirds of what looked like TurboLynx code is a bundled optimizer, and much of FalkorDB's is formal proofs. | Use one counting tool at a recorded commit. Sort files with general rules, and correct them per system. Compare product code only, and show the rest. |
| Current version | GitHub's "latest release" is a 2017 alpha for Neo4j and an extension package for Relate. It trails the newest tag for Memgraph and LatticeDB. OverGraph, TurboLynx, ArangoDB and DuckPGQ have no GitHub releases. Tag lists for TypeDB and HugeGraph start with years-old versions. | Each system declares a tag pattern, and the highest matching version wins. TurboLynx has no tags, so it uses the newest commit. DuckPGQ stopped tagging in 2024, so its version is read from DuckDB's extension repository. |
| Default branch | Neo4j's is currently `release/2026.11`, so it is likely to change. | Look it up on every run. |
| Licence | GitHub cannot identify 7 of the 37: FalkorDB, SurrealDB, HydraDB, Memgraph, ArangoDB, JanusGraph and TuringDB. | Record licences by hand. CI flags any change to the licence file. |
| Issues | Closed-issue rates mean little on small projects: LatticeDB has 10 issues in total, FalkorDB 2,462. | Always show the count beside the rate. |

Lines of code describe size, not quality, and part of a product may live in another repository. The report will say so.

## 5. Benchmarks

**Workloads**, each reported separately:

1. bulk load, and size on disk afterwards
2. lookup by indexed property
3. one-, two- and three-hop traversals
4. filtering and aggregation over many nodes
5. shortest path
6. single and batched writes
7. mixed reads and writes with several clients

The exact questions, sizes and checks are in [BENCHMARKS.md](BENCHMARKS.md). Vector search and graph algorithms can follow for the systems that support them.

**Rules**

- Use a graph generated from a fixed seed, at several sizes, so anyone can reproduce it.
- **Check answers before timing.** A wrong or incomplete result is reported as a failure, not a time.
- Use the same machine, CPU and memory limits for everyone. Record version, configuration, durability setting and hardware.
- Report embedded and server systems separately, because server times include network overhead.
- Separate cold and warm runs. Repeat each run, and publish the median, the 95th and 99th percentiles and the spread.
- Show unsupported workloads, timeouts and crashes instead of leaving them out.
- Time writes twice, with the defaults and with every commit synced to disk, because the defaults differ in what a power loss can destroy.
- Start from each project's documented defaults. Publish any tuning, and let every project propose changes on the same terms.
- Check each licence for limits on publishing benchmark results before running it.

**Where they run.** Shared GitHub machines vary in speed. Ten identical runs of three systems differed by 32% to 278%, far above the limit of 10%, mostly because their processors differed. So the published times come only from machines with one processor model, which run every system one after another, at least ten times. Results that still differ by more than 10% are marked. A dedicated machine would be steadier.

## 6. How CI keeps it current

```text
systems/       (features, licences, evidence)   ──┐
data/facts/    (stars, commits, versions, LOC)  ──┼─> validate ─> build ─> report site + CSV/JSON
data/bench/    (benchmark outcomes)             ──┤
data/times/    (benchmark times)                ──┘
```

| Workflow | Runs | What it does |
|---|---|---|
| `validate` | every pull request and change to `main` | Checks file structure and missing evidence, runs the tests, builds the report and attaches it. |
| `collect` | weekly, or by hand | Gathers popularity, activity, versions, licence changes and lines of code. Validates the result and commits it to `main`. |
| `collect`, last step | weekly | Opens, updates or closes one issue per system when a new major or minor version appears, a licence file changes, evidence is over 6 months old, or a link is broken. |
| `probe` | when probes or feature entries change, or by hand | Runs each affected system and confirms the answers that running it can show. |
| `benchmark` | when the benchmark changes, monthly, or by hand | Runs the workloads, checks every answer, and fails if the outcome differs from what the report shows. Raw results are kept for 90 days. |
| `timings` | by hand | Finds at least ten machines with the same processor and runs every system on each. The times are added in a pull request. |
| `new-versions` | monthly, or by hand | Moves the benchmark to the new versions of systems, checks and times them, and proposes the result as a pull request. |
| `publish` | every change to `main` | Publishes the report as a website, with all editions under `editions/`. |
| `edition` | monthly, or by hand | Keeps a snapshot in `data/editions/`, and publishes a release with the data, a list of changes and a copy of the website that no longer changes. |

**What changes without review:** collected facts and editions. **What needs a pull request:** feature entries, licences, new benchmark results and written analysis.

Safeguards:

- If a source fails, CI keeps the last good value, marks its age and reports the failure.
- The same data and date must always produce the same report. The report is never edited by hand.
- Workflows get the minimum permissions they need, and third-party actions are pinned to a commit.
- A dedicated benchmark machine never runs code from outside pull requests.
- `collect` validates its own output, because commits made with GitHub's default token do not start other workflows. It then starts `validate` explicitly.

### Repository layout

```text
systems/            one YAML file per system
features.yaml       checklist and definitions
docs/DATA.md        how to add or correct data
data/               facts, benchmark results and dated history
logos/              logos of the systems, and where they come from
src/                Python: collect, validate, build
bench/              data generator, workloads and one adapter per system
probes/             checks that run a system
templates/  tests/  .github/workflows/  docs/
```

## 7. Fairness and legal points

- **FalkorDB.** Its feature entries and benchmark setup have not been reviewed by anyone outside the project, and the report says so. A review is still welcome. It is one of the two pilot systems, so the benchmark rules, workloads and answer checks are committed before any FalkorDB timing exists.
- **Relate.** It is made by Neo4j, a competitor of FalkorDB, so its entries and setup should be offered to the Relate project for review too.
- **All other systems.** Their entries were written without input from the projects. Each project can be invited to check its own page before publication.
- **Corrections.** Anyone can challenge an entry or result by opening an issue with evidence. The same rule applies to every project, including FalkorDB.

## 8. Phases

Each phase ends with something to review. Work does not continue past a **gate** without approval.

| Phase | Deliverable | Done when |
|---|---|---|
| 0. Plan **(gate)** | This document | The plan is approved. |
| 1. Foundation (built) | Checklist definitions, one file per system, `validate` | CI passes on the real files and fails on deliberately broken ones. |
| 2. First numbers (built) **(gate)** | `collect`, and a first report with popularity, activity, trends, codebase and licences | All versions resolve, repeat runs on the same inputs match, and a simulated outage keeps the old values. |
| 3. Pilot (built) **(gate)** | FalkorDB and Relate: all features and all benchmark workloads | Every feature has evidence, both return the same correct answers, and timing variation has been measured. |
| 4. Features (built) | The other 33 systems, in batches of four | Every entry has evidence or is marked unknown, and each batch is reviewed. |
| 5. Benchmarks (built) | Adapters for the other systems, in batches | Each system passes the answer checks, or its failures are documented. |
| 6. Publication **(gate)** | `publish`, a summary of the findings and `edition` (built) | The site matches the data, and the first edition is tagged. |

FalkorDB and Relate are the pilot. Together they cover a server and an embedded library, and Relate can also run as a server, so both kinds of comparison can be tried out. Phase 3 has two parts: features first, then benchmarks. Phase 4 was done between them, in the same pull request as the first part.

The feature entries come from documentation, and in some cases from source code at the release. Three checks were added before phase 4 was merged:

1. **A second, blind set of answers.** In a random sample of 306 answers, 18 were wrong (5.9%, with a 95% range of 3.8% to 9.1%). The limit was 5%, so all 1,904 were compared. That changed 20 of the 1,445 definite answers and answered 89 of the 459 marked unknown.
2. **Stored passages.** Every answer except `unknown` quotes the passage it rests on. The weekly run reports passages that are no longer on their page.
3. **Running the systems.** Every system with a published build of the described version has a probe. This corrected five answers that reading had missed. LatticeDB and TurboLynx have no such build.

## 9. Open decisions

| # | Question | Proposed default |
|---|---|---|
| 1 | Who reviews the FalkorDB entries and benchmark setup? | Nobody yet. The website was published without this review, and says so. |
| 2 | Is a dedicated benchmark machine available? | Not yet. Until there is one, times come from GitHub's machines with one processor model. |
| 3 | When does the repository become public? | It has been since 28 December 2026. |
