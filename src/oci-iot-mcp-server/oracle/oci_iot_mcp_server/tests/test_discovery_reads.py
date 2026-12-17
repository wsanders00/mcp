from types import SimpleNamespace as NS
from unittest.mock import Mock

from oracle.oci_iot_mcp_server.discovery_reads import DiscoveryReads


def row(id="m", **kw):
    return dict(id=id, iot_domain_id="domain", lifecycle_state="ACTIVE", **kw)


def page(rows, token=None):
    return NS(data=NS(items=rows), headers={"opc-next-page": token} if token else {})


def test_empty_page_continues_and_exact_dtmi():
    client = Mock()
    client.list_digital_twin_models.side_effect = [
        page([], "p"),
        page([row(spec_uri="dtmi:test;1"), row("other", spec_uri="dtmi:test;10")]),
    ]
    issues = []
    reads = DiscoveryReads(client, "domain", issues.append)
    assert [r["id"] for r in reads.models(dtmi="dtmi:test;1")] == ["m"]
    assert reads.calls == 2
    assert client.list_digital_twin_models.call_args.kwargs["page"] == "p"
    assert client.list_digital_twin_models.call_args.kwargs["spec_uri_starts_with"] == "dtmi:test;1"


def test_conflict_scope_and_spec_gate():
    client = Mock()
    client.list_digital_twin_models.return_value = page(
        [row(spec_uri="dtmi:a;1"), row(spec_uri="dtmi:b;1"), dict(row("hidden"), iot_domain_id="elsewhere")]
    )
    issues = []
    reads = DiscoveryReads(client, "domain", issues.append)
    assert reads.models() == []
    assert reads.spec("m") is None
    assert not client.get_digital_twin_model_spec.called
    assert issues


def test_repeated_pages_and_failure_are_partial():
    client = Mock()
    client.list_digital_twin_instances.side_effect = [page([row("a")], "x"), page([], "x")]
    issues = []
    reads = DiscoveryReads(client, "domain", issues.append)
    assert len(reads.twins()) == 1
    assert "repeated_page" in issues
    client.list_digital_twin_relationships.side_effect = RuntimeError("SECRET")
    assert reads.relationships("a", "out") == []
    assert "read_failed" in issues
    assert all("SECRET" not in i for i in issues)


def test_successful_spec_gate_and_identity():
    client = Mock()
    client.list_digital_twin_models.return_value = page([row(spec_uri="dtmi:a;1")])
    client.get_digital_twin_model_spec.return_value = NS(data={"@id": "dtmi:a;1"})
    issues = []
    reads = DiscoveryReads(client, "domain", issues.append)
    reads.models(id="m")
    assert reads.spec("m") == {"@id": "dtmi:a;1"}
    client.get_digital_twin_model_spec.return_value = NS(data={"@id": "dtmi:a;2"})
    assert reads.spec("m") is None
    assert issues == ["spec_identity_mismatch"]


def test_limits_cancellation_and_deadline(monkeypatch):
    from threading import Event
    from oracle.oci_iot_mcp_server import discovery_reads

    client = Mock()
    issues = []
    event = Event()
    reads = DiscoveryReads(client, "domain", issues.append, cancel=event)
    event.set()
    assert reads.twins() == []
    assert issues == ["cancelled"]
    event.clear()
    monkeypatch.setattr(discovery_reads.time, "monotonic", lambda: reads._started + 16)
    assert reads.models() == []
    assert issues[-1] == "deadline"
    monkeypatch.setattr(discovery_reads.time, "monotonic", lambda: reads._started)
    reads.calls = 32
    assert reads.models() == []
    assert issues[-1] == "operation_limit"
    assert not client.list_digital_twin_models.called


def test_invalid_and_overreturned_pages():
    client = Mock()
    issues = []
    reads = DiscoveryReads(client, "domain", issues.append)
    client.list_digital_twin_instances.return_value = NS(data=None)
    assert reads.twins() == []
    assert not reads.complete
    client.list_digital_twin_instances.return_value = page([row(str(i)) for i in range(41)])
    assert reads.twins() == []
    assert issues[-1] == "over_return"
    assert reads.twins(id=42) == []
    assert issues[-1] == "invalid_selector"


def test_relationship_exact_filter_and_case_insensitive_headers():
    from oci._vendor.requests.structures import CaseInsensitiveDict

    client = Mock()
    issues = []
    client.list_digital_twin_relationships.return_value = NS(
        data=[row("edge", source_digital_twin_instance_id="t")], headers=CaseInsensitiveDict()
    )
    reads = DiscoveryReads(client, "domain", issues.append)
    assert reads.relationships("t", "out")[0]["id"] == "edge"
    assert reads.complete
    assert reads.relationships("x", "out") == []
    assert not reads.complete
    assert reads.relationships("t", "both") == []


def test_inventory_stops_at_visible_limit_but_joins_exhaust_pages():
    from oracle.oci_iot_mcp_server.everyday import Everyday

    client = Mock()
    first = page([row(str(i)) for i in range(40)], "more")
    client.list_digital_twin_models.side_effect = [first, first, page([row("last")])]
    preview = Everyday(client, "domain").inventory("models")
    assert preview["count"] == 40 and preview["truncated"] and preview["coverage"] == "partial"
    assert preview["gaps"] == ["output_limit"] and client.list_digital_twin_models.call_count == 1
    reads = DiscoveryReads(client, "domain", Mock())
    assert len(reads.models()) == 41 and reads.complete and reads.calls == 2


def test_service_denials_and_throttling_stop_followup_reads():
    from oci.exceptions import ServiceError
    from oracle.oci_iot_mcp_server.everyday import Everyday

    for status, reason in [(401, "access_denied"), (403, "access_denied"), (429, "rate_limited")]:
        client = Mock()
        client.list_digital_twin_instances.side_effect = [
            page([row("verified")], "more"),
            ServiceError(status, "SECRET", {}, "SECRET"),
        ]
        result = Everyday(client, "domain").inventory("twins")
        assert result["coverage"] == "partial" and reason in result["gaps"]
        assert "SECRET" not in str(result)
        if status in (401, 403):
            assert result["count"] == 0 and result["items"] == []
            assert "verified" not in str(result) and "ambiguous" not in result
        else:
            assert result["count"] == 1
        assert client.list_digital_twin_instances.call_count == 2
        client.list_digital_twin_models.assert_not_called()
        if status == 429:
            assert "Wait" in result["narrowing"]


def test_throttled_trace_recommends_wait_without_new_calls():
    from oci.exceptions import ServiceError
    from oracle.oci_iot_mcp_server.discovery_graph import DiscoveryGraph

    client = Mock()
    client.list_digital_twin_instances.side_effect = ServiceError(429, "SECRET", {}, "SECRET")
    trace = DiscoveryGraph(client, "domain", "both", 2).trace(twin_name="Line 4")
    assert trace.status == "partial" and "Wait" in trace.next_action
    assert trace.coverage.reasons == ["rate_limited"] and trace.coverage.sdk_calls == 1
    assert len(client.method_calls) == 1
