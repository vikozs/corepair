import json

import pytest
import requests

from corepair import collect
from corepair.models import Node, WorkloadDemand

GI = 1024.0


def test_quantities():
    for text, millicores in {"250m": 250, "2": 2000, "0.5": 500, "1500000u": 1500,
                             "100000000n": 100, "1k": 1e6, "1e2": 1e5, None: 0, "": 0, 3: 3000}.items():
        assert collect.parse_cpu(text) == pytest.approx(millicores), text
    for text, mib in {"512Mi": 512, "1Gi": GI, "1Pi": GI ** 3, "500000k": 5e8 / 2 ** 20,
                      "1T": 1e12 / 2 ** 20, "128e6": 128e6 / 2 ** 20, "128974848000m": 123,
                      "1048576": 1}.items():
        assert collect.parse_mem(text) == pytest.approx(mib), text
    for bad in ("1K", "lots", "1 Gi", "Gi", "1.2.3"):
        with pytest.raises(ValueError, match="not a Kubernetes quantity"):
            collect.parse_mem(bad)


def pod(name, cpu, owner=None, ns="app", pod_hash=None, **spec):
    meta = {"name": name, "namespace": ns}
    if owner:
        meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
    if pod_hash:
        meta["labels"] = {"pod-template-hash": pod_hash}
    return {"metadata": meta,
            "spec": {"containers": [{"resources": {"requests": {"cpu": cpu, "memory": "1Gi"}}}], **spec}}


def demand(*pods):
    return {(w.namespace, w.name): w for w in collect.requests_from_json({"items": list(pods)})}


def test_pods_of_one_workload_are_summed():
    d = demand(pod("a-1-x", "500m", ("ReplicaSet", "a-1"), pod_hash="1"),
               pod("a-2-x", "2", ("ReplicaSet", "a-2"), pod_hash="2"),
               pod("a-2-y", "2", ("ReplicaSet", "a-2"), pod_hash="2"))
    w = d["app", "a"]
    assert w.replicas == 3
    assert w.total_cpu_request_m == pytest.approx(4500)


def test_workload_names():
    d = demand(pod("my-frontend-abcde", "1", ("ReplicaSet", "my-frontend")),
               pod("my-backend1-fghij", "1", ("ReplicaSet", "my-backend1")),
               pod("etcd-m1", "100m", ("Node", "m1"), ns="kube-system"),
               pod("kube-apiserver-m1", "250m", ("Node", "m1"), ns="kube-system"),
               pod("db-0", "1", ("StatefulSet", "db")), pod("bare", "1"))
    assert set(d) == {("app", "my-frontend"), ("app", "my-backend1"), ("kube-system", "etcd-m1"),
                      ("kube-system", "kube-apiserver-m1"), ("app", "db"), ("app", "bare")}


def test_sidecars_init_containers_and_overhead():
    def init(cpu, **extra):
        return {"resources": {"requests": {"cpu": cpu}}, **extra}
    sidecar = init("200m", restartPolicy="Always")
    d = demand(pod("a", "1", initContainers=[sidecar, init("100m")], overhead={"cpu": "50m"}),
               pod("b", "1", initContainers=[init("3")]),
               pod("c", "1", resources={"requests": {"cpu": "5"}}))
    assert [d["app", n].cpu_request_m for n in "abc"] == pytest.approx([1250, 3000, 5000])


def test_unknown_workloads_stay_unmeasured():
    d = [WorkloadDemand("a", "n", replicas=2), WorkloadDemand("b", "n"), WorkloadDemand("a", "n", replicas=2)]
    collect.merge_usage(d, {("n", "a"): (400.0, None)})
    assert [w.cpu_usage_p95_m for w in d] == [100.0, None, 100.0]
    assert d[0].mem_usage_p95_mib is None


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        if self.body is None:
            raise requests.exceptions.JSONDecodeError("no", "", 0)
        return self.body


