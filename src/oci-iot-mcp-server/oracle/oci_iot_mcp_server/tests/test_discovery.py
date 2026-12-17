"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Exercise the public discovery dispatch and the joins with synthetic SDK responses."""

import asyncio
from types import SimpleNamespace
from threading import Event
from unittest.mock import Mock

import pytest
from fastmcp import Client
from oci._vendor.requests.structures import CaseInsensitiveDict

from oracle.oci_iot_mcp_server import discovery, server
from oracle.oci_iot_mcp_server.discovery_graph import DiscoveryGraph
from oracle.oci_iot_mcp_server.discovery_reads import DiscoveryReads

DOMAIN = "ocid1.iotdomain.oc1.phx.synthetic"
HIDDEN = "private-marker"
NARROW = {"get_model_context", "trace_twin_relationships"}
EXTRA = {"list_domain_inventory", "get_twin_readings", "check_twin_configuration"}


def row(key, **fields):
    return {"id": key, "display_name": key, "lifecycle_state": "ACTIVE", "iot_domain_id": DOMAIN, **fields}


def model(key):
    return row(key, spec_uri=f"dtmi:lab:{key};1")


def spec(name, *items, **fields):
    return {
        "@context": "dtmi:dtdl:context;3",
        "@type": "Interface",
        "@id": model(name)["spec_uri"],
        "contents": list(items),
        "description": HIDDEN,
        **fields,
    }


def link(name, target=None):
    rel = {"@type": "Relationship", "name": name}
    if target:
        rel["target"] = model(target)["spec_uri"]
    return rel


def twin(key, kind):
    return row(key, digital_twin_model_id=kind, digital_twin_model_spec_uri=model(kind)["spec_uri"])


def edge(key, src, dst, name):
    return row(
        key, source_digital_twin_instance_id=src, target_digital_twin_instance_id=dst, content_path=name
    )


class Lab:
    def __init__(self):
        self.calls = []
        self.specs = {
            "Line": spec("Line", link("contains", "Press")),
            "Press": spec("Press", link("observedBy", "Sensor"), link("sibling")),
            "Env": spec("Env", extends="dtmi:lab:Sensor;1"),
            "Sensor": spec(
                "Sensor",
                {
                    "@type": ["Telemetry", "Temperature"],
                    "name": "temp",
                    "schema": "double",
                    "unit": "degreeCelsius",
                },
            ),
        }
        self.models = [model(k) for k in self.specs] + [model("Unknown")]
        self.twins = [
            twin("L", "Line"),
            twin("P", "Press"),
            twin("Q", "Press"),
            twin("T", "Env"),
            twin("S", "Unknown"),
        ]
        self.edges = [
            edge("one", "L", "P", "contains"),
            edge("two", "L", "Q", "contains"),
            edge("three", "P", "T", "observedBy"),
            edge("four", "Q", "S", "observedBy"),
        ]
        self.adapters = [row("a", auth_id=HIDDEN)]

    def _list(self, kind, **args):
        self.calls.append(kind)
        assert args.pop("iot_domain_id") == DOMAIN
        assert args.pop("lifecycle_state") == "ACTIVE"
        assert args.pop("limit") <= 40
        args.pop("retry_strategy")
        start = int(args.pop("page", 0))
        items = getattr(self, kind)
        for key, value in args.items():
            if key == "spec_uri_starts_with":
                items = [item for item in items if item["spec_uri"].startswith(value)]
            else:
                items = [item for item in items if item.get(key) == value]
        headers = CaseInsensitiveDict({"Opc-Next-Page": str(start + 1)} if start + 1 < len(items) else {})
        return SimpleNamespace(data=SimpleNamespace(items=items[start : start + 1]), headers=headers)

    def list_digital_twin_models(self, **args):
        return self._list("models", **args)

    def list_digital_twin_instances(self, **args):
        return self._list("twins", **args)

    def list_digital_twin_relationships(self, **args):
        return self._list("edges", **args)

    def list_digital_twin_adapters(self, **args):
        return self._list("adapters", **args)

    def get_digital_twin_model_spec(self, digital_twin_model_id, retry_strategy):
        self.calls.append("spec")
        if digital_twin_model_id not in self.specs:
            raise ValueError(HIDDEN)
        return SimpleNamespace(data=self.specs[digital_twin_model_id])

    def get_digital_twin_instance_content(
        self, digital_twin_instance_id, should_include_metadata, retry_strategy
    ):
        assert digital_twin_instance_id == "T" and should_include_metadata
        self.calls.append("content")
        return SimpleNamespace(
            data={
                "temp": 21.75,
                "password": HIDDEN,
                "_metadata": {
                    "temp": {"timeObserved": "2026-05-11T08:12:30Z"},
                    "timeLastHeard": "2026-05-11T09:34:00Z",
                },
            }
        )


