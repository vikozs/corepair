"""Collectors.

Node inventory comes from kubectl/oc; demand comes from Prometheus. Everything
can also be read from, or written to, a JSON snapshot so that measurements taken during a representative
window can be replayed, shared, and put under review - a licence proposal built
on numbers nobody can reproduce is not a proposal, it is an assertion.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from .config import integer, number
from .models import Node, WorkloadDemand

# ------------------------------------------------------------------ kubectl


def _cli() -> str:
    for c in ("kubectl", "oc"):
        if shutil.which(c):
            return c
    raise RuntimeError("neither kubectl nor oc found on PATH (use --snapshot-in for offline mode)")


def _kget(resource: str, extra: Optional[list[str]] = None) -> dict:
    cmd = [_cli(), "get", resource, "-o", "json", *(extra or [])]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {out.stderr.strip()}")
    return json.loads(out.stdout)


# https://kubernetes.io/docs/reference/kubernetes-api/common-definitions/quantity/
_QUANTITY_RE = re.compile(
    r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))([numkMGTPE]|[KMGTPE]i|[eE][+-]?[0-9]+)?")
_UNITS = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
          "P": 1e15, "E": 1e18, "Ki": 2.0 ** 10, "Mi": 2.0 ** 20, "Gi": 2.0 ** 30,
          "Ti": 2.0 ** 40, "Pi": 2.0 ** 50, "Ei": 2.0 ** 60}


def parse_quantity(v: Any) -> float:
    """Kubernetes quantity -> plain number. An unknown notation is an error, not zero."""
    if v is None or v == "":
        return 0.0
    m = _QUANTITY_RE.fullmatch(str(v).strip())
    if not m:
        raise ValueError(f"{str(v)!r} is not a Kubernetes quantity")
    suffix = m.group(2) or ""
    if suffix in _UNITS:
        return float(m.group(1)) * _UNITS[suffix]
    return float(m.group(1) + suffix)


def parse_cpu(v: Any) -> float:
    """Kubernetes CPU quantity -> millicores."""
    return round(parse_quantity(v) * 1000.0, 6)


def parse_mem(v: Any) -> float:
    """Kubernetes memory quantity -> MiB."""
    return parse_quantity(v) / 1048576.0


def nodes_from_json(doc: dict) -> list[Node]:
    out = []
    for item in doc.get("items") or []:
        meta = item.get("metadata") or {}
        cap = (item.get("status") or {}).get("capacity") or {}
        out.append(
            Node(
                name=meta.get("name", ""),
                vcpu=math.ceil(parse_cpu(cap.get("cpu")) / 1000),
                memory_gib=round(parse_mem(cap.get("memory")) / 1024, 2),
                labels=meta.get("labels") or {},
                taints=(item.get("spec") or {}).get("taints") or [],
            )
        )
    return out


def collect_nodes() -> list[Node]:
    return nodes_from_json(_kget("nodes"))


def collect_requests() -> list[WorkloadDemand]:
    """Configured requests per workload, aggregated from running pods."""
    return requests_from_json(
        _kget("pods", ["--all-namespaces", "--field-selector=status.phase=Running"]))


def requests_from_json(doc: dict) -> list[WorkloadDemand]:
    """Sum the pods of each workload, then state the mean per replica.

    Pods of one workload can differ, for example during a rolling update.
    """
    agg: dict[tuple, WorkloadDemand] = {}
    for pod in doc.get("items") or []:
        ns = (pod.get("metadata") or {}).get("namespace", "")
        kind, name = _workload(pod)
        w = agg.setdefault((ns, kind, name), WorkloadDemand(name=name, namespace=ns, replicas=0))
        w.replicas += 1
        w.cpu_request_m += pod_request(pod, "cpu", parse_cpu)
        w.mem_request_mib += pod_request(pod, "memory", parse_mem)
    for w in agg.values():
        w.cpu_request_m /= w.replicas
        w.mem_request_mib /= w.replicas
    return list(agg.values())


def pod_request(pod: dict, resource: str, parse) -> float:
    """What the scheduler reserves for a pod.

    Sidecars (init containers that keep running) count next to the containers.
    An ordinary init container counts when it alone needs more than all of
    those. The overhead of the runtime class comes on top.
    """
    spec = pod.get("spec") or {}

    def request(holder: dict) -> float:
        return parse(((holder.get("resources") or {}).get("requests") or {}).get(resource))

    sidecars = peak = 0.0
    for c in spec.get("initContainers") or []:
        if c.get("restartPolicy") == "Always":
            sidecars += request(c)
            peak = max(peak, sidecars)
        else:
            peak = max(peak, sidecars + request(c))
    total = max(peak, sidecars + sum(request(c) for c in spec.get("containers") or []))
    if resource in ((spec.get("resources") or {}).get("requests") or {}):
        total = request(spec)   # requests set for the pod as a whole take precedence
    return total + parse((spec.get("overhead") or {}).get(resource))


def _workload(pod: dict) -> tuple[str, str]:
    """(kind, name) of what a pod belongs to, named the way Prometheus names it."""
    meta = pod.get("metadata") or {}
    owners = meta.get("ownerReferences") or [{}]
    owner = next((o for o in owners if o.get("controller")), owners[0])
    kind, name = owner.get("kind", ""), owner.get("name", "")
    if not name or kind == "Node":
        # A bare pod, or a static one: those are all owned by their node.
        return "Pod", meta.get("name", "")
    if kind == "ReplicaSet":
        pod_hash = (meta.get("labels") or {}).get("pod-template-hash")
        if pod_hash and name.endswith(f"-{pod_hash}"):
            return "Deployment", name[: -len(pod_hash) - 1]
    return kind, name


# --------------------------------------------------------------- prometheus


class Prometheus:
    """Minimal Prometheus query client.

    On OpenShift, point --prometheus at the thanos-querier route and export
    PROM_TOKEN=$(oc whoami -t).
    """

    def __init__(self, url: str, token: Optional[str] = None, insecure: bool = False,
                 timeout: int = 60, ca_file: Optional[str] = None):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"{url!r} is not an http or https address")
        self.url = url.rstrip("/")
        self.token = token or os.environ.get("PROM_TOKEN")
        self.verify = False if insecure else (ca_file or True)
        self.timeout = timeout
        if ca_file and not os.path.isfile(ca_file):
            raise ValueError(f"{ca_file} does not exist")
        if self.token and parts.scheme == "http" and parts.hostname not in (
                "localhost", "127.0.0.1", "::1"):
            raise ValueError("PROM_TOKEN is set and the address is plain http, which would show "
                             "the token to everyone on the way; use https, or unset PROM_TOKEN")
        if self.token and insecure:
            print("warning: --insecure sends PROM_TOKEN to a server whose identity is not "
                  "checked; prefer --ca-file", file=sys.stderr)

    def query(self, expr: str) -> list[dict]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = requests.get(f"{self.url}/api/v1/query", params={"query": expr},
                             headers=headers, verify=self.verify, timeout=self.timeout)
        except requests.Timeout:
            raise RuntimeError(f"prometheus: no answer in {self.timeout} s; "
                               "try a shorter --window") from None
        except requests.RequestException as e:
            raise RuntimeError(f"prometheus: {type(e).__name__} for {self.url}") from None
        if r.status_code in (401, 403):
            raise RuntimeError(f"prometheus: HTTP {r.status_code}; is PROM_TOKEN set and "
                               "still valid?")
        try:
            body = r.json()
            if body.get("status") == "success":
                return body["data"]["result"]
            reason = body.get("error") or f"HTTP {r.status_code}"
        except (ValueError, AttributeError, KeyError, TypeError):
            reason = f"HTTP {r.status_code}, and the answer is not from the Prometheus API"
        raise RuntimeError(f"prometheus: {reason}")


# Percentile of actual usage over the window, per workload. quantile_over_time
# on the rate is what makes this a defensible "real demand" number rather than
# an instantaneous reading.
CPU_USAGE_Q = """
quantile_over_time(0.95,
  sum by (namespace, workload) (
    node_namespace_pod_container:container_cpu_usage_seconds_total:sum_irate
    * on (namespace, pod) group_left(workload)
      namespace_workload_pod:kube_pod_owner:relabel
  )[{window}:5m]
)
"""

MEM_USAGE_Q = """
quantile_over_time(0.95,
  sum by (namespace, workload) (
    container_memory_working_set_bytes{{container!="", image!=""}}
    * on (namespace, pod) group_left(workload)
      namespace_workload_pod:kube_pod_owner:relabel
  )[{window}:5m]
)
"""


Usage = tuple[Optional[float], Optional[float]]


def collect_usage(prom: Prometheus, window: str = "30d") -> dict[tuple, Usage]:
    """Return {(namespace, workload): (cpu_millicores_p95, mem_mib_p95)}."""
    if not re.fullmatch(r"(?:[0-9]+(?:ms|[smhdwy]))+", window):
        raise ValueError(f"{window!r} is not a Prometheus duration such as 30d")
    result: dict[tuple, list[Optional[float]]] = {}
    for index, what, query, unit in ((0, "CPU", CPU_USAGE_Q, 1e-3),
                                     (1, "memory", MEM_USAGE_Q, 1048576.0)):
        found = False
        for res in prom.query(query.format(window=window)):
            value = float(res["value"][1])
            if not math.isfinite(value):
                continue
            found = True
            k = (res["metric"].get("namespace", ""), res["metric"].get("workload", ""))
            result.setdefault(k, [None, None])[index] = value / unit
        if not found:
            raise RuntimeError(
                f"prometheus returned no {what} usage. The query needs the recording rules of "
                "the Kubernetes monitoring stack (namespace_workload_pod:kube_pod_owner:relabel)")
    return {k: (v[0], v[1]) for k, v in result.items()}


def merge_usage(demands: list[WorkloadDemand],
                usage: dict[tuple, Usage]) -> list[WorkloadDemand]:
    """Add usage per replica. A workload Prometheus does not know stays unmeasured."""
    # The metric has no kind, so workloads of one name share what it says.
    replicas: dict[tuple, int] = {}
    for d in demands:
        k = (d.namespace, d.name)
        replicas[k] = replicas.get(k, 0) + d.replicas
    for d in demands:
        k = (d.namespace, d.name)
        cpu, mem = usage.get(k, (None, None))
        n = max(replicas[k], 1)
        d.cpu_usage_p95_m = None if cpu is None else cpu / n
        d.mem_usage_p95_mib = None if mem is None else mem / n
    return demands


# ----------------------------------------------------------------- snapshot


def save_snapshot(path: str, nodes: list[Node], demands: list[WorkloadDemand],
                  meta: dict) -> None:
    doc = {
        "meta": meta,
        "nodes": [n.__dict__ for n in nodes],
        "workloads": [w.__dict__ for w in demands],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)


_NODE_NAME_RE = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")


def load_snapshot(path: str) -> tuple[list[Node], list[WorkloadDemand], dict]:
    """Read a snapshot. They are meant to be shared, so nothing in one is taken on trust."""
    with open(path, encoding="utf-8-sig") as f:
        try:
            doc = json.load(f)
        except ValueError:
            raise ValueError(f"{path} is not valid JSON") from None
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), list)
                                            for k in ("nodes", "workloads")):
        raise ValueError(f"{path} is not a corepair snapshot")
    meta = doc.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    if meta.get("taken_at") is not None:
        try:
            meta["taken_at"] = datetime.fromisoformat(meta["taken_at"]).isoformat()
        except (TypeError, ValueError):
            raise ValueError(f"{path}: meta.taken_at is not a time") from None
    return ([_node(n, f"{path}: node {i}") for i, n in enumerate(doc["nodes"], 1)],
            [_demand(w, f"{path}: workload {i}") for i, w in enumerate(doc["workloads"], 1)],
            meta)


def _node(n: Any, where: str) -> Node:
    if not isinstance(n, dict) or not _NODE_NAME_RE.fullmatch(str(n.get("name"))):
        raise ValueError(f"{where} has no valid name")
    labels, taints = n.get("labels") or {}, n.get("taints") or []
    if not isinstance(labels, dict) or not isinstance(taints, list) or not all(
            isinstance(t, dict) for t in taints):
        raise ValueError(f"{where}: labels or taints are malformed")
    return Node(name=n["name"], vcpu=integer(n.get("vcpu"), f"{where}: vcpu", 0),
                memory_gib=number(n.get("memory_gib"), f"{where}: memory_gib"),
                labels=labels, taints=taints)


def _demand(w: Any, where: str) -> WorkloadDemand:
    if not isinstance(w, dict) or not isinstance(w.get("name"), str):
        raise ValueError(f"{where} has no name")
    values = {k: number(w.get(k, 0), f"{where}: {k}") for k in ("cpu_request_m", "mem_request_mib")}
    usage = {k: None if w.get(k) is None else number(w[k], f"{where}: {k}")
             for k in ("cpu_usage_p95_m", "mem_usage_p95_mib")}
    if not any(usage.values()):
        # corepair 0.1.0 wrote 0 for workloads that were never measured.
        usage = dict.fromkeys(usage)
    return WorkloadDemand(name=w["name"], namespace=str(w.get("namespace") or ""),
                          replicas=integer(w.get("replicas", 1), f"{where}: replicas", 0),
                          wave=str(w.get("wave") or ""), source=str(w.get("source") or "measured"),
                          **values, **usage)
