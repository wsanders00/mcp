# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

"""Exercise the generated SDK, including request preparation and response hooks."""

import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp import Client
from oci._vendor import requests
from oci.auth.signers import SecurityTokenSigner

from oracle.oci_iot_mcp_server import discovery, discovery_timing
from oracle.oci_iot_mcp_server.discovery_reads import DiscoveryReads
from oracle.oci_iot_mcp_server.everyday import Everyday
from oracle.oci_iot_mcp_server.tests.test_discovery_content import Stream

DOMAIN = "ocid1.iotdomain.oc1.phx.synthetic"
HIDDEN = "do-not-log-this-value"
URI = "dtmi:example:Monitor;1"


@pytest.fixture
def provider(monkeypatch):
    signer = Mock(spec=SecurityTokenSigner, side_effect=lambda req: req)
    signer.without_content_headers = signer
    context = SimpleNamespace(config={"region": "us-phoenix-1", "log_requests": True}, signer=signer)
    monkeypatch.setattr(discovery, "build_auth_context", lambda: context)
    state = SimpleNamespace(
        sent=[],
        events=[],
        status=200,
        stream_error=None,
        header_error=None,
        body=b'{"amount":0,"on":false,"description":"do-not-log-this-value",'
        b'"_metadata":{"amount":{"timeObserved":"2026-12-01T13:00:00Z"}}}',
        generation=0,
        change_at=None,
        headers={},
        raw=None,
    )
    monkeypatch.setattr(discovery, "auth_cache_selectors", lambda: (state.generation,))
    shared = {"lifecycleState": "ACTIVE", "iotDomainId": DOMAIN}
    replies = {
        "digitalTwinInstances": {
            "items": [
                dict(shared, id="t", displayName="Twin", digitalTwinModelId="m", digitalTwinModelSpecUri=URI)
            ]
        },
        "digitalTwinModels": {"items": [dict(shared, id="m", displayName="Model", specUri=URI)]},
        "spec": {
            "@type": "Interface",
            "@context": "dtmi:dtdl:context;3",
            "@id": URI,
            "contents": [
                {"@type": "Telemetry", "name": "amount", "schema": "double"},
                {"@type": "Property", "name": "on", "schema": "boolean"},
            ],
        },
    }

    def send(self, request, **kw):
        url = urlsplit(request.url)
        name = url.path.split("/")[-1]
        assert request.method == "GET" and url.netloc == "iot.us-phoenix-1.oci.oraclecloud.com"
        assert kw["verify"] and not kw["proxies"] and kw["timeout"] == (3, 5)
        state.sent.append(name)
        if name == state.change_at:
            state.generation += 1
        result = requests.Response()
        result.request, result.url = request, request.url
        result.headers["Content-Type"] = "application/json"
        result.status_code = 200
        if name == "content":
            assert parse_qs(url.query)["shouldIncludeMetadata"] == ["true"]
            assert kw["stream"] and request.headers["Accept-Encoding"] == "identity"
            if state.header_error:
                raise state.header_error
            result.status_code = state.status
            result.headers.update(state.headers)
            state.raw = result.raw = Stream(state.body, state.events, state.stream_error)
        else:
            result._content = json.dumps(replies[name]).encode()
            result._content_consumed = True
        return result

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


def run(provider):
    client = discovery.discovery_client(everyday=True)
    with discovery_timing.Call("readings", threading.Event(), lambda: True):
        result = Everyday(client, DOMAIN).readings(twin_id="t")
    assert provider.sent == ["digitalTwinInstances", "digitalTwinModels", "spec", "content"]
    assert HIDDEN not in str(result)
    return result


def test_sdk_projection_and_metrics(provider, caplog):
    with caplog.at_level(logging.DEBUG, logger=discovery_timing.__name__):
        result = run(provider)
    first, second = result["items"]
    assert first["value"] == 0 and first["observed_at"] == "2026-12-01T13:00:00Z"
    assert second["value"] is False and second["observed_at"] is None
    assert result["gaps"] == ["missing_timestamp"] and provider.raw.closed
    for value in (HIDDEN, DOMAIN, URI, "Twin", "https:", "13:00:00"):
        assert value not in caplog.text
    for marker in ("sdk=4 sends=4", "headers", "body", "validated", "sdk_return"):
        assert marker in caplog.text


@pytest.mark.parametrize("location", ["header_error", "stream_error"])
def test_timeout_retains_verified_identity_without_retry(provider, location):
    setattr(provider, location, requests.exceptions.ReadTimeout(HIDDEN))
    result = run(provider)
    assert result["gaps"] == ["content_timeout"]
    assert not result["items"] and result["model"]["id"] == "m" and result["twin"]["id"] == "t"
    assert provider.raw is None or provider.raw.closed


@pytest.mark.parametrize(
    "status, reason",
    [(401, "access_denied"), (403, "access_denied"), (429, "rate_limited"), (302, "redirect_refused")],
)
def test_status_wins_over_broken_body(provider, status, reason):
    provider.status = status
    provider.headers = {"Content-Length": "9999999", "Location": "https://other.invalid/"}
    provider.stream_error = requests.exceptions.ReadTimeout(HIDDEN)
    result = run(provider)
    assert result["gaps"] == [reason] and result["items"] == []
    assert provider.raw.closed and not provider.raw.reads
    if status in (401, 403):
        assert "twin" not in result and "model" not in result


def test_content_is_single_use_per_verified_operation(provider):
    reads = DiscoveryReads(discovery.discovery_client(everyday=True), DOMAIN, lambda _: None)
    reads.twins(id="t")
    assert reads.content("t")["on"] is False
    assert reads.content("t") is None and provider.sent.count("content") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("step, count", [("digitalTwinModels", 2), ("content", 4)])
async def test_binding_change_suppresses_inflight_response(provider, step, count):
    provider.change_at = step
    async with Client(discovery.build_discovery(DOMAIN, everyday=True)) as client:
        result = await client.call_tool_mcp("get_twin_readings", {"twin_id": "t"})
        assert result.is_error and not result.structured_content
        assert HIDDEN not in str(result.content) and URI not in str(result.content)
        assert len(provider.sent) == count
        assert (await client.call_tool_mcp("list_domain_inventory", {"kind": "models"})).is_error
        assert len(provider.sent) == count
