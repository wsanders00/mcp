# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

"""Offline relationship-first ordering and evidence retention regressions."""

from threading import Event
from types import SimpleNamespace

from oci.exceptions import ServiceError

from oracle.oci_iot_mcp_server import discovery_reads, discovery_timing
from oracle.oci_iot_mcp_server.tests.test_discovery import Lab, edge, graph


def test_endpoint_verified_before_later_page_and_models():
    lab = Lab()
    result = graph(lab, depth=1).trace(twin_id="L")
    assert lab.calls[:5] == ["twins", "edges", "twins", "edges", "twins"]
    assert len(result.edges) == 2
    assert all(e["declaration"] == "compatible" for e in result.edges)


def test_slow_spec_does_not_consume_topology_budget(monkeypatch):
    lab = Lab()
    lab.edges = lab.edges[:1]
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(discovery_reads, "time", clock)
    original = lab.get_digital_twin_model_spec

    def slow(**kwargs):
        clock.now += 16
        return original(**kwargs)

    lab.get_digital_twin_model_spec = slow
    result = graph(lab, depth=1).trace(twin_id="L")
    assert result.coverage.sdk_calls == 5 and "deadline" in result.coverage.reasons
    assert result.coverage.search == "complete" and result.coverage.definitions == "partial"
    assert len(result.edges) == 1 and result.edges[0]["declaration"] == "unknown"


def test_timing_excludes_retracted_evidence(monkeypatch):
    lab = Lab()
    lab.edges = [lab.edges[0], edge("one", "L", "T", "contains")]
    with discovery_timing.Call("trace", Event(), lambda: True) as call:
        result = graph(lab, depth=1).trace(twin_id="L")
    assert call.verified and not result.edges and call.first_edge is None


def test_budget_preserves_verified_edge_with_unknown_semantics():
    lab = Lab()
    g = graph(lab, depth=1)
    g.reads.calls = 29
    result = g.trace(twin_id="L")
    assert len(result.edges) == 1
    assert result.edges[0]["declaration"] == "unknown"
    assert result.coverage.search == result.coverage.definitions == "partial"
    assert result.coverage.sdk_calls == 32


def test_later_conflict_prunes_orphans_before_enrichment():
    lab = Lab()
    lab.edges.append(edge("one", "L", "T", "contains"))
    result = graph(lab, depth=2).trace(twin_id="L")
    assert "one" not in {e["id"] for e in result.edges}
    assert "P" not in {n["id"] for n in result.nodes}
    assert "dtmi:lab:Press;1" in {m["dtmi"] for m in result.models}
    assert "T" not in {n["id"] for n in result.nodes}


def test_denial_discards_previously_verified_evidence():
    lab = Lab()

    def deny(**kwargs):
        raise ServiceError(403, "Forbidden", {}, "synthetic")

    lab.list_digital_twin_models = deny
    result = graph(lab, depth=1).trace(twin_id="L")
    assert result.status == "unavailable" and result.root is None
    assert result.nodes == result.edges == result.models == []
    assert result.coverage.search == "failed"
    assert result.coverage.reasons == ["access_denied"]


def test_reverse_parallel_and_cycle_keep_original_arrows():
    lab = Lab()
    lab.edges.extend([edge("parallel", "L", "P", "contains"), edge("cycle", "P", "L", "sibling")])
    result = graph(lab, "both", 1).trace(twin_id="P")
    assert {e["id"] for e in result.edges} == {"one", "three", "parallel", "cycle"}
    assert [(e["source"], e["target"]) for e in result.edges if e["id"] == "one"] == [("L", "P")]
    assert "Q" not in {n["id"] for n in result.nodes}


def test_throttle_preserves_partial_verified_evidence():
    lab = Lab()
    original = lab.list_digital_twin_relationships

    def limited(**kwargs):
        if kwargs.get("page"):
            raise ServiceError(429, "Limited", {}, "synthetic")
        return original(**kwargs)

    lab.list_digital_twin_relationships = limited
    result = graph(lab, depth=1).trace(twin_id="L")
    assert len(result.edges) == 1
    assert result.coverage.search == result.coverage.definitions == "partial"
    assert "rate_limited" in result.coverage.reasons


def test_projection_cap_counts_escaped_unicode_and_preserves_closure():
    import json

    lab = Lab()
    g = graph(lab, depth=1)
    result = g.trace(twin_id="L")
    for node in result.nodes:
        node["label"] = "界" * 255
    result.models = [{"padding": "界" * 20000}]
    result = g._finish()
    assert len(json.dumps(result.model_dump()).encode()) <= 65536
    assert result.models == [] and len(result.edges) == 2
    assert result.coverage.search == "complete" and result.coverage.definitions == "partial"
    ids = {n["id"] for n in result.nodes}
    assert all(e["source"] in ids and e["target"] in ids for e in result.edges)


def test_model_denial_suppresses_partial_declarations():
    lab = Lab()
    original = lab.get_digital_twin_model_spec

    def denied(digital_twin_model_id, retry_strategy):
        if digital_twin_model_id == "Press":
            raise ServiceError(401, "Denied", {}, "synthetic")
        return original(digital_twin_model_id, retry_strategy)

    lab.get_digital_twin_model_spec = denied
    result = graph(lab).model(dtmi="dtmi:lab:Line;1")
    assert result.status == "unavailable" and result.root is None
    assert not result.edges and not result.models and not result.nodes
    assert result.coverage.reasons == ["access_denied"]
