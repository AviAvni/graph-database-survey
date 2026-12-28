# Graph Database Survey

A comparison of 34 graph databases: popularity, activity, lines of code, licences, features, architecture and benchmarks. It is generated from data in this repository and kept current by CI.

**Status:** popularity, activity, trends, code size and licences are collected every week. The features of all 34 systems have been assessed from their documentation, checked a second time, and where possible confirmed by running the system. The [benchmark](docs/BENCHMARKS.md) runs 30 of them in CI and shows which workloads each one gets right, and for most of them how long they took on a small graph. See the [plan](docs/PLAN.md).

To see the report, run `uv run survey build` and open `_site/index.html`, or download the `report` file from the latest [validate run](../../actions/workflows/validate.yml).

## Corrections

If something about a system is wrong, please [open an issue](../../issues/new) with a link that shows it. The same rule applies to every project, including FalkorDB. To change the data yourself, see [Editing the survey data](docs/DATA.md).

## Who makes this

The maintainer works on FalkorDB, one of the systems compared. The plan describes the [safeguards](docs/PLAN.md#7-fairness-and-legal-points). The projects have not reviewed their entries or how we set up their systems, and nobody outside FalkorDB has reviewed FalkorDB's yet. Reviews are welcome.

## Licence

The code, data and text are under the [MIT licence](LICENSE). Passages quoted from a project's documentation in `systems/` belong to that project.