def graph(lab, direction="out", depth=2):
    return DiscoveryGraph(lab, DOMAIN, direction, depth)


@pytest.mark.asyncio
@pytest.mark.parametrize("everyday", [False, True])
async def test_registered_catalog_and_scope(everyday, caplog):
    lab = Lab()
    factory = Mock(return_value=lab)
    app = discovery.build_discovery(DOMAIN, client_factory=factory, everyday=everyday)
    async with Client(app) as client:
        listing = await client.list_tools()
        assert {t.name for t in listing} == NARROW | (EXTRA if everyday else set())
        for name, args in [
            ("get_data_api_token", {}),
            ("invoke_raw_command", {}),
            ("delete_digital_twin_model", {}),
            ("get_digital_twin_instance_content", {}),
            ("get_twin_platform_context", {}),
            ("trace_twin_relationships", {"twin_id": "L", "iot_domain_id": HIDDEN}),
            ("get_model_context", {"dtmi": "https://invalid.example"}),
            ("get_model_context", {}),
            ("get_model_context", {"model_name": "Env", "dtmi": "dtmi:lab:Env;1"}),
            ("trace_twin_relationships", {"twin_id": "L", "depth": True}),
            ("trace_twin_relationships", {"twin_id": "L", "depth": 4}),
            ("trace_twin_relationships", {"twin_name": " ", "direction": "both"}),
            ("trace_twin_relationships", {"twin_id": HIDDEN + "/.."}),
            ("check_twin_configuration", {"twin_id": "T", "profile": HIDDEN}),
            ("list_domain_inventory", {"kind": HIDDEN}),
        ]:
            reply = await client.call_tool_mcp(name, args)
            assert reply.is_error, name
            assert HIDDEN not in str(reply.content)
        if not everyday:
            for name in EXTRA:
                assert (await client.call_tool_mcp(name, {"twin_id": "T"})).is_error
        factory.assert_not_called()
        result = await client.call_tool("get_model_context", {"model_name": "Env"})
        data = result.structured_content
        assert data["models"][0]["capabilities"][0]["unit"] == "degreeCelsius"
        assert "degreeCelsius" in result.content[0].text
        assert HIDDEN not in str(result.content)
        assert "content" not in lab.calls
        result = await client.call_tool("trace_twin_relationships", {"twin_name": "L"})
        data = result.structured_content
        assert data["status"] == "partial"
        assert data["coverage"]["search"] == "complete"
        assert data["coverage"]["definitions"] == "partial"
        assert {n["id"] for n in data["nodes"]} == {"L", "P", "Q", "T", "S"}
        assert [e["declaration"] for e in data["edges"]] == ["compatible"] * 3 + ["unknown"]
        assert HIDDEN not in str(result.content)
        factory.assert_called_once()
        if everyday:
            for kind in ("models", "twins", "relationships", "adapters"):
                items = await client.call_tool("list_domain_inventory", {"kind": kind})
                assert items.structured_content["count"] == len(
                    getattr(lab, "edges" if kind == "relationships" else kind)
                )
                assert HIDDEN not in str(items.content)
            check = await client.call_tool("check_twin_configuration", {"twin_name": "T"})
            assert "unknown" in str(check.content) and "content" not in lab.calls
            reading = await client.call_tool("get_twin_readings", {"twin_id": "T"})
            assert reading.structured_content["items"][0]["value"] == 21.75
            assert "08:12:30" in str(reading.content)
            assert "09:34" not in str(reading.content)
            assert HIDDEN not in str(reading.content)
    assert HIDDEN not in caplog.text


