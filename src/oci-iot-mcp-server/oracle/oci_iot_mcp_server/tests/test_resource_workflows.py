from types import SimpleNamespace

from unittest.mock import Mock

import pytest
from fastmcp import Client as MCPClient
from oci.iot.models import IotDomain

from oracle.oci_iot_mcp_server import control_plane, server


@pytest.mark.asyncio
async def test_registered_inventories_preserve_empty_page_and_domain_conditional_update(monkeypatch):
    class Client:
        name = "before"

        def __getattr__(self, name):
            if name.startswith("list_"):
                return lambda **kwargs: SimpleNamespace(data=[], headers={"opc-next-page": "next"}, status=200)
            raise AttributeError(name)

        def get_iot_domain(self, **kwargs):
            return SimpleNamespace(data=IotDomain(id="domain", display_name=self.name), headers={"etag": "v1"}, status=200)

        def update_iot_domain(self, **kwargs):
            assert kwargs["iot_domain_id"] == "domain"
            assert kwargs["if_match"] == "v1"
            self.name = kwargs["update_iot_domain_details"].display_name
            return SimpleNamespace(
                data=None,
                headers={"opc-request-id": "request", "opc-work-request-id": "work"},
                status=202, request_id="request",
            )

    client = Client()
    monkeypatch.setattr(control_plane, "get_iot_client", lambda: client)
    monkeypatch.setattr(server, "get_iot_client", lambda: client)
    async with MCPClient(server.mcp) as registry:
        async def call(name, args):
            return (await registry.call_tool(name, args)).structured_content

        tools = {tool.name: tool for tool in await registry.list_tools()}
        assert len(tools) == 73
        assert "since" in tools["wait_for_twin_update"].input_schema["required"]
        assert "request_endpoint" in tools["invoke_raw_command_and_wait"].input_schema["required"]
        assert tools["get_iot_domain"].annotations.read_only_hint
        assert tools["invoke_raw_command"].annotations.destructive_hint
        assert not tools["get_data_api_token"].annotations.read_only_hint
        assert not tools["health_check"].annotations.open_world_hint
        for name, scope in [
            ("list_iot_domains", {"compartment_id": "c"}),
            ("list_iot_domain_groups", {"compartment_id": "c"}),
            ("list_work_requests", {"compartment_id": "c"}),
            ("list_work_request_errors", {"work_request_id": "w"}),
            ("list_work_request_logs", {"work_request_id": "w"}),
        ]:
            result = await call(name, {**scope, "include_page_info": True})
            assert result["result"]["items"] == []
            assert result["result"]["opc_next_page"] == "next"
        domain = {"iot_domain_id": "domain"}
        before = await call("get_iot_domain", domain)
        updated = await call("update_iot_domain", {**domain, "display_name": "after", "if_match": before["etag"]})
        assert updated["work_request_id"] == "work"
        assert updated["request_id"] == "request"
        assert updated["accepted"] is True
        assert (await call("get_iot_domain", domain))["name"] == "after"


@pytest.mark.parametrize("kwargs", [
    {"type": "DIRECT"}, {"type": "DIRECT", "db_allow_listed_identity_group_names": '[1]'},
    {"type": "APEX", "db_workspace_admin_initial_password": " "}, {"type": "ORDS"},
])
def test_data_access_requires_valid_type_specific_fields(monkeypatch, kwargs):
    monkeypatch.setattr(server, "get_iot_client", lambda: pytest.fail("unexpected write"))
    with pytest.raises(ValueError):
        server.configure_iot_domain_data_access("domain", **kwargs)
    with pytest.raises(ValueError):
        server.configure_iot_domain_group_data_access("group", '{"invalid":"shape"}')


def test_provisioning_preserves_async_work_handle(monkeypatch):
    client = Mock()
    client.create_iot_domain.return_value = SimpleNamespace(
        status=202, headers={"Opc-Request-Id": "request", "Opc-Work-Request-Id": "work"},
        data=IotDomain(id="domain", lifecycle_state="CREATING"),
    )
    monkeypatch.setattr(server, "get_iot_client", lambda: client)
    result = server.create_iot_domain(compartment_id="compartment", iot_domain_group_id="group", display_name="Factory")
    assert result["accepted"] and result["status"] == 202 and result["lifecycle_state"] == "CREATING"
    assert result["request_id"] == "request" and result["work_request_id"] == "work"
