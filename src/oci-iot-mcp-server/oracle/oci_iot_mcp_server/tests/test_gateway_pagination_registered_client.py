"""Exercise gateway lookup using the registered tools and synthetic OCI pages."""
import socket
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastmcp import Client
from oci.iot.models import DigitalTwinAdapterSummary, DigitalTwinInstanceSummary

from oracle.oci_iot_mcp_server import control_plane, server


@pytest.mark.asyncio
async def test_instances_page_tool_forwards_all_inputs(monkeypatch):
    args = {
        "iot_domain_id": "domain-1", "display_name": "gateway", "page": "cursor",
        "lifecycle_state": "ACTIVE", "sort_order": "ASC", "sort_by": "displayName",
        "opc_request_id": "req-1", "digital_twin_model_id": "model-1",
        "digital_twin_model_spec_uri": "dtmi:example:Gateway;1", "connectivity_type": "GATEWAY",
        "id": "twin-1", "limit": 25,
    }
    expected = {"items": [], "opc_next_page": None, "opc_request_id": "req-1",
                "page": "cursor", "limit": 25, "has_more": False}
    helper = Mock(return_value=expected)
    monkeypatch.setattr(server, "list_digital_twin_instances_page_record", helper)
    async with Client(server.mcp) as client:
        result = await client.call_tool("list_digital_twin_instances_page", args)
    assert result.structured_content == {"result": expected}
    helper.assert_called_once_with(**args)


def sdk_page(row, next_page=None):
    return SimpleNamespace(data=SimpleNamespace(items=[row]),
                           headers={"opc-next-page": next_page} if next_page else {})


@pytest.mark.asyncio
async def test_registered_gateway_lookup(monkeypatch):
    def block_network(*args, **kwargs):
        pytest.fail("offline MCP client attempted network access")

    monkeypatch.setattr(socket.socket, "connect", block_network)
    monkeypatch.setattr(socket, "create_connection", block_network)
    sdk = Mock(spec_set=["list_digital_twin_adapters", "list_digital_twin_instances",
                         "get_digital_twin_instance_content"])
    monkeypatch.setattr(control_plane, "get_iot_client", lambda: sdk)
    monkeypatch.setattr(server, "get_iot_client", lambda: sdk)
    domain = "domain-selected"
    adapter_name = "Boiler adapter"
    sdk.list_digital_twin_adapters.return_value = sdk_page(
        DigitalTwinAdapterSummary(id="adapter-selected", display_name=adapter_name, iot_domain_id=domain)
    )
    decoy = DigitalTwinInstanceSummary(id="decoy", display_name="Boiler gateway 01",
                                       iot_domain_id=domain, connectivity_type="GATEWAY",
                                       digital_twin_adapter_id="adapter-other")
    target = DigitalTwinInstanceSummary(id="matched", display_name="Boiler gateway 02",
                                        iot_domain_id=domain, connectivity_type="GATEWAY",
                                        digital_twin_adapter_id="adapter-selected")
    sdk.list_digital_twin_instances.side_effect = [
        sdk_page(decoy, "sdk-token-2"), sdk_page(decoy, "sdk-token-2"), sdk_page(target)
    ]
    metadata = {"_metadata": {"timeLastHeard": "2026-04-22T12:05:00Z"}}
    sample = {"temperatureC": 23.5, "observedAt": "2026-04-22T12:00:00Z"}
    sdk.get_digital_twin_instance_content.side_effect = [
        SimpleNamespace(data=metadata), SimpleNamespace(data={**metadata, "sample": sample}),
    ]
    instance_args = {"iot_domain_id": domain, "connectivity_type": "GATEWAY", "limit": 1}
    adapter_args = {"iot_domain_id": domain, "display_name": adapter_name}
    async with Client(server.mcp) as client:
        async def read(name, args):
            return (await client.call_tool(name, args)).structured_content

        names = {tool.name for tool in await client.list_tools()}
        assert {"list_digital_twin_instances", "list_digital_twin_instances_page"} <= names
        page = (await read("list_digital_twin_adapters_page", adapter_args))["result"]
        assert page["opc_next_page"] is None
        adapter_id, = {row["id"] for row in page["items"] if row["name"] == adapter_name}

        legacy = await read("list_digital_twin_instances", instance_args)
        first = (await read("list_digital_twin_instances_page", instance_args))["result"]
        assert legacy == {"result": first["items"]}
        assert first["has_more"] and first["opc_next_page"] == "sdk-token-2"
        assert len(first["items"]) == 1
        assert all(row["digital_twin_adapter_id"] != adapter_id for row in first["items"])
        # Stopping here leaves one row inspected, zero matches and an outstanding page.
        sdk.get_digital_twin_instance_content.assert_not_called()

        next_args = {**instance_args, "page": first["opc_next_page"]}
        last = (await read("list_digital_twin_instances_page", next_args))["result"]
        assert last["page"] == first["opc_next_page"]
        assert last["opc_next_page"] is None and not last["has_more"]
        rows = first["items"] + last["items"]
        assert len(rows) == 2
        assert all(row["connectivity_type"] == "GATEWAY" and row["iot_domain_id"] == domain for row in rows)
        matches = {row["id"]: row["name"] for row in rows if row["digital_twin_adapter_id"] == adapter_id}
        assert matches == {"matched": "Boiler gateway 02"}
        twin_id, = matches
        content_args = {"digital_twin_instance_id": twin_id, "should_include_metadata": True}
        for expected in [(None, None), (23.5, "2026-04-22T12:00:00Z")]:
            content = await read("get_digital_twin_instance_content", content_args)
            assert content["_metadata"] == metadata["_metadata"]
            observation = content.get("sample", {})
            assert (observation.get("temperatureC"), observation.get("observedAt")) == expected

    sdk.list_digital_twin_adapters.assert_called_once_with(**adapter_args)
    assert sdk.list_digital_twin_instances.call_args_list == [
        call(**instance_args), call(**instance_args), call(**next_args),
    ]
    assert sdk.get_digital_twin_instance_content.call_args_list == [call(**content_args)] * 2
