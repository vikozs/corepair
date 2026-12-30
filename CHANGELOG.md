# Changelog

## [0.2.0] - 2026-12-30

Some numbers change with this version. Rerun counts and cost cases that were made with 0.1.0.

### Counting

- Control-plane nodes are exempt only with a `NoSchedule` or `NoExecute` taint, with or without a worker label.
- `PreferNoSchedule` does not make an infra node exempt.
- The binding resource is decided before rounding to whole nodes.
- `plan --unit bare_metal` counts bare-metal units, with `--max-cores-per-unit` for a core cap.

### Measuring

- All Kubernetes quantities are read; an unknown one is an error and not zero.
- Pods of a workload are summed one by one, so a rolling update no longer distorts the total. Sidecars, init
  containers, pod-level requests and pod overhead count the way the scheduler counts them.
- Standalone ReplicaSets keep their name, and static pods are separate workloads.
- Workloads without usage data stay unmeasured. The report says so, JSON has `null`, and the overcommit ratio covers
  only measured workloads. An empty answer from Prometheus is an error.
- `PROM_TOKEN` is sent over https or to localhost only. New option `--ca-file`.
- Snapshots are checked when they are read.

### Planning and cost

- `plan --snapshot-in` starts from the workloads that already run. The option used to be ignored.
- `--node-vcpu` and `--node-memory-gib` override the plan one by one.
- `plan --basis usage` counts workloads without usage by their requests, and says so.
- A first purchase in a later year gets the first-year discount, not the renewal discount.
- `prepaid` changes the net present value. It used to have no effect.
- The workbook follows the same commitment rules as the command line, with separate growth and renewal cells for each
  term. Text from the pricing file is never written as a formula.
- Shares of the saving are shown only when every component is a saving.

### Input and output

- Missing, misspelt, duplicate and non-numeric fields in the plan and pricing files are errors with the name of the
  field. Placeholders are found in every field.
- Remarks go to stderr, so `measure --json` prints only JSON.
- Errors are one line and exit with 2. Exit code 1 means only that `audit --fail-on-findings` found something.