def test_two_directions_cycles_ambiguity_and_scope():
    lab = Lab()
    result = graph(lab, "in").trace(twin_id="T")
    assert [(e["source"], e["target"]) for e in result.edges] == [("P", "T"), ("L", "P")]
    assert result.status == "ok"
    lab.edges.append(edge("cycle", "Q", "P", "sibling"))
    result = graph(lab, "both", 3).trace(twin_name="P")
    assert len({e["id"] for e in result.edges}) == len(result.edges) == 5
    assert any(e["declaration"] == "unconstrained" for e in result.edges)
    lab.twins.append(dict(twin("Z", "Press"), display_name="P"))
    result = graph(lab).trace(twin_name="P")
    assert result.status == "ambiguous" and len(result.candidates) == 2 and not result.edges
    assert graph(lab).trace(twin_name="missing").status == "not_found"
    lab.edges.insert(0, edge("bad", "L", HIDDEN, "contains"))
    lab.twins.append(dict(twin(HIDDEN, "Env"), iot_domain_id="elsewhere"))
    result = graph(lab).trace(twin_id="L")
    assert "unverified_endpoint" in result.coverage.reasons
    assert HIDDEN not in result.model_dump_json()


def test_model_reverse_bounded_partial_and_forward():
    lab = Lab()
    forward = graph(lab).model(dtmi="dtmi:lab:Line;1")
    assert [e["path"] for e in forward.edges] == ["contains", "observedBy"]
    reverse = graph(lab, "in").model(model_name="Sensor")
    assert [e["path"] for e in reverse.edges] == ["observedBy", "contains"]
    assert reverse.status == "partial" and reverse.coverage.search == "partial"
    assert all(e["evidence"] == "declared" for e in reverse.edges)
    lab.models.extend([model(f"More{i}") for i in range(12)])
    result = graph(lab, "in").model(model_name="Line")
    assert "reverse_scan_limit" in result.coverage.reasons
    assert result.coverage.sdk_calls <= 32


def test_unsafe_or_conflicting_fields_are_never_used_as_evidence():
    lab = Lab()
    lab.twins[0]["digital_twin_model_id"] = "Sensor"
    lab.twins[0]["display_name"] = "<do something>\n" + HIDDEN
    lab.edges[0]["content_path"] = "invalid/" + HIDDEN
    lab.edges[1]["target_digital_twin_instance_id"] = "http://invalid.example"
    result = graph(lab).trace(twin_id="L")
    assert not result.edges
    assert "unresolved_model_identity" in result.coverage.reasons
    assert HIDDEN not in result.model_dump_json()
    assert not lab.calls.count("spec")


def test_partial_coverage_and_missing_model_identity():
    lab = Lab()
    lab.twins[0].pop("digital_twin_model_spec_uri")
    lab.twins[1].pop("digital_twin_model_id")
    lab.twins[1].pop("digital_twin_model_spec_uri")
    lab.edges[1]["content_path"] = "undeclared"
    result = graph(lab).trace(twin_id="L")
    assert result.nodes[0]["model"] == "dtmi:lab:Line;1"
    assert result.nodes[1]["model"] is None
    assert result.edges[1]["declaration"] == "undeclared"
    lab.twins[0]["digital_twin_model_id"] = "../outside"
    assert "invalid_model_reference" in graph(lab).trace(twin_id="L").coverage.reasons


def test_content_requires_unique_verified_twin():
    lab = Lab()
    issues = []
    reads = DiscoveryReads(lab, DOMAIN, issues.append)
    assert reads.content("T") is None
    reads.twins()
    assert reads.content("T") is None
    reads.twins(name="T")
    assert reads.content("L") is None and "content" not in lab.calls
    assert reads.content("T")["temp"] == 21.75


@pytest.mark.asyncio
async def test_busy_and_cancel_stop_new_sdk_work():
    lab = Lab()
    entered, release = Event(), Event()
    impl = lab.list_digital_twin_instances

    def delayed(**args):
        entered.set()
        release.wait(3)
        return impl(**args)

    lab.list_digital_twin_instances = delayed
    app = discovery.build_discovery(DOMAIN, client_factory=lambda: lab)
    async with Client(app) as client:
        pending = asyncio.create_task(client.call_tool("trace_twin_relationships", {"twin_id": "T"}))
        assert await asyncio.to_thread(entered.wait, 2)
        try:
            busy = await client.call_tool_mcp("get_model_context", {"model_name": "Line"})
            assert busy.is_error
        finally:
            release.set()
        await pending


