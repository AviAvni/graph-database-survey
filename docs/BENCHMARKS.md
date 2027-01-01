# Benchmark workloads

This page describes what the benchmark asks and how answers are checked. It was written before any system was timed. The reasons behind the rules are in the [plan](PLAN.md#5-benchmarks).

## The graph

People who know each other. A program generates it from a fixed seed, so the same size always gives the same files on any machine.

| Size | People | Relationships |
|---|---|---|
| `small` | 10,000 | 100,000 |
| `medium` | 100,000 | 1,000,000 |
| `large` | 1,000,000 | 10,000,000 |

- `people.csv`: `id`, `name`, `age`, `city`
- `knows.csv`: `source`, `target`, `since`

A typical person has fewer than ten relationships and a few have thousands, as in real social networks. Nobody knows themselves, and no pair appears twice in the same direction.

```sh
uv run python -m bench small /tmp/small
```

This writes both files and `cases.json`, which holds the parameters and right answers. It fails if anything differs from [`checksums.json`](../bench/checksums.json).

## The workloads

| Workload | Question | Cases |
|---|---|---|
| Bulk load | Load both files, with an index on the id. The totals must be right. | 1 |
| Lookup | Name, age and city of the person with this id | 1,000 |
| Traversal | How many other people can be reached in at most one, two or three steps, and the sum of their ids | 100 each |
| Filter and aggregate | People and total age per city, for an age range | 20 |
| Shortest path | The smallest number of steps from one person to another, or none | 100 |
| Single writes | Add one person who knows an existing person, each in its own transaction | 1,000 |
| Batched writes | The same for 1,000 people in one transaction | 10 |
| Mixed | Eight clients at once: 40% lookups, 40% one-step traversals, 20% single writes | 4,000 requests |

The exact wording in Cypher is in [`workloads.py`](../bench/workloads.py). A system with another language gets a query with the same meaning.

- **Traversals count people, not paths.** Query languages disagree on whether a path may use a relationship twice. That changes the number of paths but not who can be reached.
- **At least ten of the shortest path cases have no path,** because finding that out is work too.
- **Some systems only look for a shortest path up to a number of steps,** and then cannot tell a longer path from no path. We use the system's own limit or its documented maximum. Where a high limit is costly, the client asks with 4 steps, then 8, then 16. Each system's page says so. The longest shortest path in the `small` cases has six steps.
- **Writes never change the answers of reads.** New people know existing ones, but nobody knows them, so reads can be checked while writes are running.
- **The three write workloads run one after another on the same graph:** single writes, mixed, batched writes. The totals are checked after each one.
- **Checking the totals is not part of a workload.** Some systems stop a query over all relationships of the `medium` graph, for its time, its size or its memory. They are asked for the totals of some people at a time, and the parts are added up.

## The large graph

The workloads are the same as on the other two graphs, and so are the limits: two processors, 4 GB of memory, 20 minutes to load and 120 seconds for a request.

- **A system that needs more memory than it gets has a result too.** The report says so instead of giving a time. Before we call it that, we make sure that our own setup is not the reason.
- **Files may be loaded in several steps** where loading everything at once fails.
- **Totals may be added up from parts,** as on the `medium` graph.
- **These rules were completed after a first attempt** with all systems, on 31 December 2026. In it, ArcadeDB, CozoDB, Dgraph, Grafeo, GraphQLite, HugeGraph and NebulaGraph failed for reasons that were ours: one request with the whole file, one transaction for all relationships, all of them in one Python list, or our own count of the totals.

`uv run python -m bench.run SYSTEM large` runs this part.

## More clients at once

The rules were written before any system was timed.

- **The requests are those of the mixed workload,** from 1, 4, 16 and 64 clients at once. Each client sends its next request as soon as it has the last answer.
- **Each number of clients runs for a fixed time:** 3 seconds that do not count, then 10 that do. All answers are checked, and so are the totals after each number of clients.
- **Clients of a server are separate processes,** each started afresh. Threads of one Python program take turns, so they could be slower than the database. An embedded system is part of the program, so its clients are threads of that program.
- **The clients are as light as we can make them.** They use the official compiled part of the client library where there is one, and requests do not pass through Docker's proxy. In the first trial, on 31 December 2026, neither was so, and our clients were the limit of both servers from 16 clients on.
- **We show what set the limit.** We record how much of its two processors the database used, and how busy the whole machine was. If the database had processor time left while the machine had none, our clients were the limit, and the report says so instead of giving a rate. This is decided over all passes: it counts if it happened in half of them or more.
- **Limits on the number of clients or waiting requests are raised** if the documentation of the system says how, and its page then says so. Otherwise, a refused request makes that number of clients a failure.
- The report shows requests per second, the middle time and the 99th percentile.

`uv run python -m bench.run SYSTEM medium --suite clients` runs this part.

## Vector search and relationships

The rules were written before any system was timed on GitHub's machines, and changed once, as described below.

This part is for systems whose own project makes the vector index. AgensGraph, Apache AGE, DuckPGQ and GraphQLite are left out, because there the index would come from another project that is installed next to them. That says nothing about how well the two work together.

Every person of the same graph gets a vector of 128 numbers. A program makes it from a topic, a part of that topic and some noise, so that people form groups. Vectors from a language model form groups as well, but real ones may be easier or harder to search. `uv run python -m bench.vectors medium FOLDER` writes them.

| Workload | Question | Cases |
|---|---|---|
| Nearest | The ten people whose vectors point most nearly the same way as this one, by the index | 300 |
| Nearest, then whom they know | The same ten, how many different people they know, and the sum of those people's ids | 300 |
| Known, then nearest | Of all people that this person reaches in at most two steps, the ten nearest to a vector | 300 |

- **Systems are compared at the same quality.** An index misses some of the right people, and searching more widely finds more of them but takes longer. Defaults differ a lot, so all systems start with a width of ten people and try the same wider ones. An index that is divided into lists starts with one list. Each is timed twice: with the first width that finds at least 95% of the right people over all questions, and with the first that finds 99%. The report shows those widths, the part that was found, and what the default finds.
- **Some systems have no setting for the width of one search.** They are asked for more people than ten, and the query keeps the ten nearest.
- **Everything but the choice of the nearest is checked exactly.** Whoever the index finds, the people they know must be right. The third question does not need the index, and its answers must be exactly right.
- **This rule was changed after the first trial,** on 31 December 2026. Systems had started with their own default and only searched more widely. LadybugDB's default finds all of the right people, so it was timed doing more than was asked, while the default of FalkorDB happened to find just over 95%. The second level was added for the same reason. After the second trial, the width was chosen by the timed questions themselves. A hundred others had been too few: a search that found 95% for them found 92.5% for the timed ones.
- **No question is repeated word for word.** In every round the vectors are multiplied by another whole number. That keeps their direction, and so the right answers, but no answer can come from a cache. Without it, NornicDB answered from its cache of results, in 0.8 ms instead of about 10.
- **The questions are repeated without timing them until they no longer get faster,** in blocks of ten seconds and for at most 90 seconds. With a fixed ten seconds, Neo4j was still getting faster, and answered the harder question sooner than the easier one.
- Other settings of the index keep their defaults, and the report names them.
- Loading includes adding the vectors and building the index.

`uv run python -m bench.run SYSTEM medium --suite vectors` runs this part.

## A real social network

The questions about Pokec run on real data: a social network in Slovakia, [anonymised and published by Stanford](https://snap.stanford.edu/data/soc-Pokec.html). Two older benchmarks use it. ArangoDB's [nosql-tests](https://github.com/weinberger/nosql-tests) came first, and Memgraph's [mgbench](https://github.com/memgraph/memgraph/tree/master/tests/mgbench) added more questions. Of the 60 queries in mgbench, 36 are different, and we ask those 36 in our own words ([`pokec.py`](../bench/pokec.py)). No code or text was copied from either.

**Data.** [`pokec_data.py`](../bench/pokec_data.py) downloads two files and checks their checksums. The data comes without a licence, so it is neither in this repository nor in our releases. `small` is the first 10,000 people with 121,716 friendships, and `medium` the first 100,000 with 1,768,515. Those are the same graphs as in mgbench. People who have not given their age have the age 0. The labels and properties are those of our generated graph, so every system loads both in the same way. That needs two things which Pokec does not have: a name, made from the id, and a year for each friendship, which is the year in which the first of the two people registered.

**Differences from mgbench.** Where mgbench returns whole nodes, we name the properties, because drivers turn nodes into very different things. We run one client and not several, with the limits and the warm-up of our other workloads. So the times cannot be compared with published results of mgbench.

**Right answers.** They are worked out without a database, and the tests compare that with listing every path in small random graphs.

- As in Cypher, no friendship appears twice on a path. That matters for three and four steps. A system that counts differently needs a query that follows this rule.
- Where one of several answers is enough, as for one shortest path, any right one is accepted. Every step of a path is checked.
- After each kind of write, what it changed is counted.

**What a system may do differently.** Every system answers the same questions, in the query language or interface that its project offers.

- A system with a fixed schema creates what the writes need before the first of them, such as a table for guests. That is not timed.
- Where a query language lacks a small step, the program that asks may do it, such as counting the groups that came back. That time counts, and the page of the system says so.
- A question that a system cannot answer by itself is marked as not supported, with the reason. Examples are a shortest path on which everybody has to be an adult, where the search takes no such condition, and a node with seven labels, where a node has only one.

**Timing.** As described below, except that a round of questions which takes longer than two minutes is not repeated, and one that takes longer than ten minutes is stopped.

NornicDB keeps the answer to a question and returns it when it is asked again. For reading, the report shows how long it took the first time, and for the other systems the later times. The five questions that name no person are the same every time, so for them only the very first answer counts as the first time.

## When a workload counts as not supported

The same rules apply to every system:

- **The database has to find the answer.** The client may add up, sort or count what one query returns, and may raise a limit on the steps, but it may not walk the graph itself.
- **A write is one transaction.** If adding a person and their relationship takes two statements that can succeed one without the other, the write is not supported. The same goes for a batch of 1,000.
- **The mixed workload includes writes,** so it is not supported if single writes are not.
- Each system's page gives the reason, and which part of the work is done outside the database.

## The index on the id

Every system gets an index on the id, or stores people by it, and every query that starts from one person has to use it. Some systems only do so with a certain wording, so the wording differs where that is needed, and the system's page says how. To find queries that read all people instead, compare the lookups on the `small` and the `medium` graph: with an index, ten times as many people make little difference. That check found OverGraph and Kuzu on 28 December 2026, and both were timed again.

One exception is left. When Kuzu adds a batch, it finds the people they know by reading all people, so its batched writes take about four times as long on the `medium` graph. We tried five other ways to write the batch. Four were slower on both graphs, and one was slower on the small graph and slightly faster on the medium one.

## The right answers

The answers are worked out from the generated graph, without any database ([`reference.py`](../bench/reference.py)). The tests compare that code with a second method that lists every path in small random graphs. On the `small` graph, Neo4j 2026.11.0 also gave the same answers to all read cases and the same totals after loading, single writes and batched writes. Neo4j is not one of the pilot systems.

An answer must be equal to the expected one. One wrong answer makes the workload a failure for that system and size, and no time is shown for it.

## Timing

- **First pass:** every case once, right after loading and after the workloads before it.
- **Warm:** the same cases are then repeated for ten seconds without timing them, and after that timed again, up to three times. Systems written in Java need this, because Java compiles code while it runs.
- A round of questions that takes longer than ten minutes is not repeated, and its own times count. One that takes longer than 30 minutes is stopped and reported as too slow.
- Writes are timed once, because repeating them would change the graph.
- One client sends one request at a time, except in the mixed workload. The time runs from sending the request to having the answer in Python.
- Every system gets two processors and 4 GB of memory. An embedded system shares them with the program that asks, while a server's client runs outside them on the same machine.
- A request that takes more than 120 seconds, or a load of more than 20 minutes, is stopped and reported.
- Only these limits count. Where a client, loader or server gives up sooner by itself and has a setting for it, the adapter raises its limit, as for the clients of SurrealDB and Samyama, the loader of FalkorDB and the server of HugeGraph.
- If the image of a system cannot be downloaded, the download is tried again up to three times. That says nothing about the system.

On the `small` graph every workload that a system supports has to finish. On `medium` a workload may run into these limits. If that happens in even one pass, the report shows the reason and the number of passes instead of a time. A wrong answer is never published as either, so somebody has to look at it.

## Settings

- Each system runs with its documented defaults. The exceptions are memory settings that do not fit in the 4 GB which every system gets: the Java heaps of HugeGraph and JanusGraph, and the cache of Dgraph's server. Time limits shorter than ours are raised too, as described above.
- Writes are timed twice: with the defaults, and with every commit synced to disk before it is confirmed. A system that cannot do that is marked as such. The defaults differ a lot in what a power loss can destroy, so the two are never mixed in one table.

### Checking what is synced

`uv run python -m bench.syncs SYSTEM FOLDER` watches a system while it adds people one at a time (99, or fewer with `--writes`) and counts how often it tells the disk to sync. Every system that is described as syncing its commits did so at least once per commit, and those described as not doing it did not.

GraphQLite is in between. By default it syncs its files at each commit, but not the folder they are in, and SQLite [says](https://www.sqlite.org/pragma.html#pragma_synchronous) that a power loss can then still undo the commit. So it counts as syncing only with the setting that adds this.

This check needs Docker and is run by hand, when a system is added or its version changes.

## Which machines the times come from

GitHub gives every job another machine. On 27 December 2026, FalkorDB, Relate and Neo4j each ran ten times on the `small` graph, and the slowest run was between 32% and 278% above the fastest. Most of that came from the processor. In all runs of that day, two runs of the same system typically differed by 31% on different processor models, and by 3% on the same model.

GitHub does not let us choose a processor, so the [`timings`](../.github/workflows/timings.yml) workflow starts many jobs, and each one stops at once unless it got an **AMD EPYC 7763**, the most common model that day. The first ten or more machines that have it each run **every system that is not skipped, one after another**. That is called a pass. Each machine starts with another system, so that none is always first or last.

`uv run python -m bench.times RESULTS` then writes the middle one of the passes, the lowest and the highest to `data/times/small/` or `data/times/medium/`. It refuses results from another processor, from machines of different sizes, from fewer than ten passes, with a wrong answer, or with a setup that changed between passes.

**The size of the machine matters too.** GitHub gives private repositories machines with two processors, and public ones machines with four. The database gets two in both cases, but on the larger machine the client of a server has processors of its own. So times from the two sizes are never mixed. The published ones come from machines with four.

**A result is even** if the highest pass is at most 10% above the lowest. The report shows uneven results too, but marks them and shows their range. The machines are shared with other customers of GitHub, so the same processor does not make every result even. In the round of 28 December 2026, with ten passes, 171 of 314 results were even on the `small` graph and 105 of 303 on the `medium` one. Half of all results differed by about 9% or less on the small graph and by about 14% or less on the medium one. The most uneven result differed by 90% and by 110%.

froGQL and Omnigraph are skipped for now, because they took 62 of the 148 minutes of a pass in an earlier round. [`data/skipped.json`](../data/skipped.json) says why they are slow. The `benchmark` workflow skips them too, unless their own files change. Both can still be started by hand, by name.

The workflow is started by hand, because one round takes about 13 hours of machine time on the `small` graph and about 36 on the `medium` one, 82 on the `large` one, 27 for many clients and 22 for vector search. When a new version of a system is out, its old times disappear from the report until it is timed again.

### New versions

On the 3rd of each month, the [`new-versions`](../.github/workflows/new-versions.yml) workflow looks for systems whose newest version has not been timed. It changes their adapters, checks every answer on the `small` graph, times them on both graphs, and proposes the result as a pull request. Nothing is published before somebody has merged it.

- **TuGraph is timed along with them as a control,** because its times are among the most even. If its new times are typically more than 10% away from the published ones, GitHub's machines have changed. The run then fails, because new and old times could not be compared.
- **Some adapters need a person:** those that check files they download, and those of systems whose image has a version number of its own. The run names them.
- **A new version can change a default.** The descriptions in the adapter are not checked by the run, so the pull request reminds the reader to.

## What the report shows

- [`data/bench/`](../data/bench) has one file per system: what worked, what did not and why, and how the system was set up.
- [`data/times/`](../data/times) has one file per system and graph size with its times. The Timings page keeps servers and embedded systems apart, and writes that are synced to disk apart from those that are not. It has no ranking and no combined score.
- Every run on GitHub compares what it found with those files and fails if anything differs. It runs when the benchmark changes, and once a month.
- After a change, `uv run python -m bench.record RESULTS` updates the files from the results of a run, and the change is reviewed in a pull request.
- [`data/not_measured.yaml`](../data/not_measured.yaml) lists the systems that are not measured, and why. Most of the code of Memgraph and TuringDB has another licence than the one that forbids it ([Memgraph](https://github.com/memgraph/memgraph/blob/v3.15.0/licenses/MEL.pdf), [TuringDB](https://github.com/turing-db/turingdb/blob/main/licenses/TEL.txt)). Leaving them out says nothing about how they perform.
