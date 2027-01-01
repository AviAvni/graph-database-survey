# Graph Database Survey

A comparison of 37 graph databases: popularity, activity, lines of code, licences, features, architecture and benchmarks. It is generated from data in this repository and kept current by CI.

**Status:** popularity, activity, trends, code size and licences are collected every week. The features of all 37 systems have been assessed from their documentation, checked a second time, and where possible confirmed by running the system. The [benchmark](docs/BENCHMARKS.md) runs 33 of them in CI and shows which workloads each one gets right, and for 30 of them how long they took on two graphs, of 100,000 and 1,000,000 relationships. See the [plan](docs/PLAN.md).

**[Read the report](https://aviavni.github.io/graph-database-survey/)**. To build it yourself, run `uv run survey build` and open `_site/index.html`.

## Corrections

If something about a system is wrong, please [open an issue](../../issues/new) with a link that shows it. The same rule applies to every project, including FalkorDB. To change the data yourself, see [Editing the survey data](docs/DATA.md).

## Who makes this

The maintainer works on FalkorDB, one of the systems compared. The plan describes the [safeguards](docs/PLAN.md#7-fairness-and-legal-points). The projects have not reviewed their entries or how we set up their systems, and nobody outside FalkorDB has reviewed FalkorDB's yet. Reviews are welcome.

## Licence

The code, data and text are under the [MIT licence](LICENSE). Passages quoted from a project's documentation in `systems/`, and the logos in `logos/`, belong to that project. The font in `templates/fonts/` is Archivo, under the [SIL Open Font License](templates/fonts/OFL.txt).