def test_transport_guard_and_auth(monkeypatch):
    context = SimpleNamespace(
        config={"region": "us-phoenix-1", "log_requests": True, "additional_user_agent": "oci-iot-mcp/1.1.0"},
        signer=object(),
    )
    session = SimpleNamespace(request=Mock(return_value=True))
    base = SimpleNamespace(session=session, endpoint="https://iot.us-phoenix-1.oci.oraclecloud.com/20250531")
    factory = Mock(return_value=SimpleNamespace(base_client=base))
    monkeypatch.setattr(discovery, "build_auth_context", lambda: context)
    monkeypatch.setattr(discovery.oci.iot, "IotClient", factory)
    original = session.request
    discovery.discovery_client()
    assert factory.call_args.args[0]["additional_user_agent"] == "oci-iot-mcp/1.1.0"
    assert not factory.call_args.args[0]["log_requests"]
    assert context.config["log_requests"] is True
    assert session.request("GET", base.endpoint + "/digitalTwinModels")
    assert original.call_args.kwargs["allow_redirects"] is False
    for method, resource in [
        ("POST", "/digitalTwinModels"),
        ("GET", "/digitalTwinAdapters"),
        ("GET", "/digitalTwinInstances/T/content"),
        ("GET", "/iotDomains"),
    ]:
        with pytest.raises(RuntimeError):
            session.request(method, base.endpoint + resource)
    with pytest.raises(RuntimeError):
        base._reset_session()
    assert original.call_count == 1


@pytest.mark.parametrize("mode", ["--explore-domain", "--read-only-domain"])
def test_entry_strict_mode(monkeypatch, mode):
    run = Mock()
    monkeypatch.setattr(server.mcp, "run", Mock(side_effect=AssertionError))
    monkeypatch.setattr(discovery.FastMCP, "run", run)
    monkeypatch.setattr(discovery, "auth_cache_selectors", lambda: ())
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")
    for argv in [[mode], [mode, "wrong"], [mode, DOMAIN, "--shared-http"], [mode, DOMAIN, mode]]:
        monkeypatch.setattr("sys.argv", ["server", *argv])
        with pytest.raises(SystemExit):
            server.main()
    run.assert_not_called()
    monkeypatch.setattr("sys.argv", ["server", mode, DOMAIN])
    server.main()
    run.assert_called_once_with(transport="stdio", show_banner=False)


def test_explicit_bounds_and_partial_search(monkeypatch):
    from oracle.oci_iot_mcp_server import discovery_graph

    lab = Lab()
    monkeypatch.setattr(discovery_graph, "MAX_NODES", 1)
    assert "node_limit" in graph(lab).trace(twin_id="L").coverage.reasons
    assert "node_limit" in graph(lab).model(model_name="Line").coverage.reasons
    monkeypatch.setattr(discovery_graph, "MAX_NODES", 40)
    monkeypatch.setattr(discovery_graph, "MAX_EDGES", 1)
    assert "edge_limit" in graph(lab).trace(twin_id="L").coverage.reasons
    assert "edge_limit" in graph(lab).model(model_name="Line").coverage.reasons
    lab.twins.extend([dict(twin(f"x{i}", "Press"), display_name="repeated") for i in range(12)])
    answer = graph(lab).trace(twin_name="repeated")
    assert answer.status == "ambiguous" and len(answer.candidates) == 10
    assert answer.coverage.search == "partial"
    lab.twins[0]["iot_domain_id"] = "other-domain"
    answer = graph(lab).trace(twin_id="L")
    assert answer.status == "partial" and not answer.root
    assert not graph(lab).model(model_name="missing").root
    lab.models[0]["spec_uri"] = "https://example.invalid"
    assert graph(lab).model(model_name="Line").status == "partial"


def test_result_budget_never_returns_fragments():
    lab = Lab()
    large = graph(lab)
    large.result.nodes = [{"label": "a" * 250} for _ in range(300)]
    large.result.models = [{"dtmi": "dtmi:lab:Line;1"}]
    result = large._finish()
    assert result.nodes == result.models == []
    assert result.status == "partial" and result.coverage.search == "partial"
    assert "result_limit" in result.coverage.reasons


