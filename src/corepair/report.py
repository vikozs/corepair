"""Reporting.

Two audiences, two formats:

* **Markdown** for the platform team and the pull request.
* **XLSX** for whoever signs the purchase order. That sheet is built with *live
  formulas*, not pasted results, so the reader can change an assumption cell and
  watch the answer move. A spreadsheet of frozen numbers invites the question
  "where did this come from?"; one that recalculates answers it.
"""

from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .licensing import ClusterCount, DemandTotals, Sizing
from .models import SubscriptionModel, TermOption
from .scenarios import Attribution, ScenarioResult, commitment_start

FONT = "Arial"
H = Font(name=FONT, bold=True, color="FFFFFF")
HFILL = PatternFill("solid", fgColor="1F4E79")
B = Font(name=FONT, bold=True)
N = Font(name=FONT)
INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")


def plain(value) -> str:
    """Text from an input file without characters that could forge terminal output."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in str(value))


def cell(value) -> str:
    """The same, safe inside a Markdown table."""
    return plain(value).replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


# ------------------------------------------------------------------ markdown


def markdown_summary(count: ClusterCount | None, tot: DemandTotals | None,
                     sizing: Sizing | None, currency: str = "EUR") -> str:
    out: list[str] = ["# corepair report", ""]

    if count:
        out += [
            "## Current subscription footprint",
            "",
            f"- Subscribed nodes: **{len(count.subscribed_nodes)}** of {len(count.assessments)}",
            f"- Subscribed vCPU: **{count.subscribed_vcpu}**",
            f"- Core-pairs required: **{count.core_pairs}**",
            f"- Paid-for but unusable vCPU from per-node rounding: **{count.rounding_waste_vcpu}**",
            "",
        ]
        bad = count.unlabelled_infra_candidates()
        if bad:
            out += [
                "> **Finding.** The following nodes are labelled `infra` but carry no infra "
                "taint, so application pods can still land on them and the exemption does "
                "not apply. Tainting them removes them from the subscription count:",
                "",
            ]
            out += [f"> - `{cell(a.node.name)}` ({a.core_pairs} core-pairs)" for a in bad]
            out += [""]

        out += ["| Node | Role | vCPU | Core-pairs | Basis |", "|---|---|---|---|---|"]
        for a in count.assessments:
            out.append(
                f"| `{cell(a.node.name)}` | {a.node.role} | {a.node.vcpu} | "
                f"{a.core_pairs if a.subscribed else '-'} | {a.reason} |"
            )
        out.append("")

    if tot:
        out += [
            "## Requested versus actually used",
            "",
            f"- Workloads analysed: **{tot.workloads}**",
            f"- CPU requested: **{tot.cpu_request_vcpu:.1f} vCPU**",
            f"- CPU used (p95): {_usage(tot.cpu_usage_vcpu, 'vCPU', 1, tot.cpu_overcommit_ratio)}",
            f"- Memory requested: **{tot.mem_request_gib:.0f} GiB**",
            f"- Memory used (p95): {_usage(tot.mem_usage_gib, 'GiB', 0, tot.mem_overcommit_ratio)}",
            "",
        ]
        missing = tot.workloads - tot.measured_workloads
        if tot.measured_workloads and missing:
            out += [f"{missing} of {tot.workloads} workloads have no usage data. They are left "
                    "out of the used figures and of the overcommit ratios.", ""]
        out += ["Requests, not usage, decide what the scheduler can fit - and therefore how "
                "many nodes exist to be licensed."]
        if max(tot.cpu_overcommit_ratio or 0, tot.mem_overcommit_ratio or 0) >= 1.5:
            out[-1] += (" Where the two diverge this far, the estate is paying for "
                        "reservations nobody consumes.")
        out += [""]

    if sizing:
        out += [
            "## Sizing",
            "",
            f"- Node shape: **{sizing.shape.vcpu} vCPU / {sizing.shape.memory_gib:.0f} GiB**",
            f"- Nodes needed for CPU: **{sizing.nodes_for_cpu}**",
            f"- Nodes needed for memory: **{sizing.nodes_for_memory}**",
            f"- Binding resource: **{sizing.binding_resource.upper()}**",
            f"- Nodes (incl. {sizing.ha_spare_nodes} HA spare): **{sizing.nodes}**",
            "",
        ]
        if sizing.binding_resource == "memory":
            out += [
                "> **Finding.** Memory saturates before CPU on this shape. Adding vCPU to "
                "the node template would raise the licence count without relieving the "
                "actual constraint; adding RAM raises capacity without raising it.",
                "",
            ]
    return "\n".join(out)


def _usage(value: float | None, unit: str, digits: int, ratio: float | None) -> str:
    if value is None:
        return "not measured"
    text = f"**{value:.{digits}f} {unit}**"
    return text + (f" (overcommit **{ratio:.1f}x**)" if ratio is not None else "")


def markdown_scenarios(results: list[ScenarioResult], attribution: Attribution | None,
                       currency: str, discount_rate_pct: float) -> str:
    out = ["## Cost scenarios", "", f"| Scenario | Peak units | Total ({cell(currency)}) | "
           f"NPV @ {discount_rate_pct:g}% ({cell(currency)}) |", "|---|---|---|---|"]
    for r in results:
        out.append(f"| {cell(r.name)} | {r.peak_units} | {r.total:,.0f} | "
                   f"{r.npv(discount_rate_pct):,.0f} |")
    out.append("")

    if attribution:
        a = attribution

        def share(effect: float) -> str:
            return f"{100 * effect / a.total_saving:.0f}%" if a.has_shares else "n/a"

        out += [
            "### Where the multi-year saving actually comes from",
            "",
            f"| Component | {cell(currency)} | Share |",
            "|---|---|---|",
            f"| Term / discount differential | {a.term_effect:,.0f} | {share(a.term_effect)} |",
            f"| Avoided list-price growth (assumption) | {a.inflation_effect:,.0f} | "
            f"{share(a.inflation_effect)} |",
            f"| Avoided discount decay at renewal (assumption) | "
            f"{a.discount_decay_effect:,.0f} | {share(a.discount_decay_effect)} |",
            f"| **Headline saving** | **{a.total_saving:,.0f}** | {share(a.total_saving)} |",
            "",
        ]
        if a.has_shares:
            out += [
                f"**{a.assumption_driven_pct:.0f}% of the headline rests on forecasts**, not on "
                "the contract itself. Those forecasts are negotiable: a written commitment to "
                "hold the renewal discount converts an assumption into a term, and if the vendor "
                "will not commit to it, the case for the longer lock is weaker than the headline "
                "suggests.",
                "",
            ]
        elif a.total_saving <= 0:
            out += ["**The longer term saves nothing** over this horizon, so there is no saving "
                    "to divide into shares.", ""]
        else:
            out += ["The components pull in different directions, so shares would mislead. A "
                    "negative amount is a part in which the longer term costs more.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------- xlsx


def _text(ws, row: int, col: int, value):
    """Write a value from an input file. Text stays text, also when it starts with =."""
    c = ws.cell(row, col)
    if isinstance(value, str):
        c.value = plain(value)
        c.data_type = "s"
        c.quotePrefix = c.value[:1] in ("=", "+", "-", "@")
    else:
        c.value = value
    return c


def write_xlsx(path: str, *, currency: str, model: SubscriptionModel,
               short: TermOption, long: TermOption, units: int, horizon: int,
               discount_rate_pct: float, sizing: Sizing | None = None,
               count: ClusterCount | None = None) -> None:
    """Write a workbook whose scenario numbers are live formulas.

    Editable input cells are shaded. Everything else derives from them, so the
    reader can challenge an assumption directly instead of asking for a rerun.
    """
    wb = Workbook()

    # ---- Assumptions
    ws = wb.active
    ws.title = "Assumptions"
    ws["A1"] = "corepair - inputs"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = "Shaded cells are inputs. Every other sheet recalculates from them."
    ws["A2"].font = Font(name=FONT, italic=True)

    names = {"short": short.name(), "long": long.name()}
    rows = [
        ("currency", "Currency", currency, "From your quote"),
        ("model", "Subscription model", model.name, model.notes or ""),
        ("sku", "SKU", model.sku, "As quoted"),
        ("price", "List price per unit per year", model.list_price,
         "USER INPUT - from your own quote"),
    ]
    if model.unit == "core_pair":
        rows.append(("vcpu", "vCPU covered per unit", model.vcpu_per_unit,
                     "Virtual core-pair = 2 cores = 4 vCPU"))
    rows += [
        ("units", "Units purchased", units, "USER INPUT - from corepair plan"),
        ("horizon", "Horizon (years)", horizon, "Fixed: rerun corepair to change it"),
        ("rate", "NPV discount rate %", discount_rate_pct, "USER INPUT - your cost of capital"),
    ]
    for key, term in (("short", short), ("long", long)):
        paid = "prepaid" if term.prepaid else "paid yearly"
        renewal = term.renewal_discount_pct
        rows += [
            (f"{key}_years", f"{names[key]} commitment (years)", term.years,
             f"Fixed, {paid}: rerun corepair to change it"),
            (f"{key}_discount", f"{names[key]} discount %", term.discount_pct,
             "USER INPUT - negotiated"),
            (f"{key}_growth", f"{names[key]} assumed annual list growth %",
             term.annual_list_growth_pct, "ASSUMPTION - challenge this"),
            (f"{key}_renewal", f"{names[key]} assumed renewal discount %",
             term.discount_pct if renewal is None else renewal,
             "ASSUMPTION - ask for this in writing"),
        ]
    ws.append([])
    ws.append(["Item", "Value", "Source / note"])
    for c in ws[4]:
        c.font, c.fill = H, HFILL
    ref = {}
    for r, (key, label, value, note) in enumerate(rows, 5):
        ref[key] = f"Assumptions!$B${r}"
        _text(ws, r, 1, label).font = B
        _text(ws, r, 2, value).font = N
        _text(ws, r, 3, note).font = Font(name=FONT, italic=True, size=9)
        if note.startswith(("USER INPUT", "ASSUMPTION")) and key != "model":
            ws.cell(r, 2).fill = INPUT_FILL

    # ---- Scenarios
    sc = wb.create_sheet("Scenarios")
    sc["A1"] = f"Cost over {horizon} years"
    sc["A1"].font = Font(name=FONT, bold=True, size=14)
    sc.append([])
    header = ["Year", f"{names['short']} unit price", f"{names['short']} cost",
              f"{names['long']} unit price", f"{names['long']} cost", "Discount factor"]
    for col, title in enumerate(header, 1):
        c = _text(sc, 3, col, title)
        c.font, c.fill = H, HFILL

    # The same rules as scenarios.run_layer: the price is held for the length of
    # a commitment, and a prepaid one is paid in full in its first year.
    for y in range(1, horizon + 1):
        r = 3 + y
        sc.cell(r, 1, y).font = N
        for key, term, col in (("short", short, 2), ("long", long, 4)):
            start = commitment_start(y, term.years)
            if start == 1:
                price = f"={ref['price']}*(1-{ref[key + '_discount']}/100)"
            else:
                price = (f"={ref['price']}*(1+{ref[key + '_growth']}/100)^{start - 1}"
                         f"*(1-{ref[key + '_renewal']}/100)")
            years_paid = 1
            if term.prepaid:
                years_paid = min(term.years, horizon - y + 1) if y == start else 0
            sc.cell(r, col, price).font = N
            sc.cell(r, col + 1,
                    f"={get_column_letter(col)}{r}*{ref['units']}*{years_paid}").font = N
        sc.cell(r, 6, f"=1/(1+{ref['rate']}/100)^({y}-1)").font = N

    tr = 3 + horizon + 1
    sc.cell(tr, 1, "Total").font = B
    sc.cell(tr, 3, f"=SUM(C4:C{3 + horizon})").font = B
    sc.cell(tr, 5, f"=SUM(E4:E{3 + horizon})").font = B
    sc.cell(tr + 1, 1, "NPV").font = B
    sc.cell(tr + 1, 3, f"=SUMPRODUCT(C4:C{3 + horizon},F4:F{3 + horizon})").font = B
    sc.cell(tr + 1, 5, f"=SUMPRODUCT(E4:E{3 + horizon},F4:F{3 + horizon})").font = B
    _text(sc, tr + 2, 1, f"Saving of {names['long']} over {names['short']}").font = B
    sc.cell(tr + 2, 3, f"=C{tr}-E{tr}").font = B

    sc.cell(tr + 4, 1, "Attribution of that saving").font = B
    sc.cell(tr + 5, 1, "Term / discount differential only").font = N
    sc.cell(tr + 5, 3,
            f"={ref['units']}*{horizon}*{ref['price']}*({ref['long_discount']}"
            f"-{ref['short_discount']})/100").font = N
    sc.cell(tr + 6, 1, "Remainder: driven by the growth and renewal assumptions").font = N
    sc.cell(tr + 6, 3, f"=C{tr + 2}-C{tr + 5}").font = N
    sc.cell(tr + 7, 1, "Share of saving that is assumption-driven").font = B
    sc.cell(tr + 7, 3, f"=IF(OR(C{tr + 2}<=0,C{tr + 5}<0,C{tr + 6}<0),\"n/a\",C{tr + 6}/C{tr + 2})").number_format = "0%"

    # ---- Sizing
    if sizing:
        sz = wb.create_sheet("Sizing")
        sz["A1"] = "Node count is driven by whichever resource saturates first"
        sz["A1"].font = Font(name=FONT, bold=True, size=14)
        sz.append([])
        sz.append(["Item", "Value"])
        for c in sz[3]:
            c.font, c.fill = H, HFILL
        for k, v in [
            ("Demand, CPU (vCPU)", round(sizing.cpu_vcpu, 1)),
            ("Demand, memory (GiB)", round(sizing.memory_gib, 1)),
            ("Node shape vCPU", sizing.shape.vcpu),
            ("Node shape memory (GiB)", sizing.shape.memory_gib),
            ("Headroom %", sizing.headroom_pct),
            ("Nodes needed for CPU", sizing.nodes_for_cpu),
            ("Nodes needed for memory", sizing.nodes_for_memory),
            ("HA spare nodes", sizing.ha_spare_nodes),
            ("Nodes total", sizing.nodes),
            ("Binding resource", sizing.binding_resource),
        ]:
            sz.append([k, v])
        for r in range(4, 14):
            sz.cell(r, 1).font = B
            sz.cell(r, 2).font = N

    # ---- Nodes
    if count:
        nd = wb.create_sheet("Nodes")
        nd.append(["Node", "Role", "vCPU", "Subscribed", "Core-pairs", "Basis"])
        for c in nd[1]:
            c.font, c.fill = H, HFILL
        for a in count.assessments:
            nd.append([None, a.node.role, a.node.vcpu,
                       "yes" if a.subscribed else "no", a.core_pairs, a.reason])
            _text(nd, nd.max_row, 1, a.node.name)
        for row in nd.iter_rows(min_row=2):
            for c in row:
                c.font = N
        r = nd.max_row + 2
        nd.cell(r, 1, "Total core-pairs").font = B
        nd.cell(r, 5, f"=SUM(E2:E{nd.max_row - 1})").font = B

    for sheet in wb.worksheets:
        for col in range(1, sheet.max_column + 1):
            width = max((len(str(sheet.cell(r, col).value or "")) for r in
                         range(1, sheet.max_row + 1)), default=10)
            sheet.column_dimensions[get_column_letter(col)].width = min(max(width + 2, 12), 60)
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows():
            for c in row:
                if c.alignment.wrap_text is None:
                    c.alignment = Alignment(vertical="center")

    wb.save(path)
