"""Command line interface."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone

from . import __version__, collect, licensing, report, scenarios
from .config import UNITS, load_plan, load_pricing
from .models import NodeShape, SubscriptionModel
from .scenarios import Layer

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2

# What a platform runs for itself. Planned nodes make room for its daemons in
# the capacity held back from every node, so it is not counted as an application.
SYSTEM_NAMESPACE_RE = re.compile(r"(?:openshift|kube)(?:-.*)?")


def _p(msg: str = "") -> None:
    print(msg)


def _note(msg: str) -> None:
    """Remarks go to stderr, so that stdout holds only the result."""
    print(f"# {msg}", file=sys.stderr)


def _nodes_or_error(nodes: list) -> list:
    if not nodes:
        raise ValueError("there are no nodes to count")
    return nodes


# ------------------------------------------------------------------ measure


def cmd_measure(a) -> int:
    if a.snapshot_in:
        if a.prometheus or a.snapshot_out:
            raise ValueError("--snapshot-in reads a finished measurement; it cannot be combined "
                             "with --prometheus or --snapshot-out")
        nodes, demands, meta = collect.load_snapshot(a.snapshot_in)
        _note(f"loaded snapshot from {a.snapshot_in} ({meta.get('taken_at', 'unknown time')})")
    else:
        # Checked first: collecting from a large cluster takes a while.
        prom = (collect.Prometheus(a.prometheus, insecure=a.insecure, ca_file=a.ca_file)
                if a.prometheus else None)
        nodes = collect.collect_nodes()
        demands = collect.collect_requests()
        if prom:
            demands = collect.merge_usage(demands, collect.collect_usage(prom, a.window))
        else:
            _note("no --prometheus given: requests only, no usage. Overcommit cannot be "
                  "measured without it.")
        if a.snapshot_out:
            collect.save_snapshot(a.snapshot_out, nodes, demands,
                                  {"taken_at": datetime.now(timezone.utc).isoformat(),
                                   "window": a.window, "tool": f"corepair {__version__}"})
            _note(f"snapshot written to {a.snapshot_out}")

    _nodes_or_error(nodes)
    count = licensing.count_cluster(nodes, a.vcpu_per_unit)
    tot = licensing.totals(demands)

    def rounded(value):
        return None if value is None else round(value, 2)

    if a.json:
        print(json.dumps({
            "core_pairs": count.core_pairs,
            "subscribed_nodes": len(count.subscribed_nodes),
            "subscribed_vcpu": count.subscribed_vcpu,
            "rounding_waste_vcpu": count.rounding_waste_vcpu,
            "cpu_request_vcpu": rounded(tot.cpu_request_vcpu),
            "cpu_usage_vcpu": rounded(tot.cpu_usage_vcpu),
            "mem_request_gib": rounded(tot.mem_request_gib),
            "mem_usage_gib": rounded(tot.mem_usage_gib),
            "workloads": tot.workloads,
            "measured_workloads": tot.measured_workloads,
        }, indent=2))
        return EXIT_OK

    _p(report.markdown_summary(count, tot, None))
    return EXIT_OK


# -------------------------------------------------------------------- audit


def cmd_audit(a) -> int:
    nodes = (collect.load_snapshot(a.snapshot_in)[0] if a.snapshot_in
             else collect.collect_nodes())
    count = licensing.count_cluster(_nodes_or_error(nodes), a.vcpu_per_unit)

    _p(f"Subscribed nodes : {len(count.subscribed_nodes)} / {len(count.assessments)}")
    _p(f"Core-pairs       : {count.core_pairs}")
    _p(f"Rounding waste   : {count.rounding_waste_vcpu} vCPU paid for but not present")
    _p()

    findings = 0
    bad = count.unlabelled_infra_candidates()
    if bad:
        findings += len(bad)
        _p("FINDING  infra nodes without an infra taint (application pods can still land "
           "here, so the exemption does not apply):")
        for x in bad:
            _p(f"  - {x.node.name}: {x.core_pairs} core-pairs would be released by tainting it")
        _p()

    odd = [x for x in count.subscribed_nodes if x.node.vcpu % a.vcpu_per_unit]
    if odd:
        findings += len(odd)
        _p(f"FINDING  node sizes that are not a multiple of {a.vcpu_per_unit} vCPU. Rounding "
           "is per node, so the remainder is paid for and unusable:")
        for x in odd:
            waste = x.core_pairs * a.vcpu_per_unit - x.node.vcpu
            _p(f"  - {x.node.name}: {x.node.vcpu} vCPU -> {x.core_pairs} core-pairs "
               f"({waste} vCPU wasted)")
        _p()

    shapes = {(x.node.vcpu, x.node.memory_gib) for x in count.subscribed_nodes}
    if len(shapes) > 1:
        _p("NOTE     workers are not uniform: " +
           ", ".join(f"{v}vCPU/{m:.0f}GiB" for v, m in sorted(shapes)) +
           ". Mixed shapes make the licence count harder to predict as the estate grows.")
        _p()

    masters = [x.node.name for x in count.subscribed_nodes if x.node.is_control_plane]
    if masters:
        _p("NOTE     control-plane nodes without a NoSchedule taint run application pods and are "
           "subscribed: " + ", ".join(masters) + ".")
        _p()

    if not findings:
        _p("No subscription-count findings.")
    return EXIT_FINDINGS if findings and a.fail_on_findings else EXIT_OK


# --------------------------------------------------------------------- plan


def _basis(w, basis: str) -> tuple[float, float, bool]:
    """(millicores, MiB, measured) for a workload. Without a measurement the request counts."""
    if basis == "request":
        return w.total_cpu_request_m, w.total_mem_request_mib, True
    cpu, mem = w.total_cpu_usage_m, w.total_mem_usage_mib
    return (w.total_cpu_request_m if cpu is None else cpu,
            w.total_mem_request_mib if mem is None else mem,
            cpu is not None and mem is not None)


def cmd_plan(a) -> int:
    plan = load_plan(a.plan)
    shape = NodeShape(a.node_vcpu or plan.shape.vcpu,
                      a.node_memory_gib or plan.shape.memory_gib)
    model = SubscriptionModel("plan", a.unit, 0.0, vcpu_per_unit=a.vcpu_per_unit,
                              max_cores_per_unit=a.max_cores_per_unit)
    if a.max_cores_per_unit and a.unit != "bare_metal":
        raise ValueError("--max-cores-per-unit applies to --unit bare_metal")
    unit_name = "Bare-metal units" if a.unit == "bare_metal" else "Core-pairs"

    running = []
    if a.snapshot_in:
        measured = collect.load_snapshot(a.snapshot_in)[1]
        running = [w for w in measured if not SYSTEM_NAMESPACE_RE.fullmatch(w.namespace)]
        _note(f"starting from {len(running)} workloads in {a.snapshot_in}; "
              f"{len(measured) - len(running)} in kube and openshift namespaces are left out")

    rows = [("(running now)", running)] if a.snapshot_in else []
    rows += [(wave, running + plan.cumulative_through(wave)) for wave in plan.waves]
    if not any(demand for _, demand in rows):
        raise ValueError(f"{a.plan} has no applications to plan for")

    _p(f"# Node shape: {shape.vcpu} vCPU / {shape.memory_gib:g} GiB\n")
    _p("| Through wave | Apps | CPU vCPU | Mem GiB | Nodes (cpu) | Nodes (mem) | "
       f"Binding | Nodes | {unit_name} |")
    _p("|---|---|---|---|---|---|---|---|---|")

    units = 0
    unmeasured = 0
    for wave, demand in rows:
        needs = [_basis(w, a.basis) for w in demand]
        cpu = sum(n[0] for n in needs) / 1000.0
        mem = sum(n[1] for n in needs) / 1024.0
        unmeasured = sum(1 for n in needs if not n[2])
        s = licensing.size_cluster(cpu, mem, shape, headroom_pct=a.headroom,
                                   ha_spare_nodes=a.ha_spare)
        units = licensing.units_for_sizing(s, model)
        _p(f"| {report.cell(wave)} | {len(demand)} | {cpu:.1f} | {mem:.0f} | {s.nodes_for_cpu} | "
           f"{s.nodes_for_memory} | {s.binding_resource} | {s.nodes} | {units} |")

    _p()
    _p(f"{unit_name} at full build-out: **{units}**")
    _p()
    if unmeasured:
        _p(f"{unmeasured} of {len(rows[-1][1])} workloads have no measured usage; their requests "
           "are used instead, so this is higher than a full measurement would give.")
        _p()
    _p("Each row is cumulative: it is what you need in place *by* that wave, which is "
       "what you should be buying then - not at the start.")
    return EXIT_OK


# --------------------------------------------------------------------- cost


def cmd_cost(a) -> int:
    pricing = load_pricing(a.pricing)
    model = pricing.model(a.model)
    short = pricing.term(a.short_term)
    long = pricing.term(a.long_term)

    results = [
        scenarios.run_scenario(f"All {a.units} units, {short.name()}", model,
                               [Layer("all", a.units, short)], a.horizon),
        scenarios.run_scenario(f"All {a.units} units, {long.name()}", model,
                               [Layer("all", a.units, long)], a.horizon),
    ]

    if a.base_units:
        if a.base_units > a.units:
            raise ValueError(f"--base-units {a.base_units} is more than --units {a.units}")
        if a.growth_start_year > a.horizon:
            raise ValueError(f"--growth-start-year {a.growth_start_year} is after the horizon "
                             f"of {a.horizon} years")
        growth = a.units - a.base_units
        layers = [Layer("stable base", a.base_units, long)]
        if growth:
            layers.append(Layer("growth", growth, short, start_year=a.growth_start_year))
        results.append(scenarios.run_scenario(
            f"Blended: {a.base_units} on {long.name()}, {growth} on {short.name()} "
            f"from year {a.growth_start_year}", model, layers, a.horizon))

    attribution = scenarios.attribute_savings(model, a.units, short, long, a.horizon)

    _p(report.markdown_scenarios(results, attribution, pricing.currency,
                                 pricing.discount_rate_pct))

    if a.sensitivity:
        lo, hi = sorted(a.sensitivity)
        _p("### Sensitivity to quantity")
        _p()
        _p(f"| Units | Total {report.cell(pricing.currency)} over {a.horizon}y |")
        _p("|---|---|")
        for u, c in scenarios.sensitivity(model, long, a.horizon, list(range(lo, hi + 1))):
            _p(f"| {u} | {c:,.0f} |")
        _p()
        _p("Compare the spread of this column against the saving from the longer term "
           "above. Quantity is usually the larger lever, and it is the one that "
           "right-sizing actually moves.")

    if a.xlsx:
        report.write_xlsx(a.xlsx, currency=pricing.currency, model=model, short=short,
                          long=long, units=a.units, horizon=a.horizon,
                          discount_rate_pct=pricing.discount_rate_pct)
        _p()
        _p(f"Workbook written to {a.xlsx} (live formulas - change the shaded inputs).")
    return EXIT_OK


# --------------------------------------------------------------------- main


def _at_least(minimum: float, kind=int):
    """An argparse type for a number with a lower limit."""
    def parse(text: str):
        try:
            value = kind(text)
        except ValueError:
            value = math.nan
        if not math.isfinite(value) or value < minimum:
            what = "a whole number" if kind is int else "a number"
            raise argparse.ArgumentTypeError(f"{text!r} is not {what} of at least {minimum:g}")
        return value
    return parse


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="corepair",
        description="Turn measured cluster demand into a defensible OpenShift "
                    "subscription count and cost case.",
        epilog="corepair ships no vendor prices. Supply your own quote in a pricing file.",
    )
    p.add_argument("--version", action="version", version=f"corepair {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--vcpu-per-unit", type=_at_least(1), default=4,
                        help="vCPU covered by one subscription unit (default 4)")
    common.add_argument("--snapshot-in", help="read a saved snapshot instead of a cluster; "
                        "for plan, the workloads already running")

    m = sub.add_parser("measure", parents=[common], help="measure real demand")
    m.add_argument("--prometheus", help="Prometheus/Thanos base URL")
    m.add_argument("--window", default="30d", help="measurement window (default 30d)")
    m.add_argument("--insecure", action="store_true", help="skip TLS verification")
    m.add_argument("--ca-file", help="CA certificate that signed the Prometheus address")
    m.add_argument("--snapshot-out", help="write the measurement to a JSON snapshot")
    m.add_argument("--json", action="store_true")
    m.set_defaults(func=cmd_measure)

    au = sub.add_parser("audit", parents=[common],
                        help="find nodes that are subscribed but need not be")
    au.add_argument("--fail-on-findings", action="store_true", help="exit 1 if findings")
    au.set_defaults(func=cmd_audit)

    pl = sub.add_parser("plan", parents=[common], help="project demand across migration waves")
    pl.add_argument("--plan", required=True, help="plan YAML")
    pl.add_argument("--basis", choices=["request", "usage"], default="request")
    pl.add_argument("--headroom", type=_at_least(0, float), default=25.0, help="growth headroom %% (25)")
    pl.add_argument("--ha-spare", type=_at_least(0), default=1, help="spare nodes for HA (1)")
    pl.add_argument("--node-vcpu", type=_at_least(1), help="override node shape vCPU")
    pl.add_argument("--node-memory-gib", type=_at_least(1, float),
                    help="override node shape memory")
    pl.add_argument("--unit", choices=UNITS, default="core_pair",
                    help="what is bought (default core_pair)")
    pl.add_argument("--max-cores-per-unit", type=_at_least(1),
                    help="physical cores one bare-metal unit covers (default no limit)")
    pl.set_defaults(func=cmd_plan)

    co = sub.add_parser("cost", help="cost scenarios and savings attribution")
    co.add_argument("--pricing", required=True, help="pricing YAML (your own figures)")
    co.add_argument("--model", default="core_pair")
    co.add_argument("--units", type=_at_least(1), required=True,
                    help="units to buy, as corepair plan counts them for this model")
    co.add_argument("--horizon", type=_at_least(1), default=3)
    co.add_argument("--short-term", default="1y")
    co.add_argument("--long-term", default="3y")
    co.add_argument("--base-units", type=_at_least(1),
                    help="units to lock long-term in a blended scenario")
    co.add_argument("--growth-start-year", type=_at_least(1), default=2)
    co.add_argument("--sensitivity", nargs=2, type=_at_least(1), metavar=("LO", "HI"))
    co.add_argument("--xlsx", help="write a formula-driven workbook here")
    co.set_defaults(func=cmd_cost)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except OSError as e:
        reason = f"{e.filename}: {e.strerror}" if e.filename and e.strerror else e
        print(f"error: {report.plain(reason)}", file=sys.stderr)
    except (RuntimeError, ValueError) as e:
        print(f"error: {report.plain(e)}", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