def test_configuration_conflicting_target_and_recursive_contract():
    lab = Lab()
    lab.edges[0]["target_digital_twin_instance_id"] = "T"
    assert graph(lab).trace(twin_id="L").edges[0]["declaration"] == "target_mismatch"
    lab.specs["Env"]["extends"] = "dtmi:lab:Env;1"
    result = graph(lab).trace(twin_id="L")
    assert "definition_cycle" in result.coverage.reasons
    assert result.edges[0]["declaration"] == "unknown"
    lab.specs["Line"]["contents"][0]["target"] = "dtmi:lab:Line;1"
    assert len(graph(lab, "both", 3).model(model_name="Line").edges) == 1


def test_scoped_data_errors_limits_and_duplicate_bindings():
    lab = Lab()
    errors = []
    reads = DiscoveryReads(lab, DOMAIN, errors.append)
    lab.models[0]["invalid"] = HIDDEN
    assert "invalid" not in reads.models(name="Line")[0]
    lab.models[0]["spec_uri"] = "dtmi:lab:Line;2"
    assert not reads.models(id="Line")
    assert reads.spec("Line") is None and "conflicting_record" in errors
    lab.twins[0]["gateways"] = ["G"]
    assert reads.twins(id="L")[0]["gateways"] == ["G"]
    lab.twins[0]["gateways"] = {"unsafe": HIDDEN}
    assert "gateways" not in reads.twins(id="L")[0]
    lab.twins[0]["display_name"] = {"unsafe": HIDDEN}
    assert reads.twins(id="L") == []
    lab.twins[0]["id"] = "path/query"
    assert not reads.twins(id="path/query")
    assert reads.models(name="Press")
    lab.specs["Press"] = {"@id": "dtmi:lab:Press;1", "blob": "x" * 65537}
    assert reads.spec("Press") is None
    lab.specs["Press"] = {"unsafe": set()}
    assert reads.spec("Press") is None
    for _ in range(11):
        reads.spec("Press")
    assert errors[-1] == "spec_limit"
    assert HIDDEN not in str(errors)


@pytest.mark.asyncio
async def test_changed_auth_configuration_never_silently_rebinds(monkeypatch):
    first = Mock(side_effect=[("first",), ("second",)])
    factory = Mock()
    monkeypatch.setattr(discovery, "auth_cache_selectors", first)
    monkeypatch.setattr(discovery, "discovery_client", factory)
    async with Client(discovery.build_discovery(DOMAIN)) as client:
        err = await client.call_tool_mcp("get_model_context", {"model_name": "Line"})
        assert err.is_error
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_failed_construction_is_redacted(caplog):
    async with Client(
        discovery.build_discovery(DOMAIN, client_factory=Mock(side_effect=ValueError(HIDDEN)))
    ) as client:
        err = await client.call_tool_mcp("get_model_context", {"model_name": "Line"})
        assert err.is_error
        assert HIDDEN not in str(err.content)
    assert HIDDEN not in caplog.text


@pytest.mark.parametrize("parser_error", [False, True])
def test_actual_sdk_reads_without_debug_logging_and_never_retries(monkeypatch, parser_error, caplog, capsys):
    from oci._vendor import requests
    from oci.auth.signers import SecurityTokenSigner
    from urllib3.exceptions import HeaderParsingError

    context = SimpleNamespace(
        config={"region": "us-phoenix-1", "log_requests": True, "additional_user_agent": "oci-iot-mcp/1.1.0"},
        signer=Mock(spec=SecurityTokenSigner),
    )
    monkeypatch.setattr(discovery, "build_auth_context", lambda: context)
    response = requests.Response()
    response.status_code = 200
    response.headers["content-type"] = "application/json"
    response._content = b'{"items":[]}'
    send = Mock(return_value=response)
    if parser_error:
        send.side_effect = HeaderParsingError([], HIDDEN.encode())
    monkeypatch.setattr(requests.Session, "request", send)
    client = discovery.discovery_client(everyday=True)
    assert client.base_client.logger.disabled and not client.base_client.session.trust_env
    issues = []
    reader = DiscoveryReads(client, DOMAIN, issues.append)
    assert reader.twins(name=HIDDEN) == []
    send.assert_called_once()
    assert send.call_args.args[0] == "GET"
    assert send.call_args.kwargs["allow_redirects"] is False
    assert issues == (["read_failed"] if parser_error else [])
    captured = capsys.readouterr()
    assert HIDDEN not in caplog.text + captured.out + captured.err