def answer(monkeypatch, *replies):
    queue = list(replies)
    monkeypatch.setattr(collect.requests, "get", lambda *a, **k: queue.pop(0))


def result(*values):
    return Reply({"status": "success", "data": {"result": [
        {"metric": {"namespace": "n", "workload": w}, "value": [0, v]} for w, v in values]}})


def test_usage(monkeypatch):
    monkeypatch.delenv("PROM_TOKEN", raising=False)
    prom = collect.Prometheus("https://prom")
    answer(monkeypatch, result(("a", "0.5"), ("b", "NaN")), result(("a", "1048576")))
    assert collect.collect_usage(prom) == {("n", "a"): (500.0, 1.0)}
    answer(monkeypatch, result())
    with pytest.raises(RuntimeError, match="no CPU usage"):
        collect.collect_usage(prom)
    with pytest.raises(ValueError, match="duration"):
        collect.collect_usage(prom, "30d]")


def test_prometheus_errors_are_short(monkeypatch):
    prom = collect.Prometheus("https://prom", token="secret")
    for reply, message in ((Reply(None, 401), "still valid"), (Reply(None, 200), "not from the Prometheus"),
                           (Reply({"status": "error", "error": "bad query"}, 400), "bad query")):
        answer(monkeypatch, reply)
        with pytest.raises(RuntimeError, match=message):
            prom.query("up")

    def fail(*a, **k):
        raise requests.ConnectionError("long text")
    monkeypatch.setattr(collect.requests, "get", fail)
    with pytest.raises(RuntimeError, match="ConnectionError for https://prom"):
        prom.query("up")


def test_token_is_not_sent_in_the_clear(monkeypatch, capsys):
    monkeypatch.setenv("PROM_TOKEN", "secret")
    with pytest.raises(ValueError, match="plain http"):
        collect.Prometheus("http://thanos.example")
    collect.Prometheus("http://localhost:9090")
    collect.Prometheus("https://thanos.example")
    assert capsys.readouterr().err == ""
    collect.Prometheus("https://thanos.example", insecure=True)
    assert "warning" in capsys.readouterr().err
    monkeypatch.delenv("PROM_TOKEN")
    collect.Prometheus("http://thanos.example")
    with pytest.raises(ValueError, match="not an http"):
        collect.Prometheus("thanos.example")


def test_snapshot_round_trip(tmp_path):
    path = str(tmp_path / "s.json")
    nodes = [Node("w1", 8, 32.0, {"a": "b"}, [{"key": "k", "effect": "NoSchedule"}])]
    demands = [WorkloadDemand("a", "n", 2, 100.0, 50.0, 64.0, 32.0), WorkloadDemand("b", "n", 1, 100.0)]
    collect.save_snapshot(path, nodes, demands, {"taken_at": "2026-12-30T10:00:00+00:00"})
    assert collect.load_snapshot(path)[:2] == (nodes, demands)


def test_zero_usage_of_an_old_snapshot_is_unmeasured(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"nodes": [], "workloads": [
        {"name": "a", "cpu_request_m": 5, "cpu_usage_p95_m": 0.0, "mem_usage_p95_mib": 0.0}]}))
    assert collect.load_snapshot(str(path))[1][0].cpu_usage_p95_m is None


@pytest.mark.parametrize("doc", [
    {}, [], {"items": []}, {"nodes": []}, {"nodes": None, "workloads": []},
    {"nodes": [{"name": "w\u001b[2J", "vcpu": 1, "memory_gib": 1}], "workloads": []},
    {"nodes": [{"name": "w1"}], "workloads": []},
    {"nodes": [{"name": "w1", "vcpu": 1, "memory_gib": 1, "taints": ["x"]}], "workloads": []},
    {"nodes": [], "workloads": [{"name": "a", "replicas": "many"}]},
    {"nodes": [], "workloads": [], "meta": {"taken_at": "now\u001b[2J"}},
])
def test_other_files_are_not_snapshots(tmp_path, doc):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        collect.load_snapshot(str(path))
