"""Loading of the two user-supplied inputs: a pricing file and a plan file.

corepair ships **no prices**. Vendor pricing is confidential and specific to
your contract; a number copied from someone else's repository is worse than no
number. ``examples/pricing.example.yaml`` documents the schema with obvious
placeholders that you replace from your own quote.

A field that is missing, misspelt or not a number is an error with its name. A
wrong input must not turn into a plausible number.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

import yaml

from .models import NodeShape, SubscriptionModel, TermOption, WorkloadDemand

UNITS = ("core_pair", "bare_metal")


# ------------------------------------------------------------------- fields


def number(value: Any, where: str, minimum: float = 0.0,
           maximum: Optional[float] = None) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
    except (TypeError, ValueError):
        shown = "empty" if value is None else f"{value!r}, not a number"
        raise ValueError(f"{where} is {shown}") from None
    if not math.isfinite(result) or result < minimum or (maximum is not None and result > maximum):
        limits = f"at least {minimum:g}" if maximum is None else f"from {minimum:g} to {maximum:g}"
        raise ValueError(f"{where} is {result:g}, expected {limits}")
    return result


def integer(value: Any, where: str, minimum: int = 1) -> int:
    result = number(value, where, minimum)
    if result != int(result):
        raise ValueError(f"{where} is {result:g}, expected a whole number")
    return int(result)


def _mapping(value: Any, where: str, allowed: tuple = ()) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{where} is not a mapping")
    unknown = [str(k) for k in value if k not in allowed] if allowed else []
    if unknown:
        raise ValueError(f"{where} has unknown fields: {', '.join(unknown)}; "
                         f"known are {', '.join(allowed)}")
    return value


def _list(value: Any, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{where} is not a list")
    return value


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _load(path: str) -> dict:
    with open(path, encoding="utf-8-sig") as f:
        try:
            doc = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ValueError(f"{path} is not valid YAML: {e}") from None
    return _mapping(doc, path)


# ------------------------------------------------------------------ pricing


@dataclass
class Pricing:
    currency: str
    models: dict[str, SubscriptionModel]
    terms: dict[str, TermOption]
    discount_rate_pct: float = 5.0   # for NPV

    def model(self, name: str) -> SubscriptionModel:
        if name not in self.models:
            raise ValueError(f"unknown subscription model {name!r}; have {list(self.models)}")
        return self.models[name]

    def term(self, name: str) -> TermOption:
        if name not in self.terms:
            raise ValueError(f"unknown term {name!r}; have {list(self.terms)}")
        return self.terms[name]


def load_pricing(path: str) -> Pricing:
    doc = _load(path)
    placeholder = _find_placeholder(doc)
    if placeholder:
        raise ValueError(
            f"{path} still contains placeholder prices ({placeholder}). Replace them with the "
            "figures from your own quote before relying on any output."
        )
    return Pricing(
        currency=_text(doc.get("currency")) or "EUR",
        models={str(k): _model(str(k), v)
                for k, v in _mapping(doc.get("models"), "models").items()},
        terms={str(k): _term(str(k), v)
               for k, v in _mapping(doc.get("terms"), "terms").items()},
        discount_rate_pct=number(doc.get("discount_rate_pct", 5.0), "discount_rate_pct", -99.0),
    )


def _model(name: str, value: Any) -> SubscriptionModel:
    where = f"models.{name}"
    m = _mapping(value, where, ("unit", "list_price", "vcpu_per_unit", "max_cores_per_unit",
                                "sku", "notes"))
    if m.get("unit") not in UNITS:
        raise ValueError(f"{where}.unit is {m.get('unit')!r}, expected one of {', '.join(UNITS)}")
    cap = m.get("max_cores_per_unit")
    return SubscriptionModel(
        name=name,
        unit=m["unit"],
        list_price=number(m.get("list_price"), f"{where}.list_price"),
        vcpu_per_unit=integer(m.get("vcpu_per_unit", 4), f"{where}.vcpu_per_unit"),
        max_cores_per_unit=None if cap is None else integer(cap, f"{where}.max_cores_per_unit"),
        sku=_text(m.get("sku")),
        notes=_text(m.get("notes")),
    )


def _term(name: str, value: Any) -> TermOption:
    where = f"terms.{name}"
    t = _mapping(value, where, ("years", "discount_pct", "annual_list_growth_pct",
                                "renewal_discount_pct", "prepaid"))
    renewal, prepaid = t.get("renewal_discount_pct"), t.get("prepaid")
    if prepaid is not None and not isinstance(prepaid, bool):
        raise ValueError(f"{where}.prepaid is {prepaid!r}, expected true or false")
    growth = t.get("annual_list_growth_pct")
    return TermOption(
        label=name,
        years=integer(t.get("years"), f"{where}.years"),
        discount_pct=number(t.get("discount_pct"), f"{where}.discount_pct", 0, 100),
        annual_list_growth_pct=(0.0 if growth is None else
                                number(growth, f"{where}.annual_list_growth_pct", -99.0)),
        renewal_discount_pct=(None if renewal is None else
                              number(renewal, f"{where}.renewal_discount_pct", 0, 100)),
        prepaid=bool(prepaid),
    )


def _find_placeholder(value: Any, where: str = "") -> str:
    """Path of the first value that still says REPLACE_ME, or an empty string."""
    if isinstance(value, dict):
        items = [(f"{where}.{k}" if where else str(k), v) for k, v in value.items()]
    elif isinstance(value, list):
        items = [(f"{where}[{i}]", v) for i, v in enumerate(value, 1)]
    else:
        return where if str(value).strip().upper().startswith("REPLACE") else ""
    return next(filter(None, (_find_placeholder(v, w) for w, v in items)), "")


# --------------------------------------------------------------------- plan


@dataclass
class Plan:
    """Planned future demand, by wave."""

    shape: NodeShape
    waves: dict[str, list[WorkloadDemand]]

    def cumulative_through(self, wave: str) -> list[WorkloadDemand]:
        out: list[WorkloadDemand] = []
        for name, items in self.waves.items():
            out.extend(items)
            if name == wave:
                break
        return out

    @property
    def all_demand(self) -> list[WorkloadDemand]:
        return [w for items in self.waves.values() for w in items]


def load_plan(path: str) -> Plan:
    doc = _load(path)
    shape_doc = _mapping(doc.get("node_shape"), "node_shape", ("name", "vcpu", "memory_gib"))
    shape = NodeShape(
        vcpu=integer(shape_doc.get("vcpu", 4), "node_shape.vcpu"),
        memory_gib=number(shape_doc.get("memory_gib", 16), "node_shape.memory_gib"),
        name=_text(shape_doc.get("name")) or "worker",
    )
    waves: dict[str, list[WorkloadDemand]] = {}
    for i, value in enumerate(_list(doc.get("waves"), "waves"), 1):
        wave = _mapping(value, f"wave {i}")
        name = _text(wave.get("name"))
        if not name:
            raise ValueError(f"wave {i} has no name")
        if name in waves:
            raise ValueError(f"two waves are named {name!r}; every wave needs its own name")
        waves[name] = [
            _application(app, f"wave {name!r}, application {n}", name)
            for n, app in enumerate(_list(wave.get("applications"),
                                          f"wave {name!r}: applications"), 1)
        ]
    return Plan(shape=shape, waves=waves)


def _application(value: Any, where: str, wave: str) -> WorkloadDemand:
    a = _mapping(value, where, ("name", "namespace", "replicas", "cpu_m", "memory_mib",
                                "cpu_usage_m", "memory_usage_mib"))
    name = _text(a.get("name"))
    if not name:
        raise ValueError(f"{where} has no name")
    where = f"wave {wave!r}, {name}"

    def usage(field: str) -> Optional[float]:
        return None if a.get(field) is None else number(a[field], f"{where}: {field}")

    return WorkloadDemand(
        name=name,
        namespace=_text(a.get("namespace")),
        replicas=integer(a.get("replicas", 1), f"{where}: replicas", 0),
        cpu_request_m=number(a.get("cpu_m"), f"{where}: cpu_m"),
        mem_request_mib=number(a.get("memory_mib"), f"{where}: memory_mib"),
        cpu_usage_p95_m=usage("cpu_usage_m"),
        mem_usage_p95_mib=usage("memory_usage_mib"),
        wave=wave,
        source="planned",
    )
