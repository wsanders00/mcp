from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from fastmcp import Client

import pytest

from oracle.oci_iot_mcp_server import data_plane, resolvers, server
from oracle.oci_iot_mcp_server.tool_models import DataApiTokenModel


def test_wait_for_twin_update_returns_first_matching_content_path(monkeypatch):
    monkeypatch.setattr(
        server,
        "wait_for_twin_update_impl",
        lambda **_: {
            "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
            "content_path": "temperature",
            "value": 72,
            "time_observed": "2026-03-26T12:00:05Z",
        },
    )

    result = server.wait_for_twin_update(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        content_path="temperature",
        since="2026-03-26T12:00:00Z",
        timeout=30,
    )

    assert result["ok"] is True
    assert result["data"]["content_path"] == "temperature"


def test_wait_for_twin_update_requires_since():
    result = server.wait_for_twin_update(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        since="",
        timeout=30,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_input"


def test_list_recent_rejected_data_for_twin_sorts_by_time_received_desc(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        server, "_resolve_twin_with_data_plane_access",
        lambda **kw: ({"id": "twin"}, {"data_host": "data", "domain_short_id": "factory"},
                      SimpleNamespace(access_token="synthetic")),
    )
    monkeypatch.setattr(
        server, "list_rejected_data_records",
        lambda **kw: [
            {"digital_twin_instance_id": "twin", "id": "r-older", "time_received": "2026-03-26T14:00:00.1234567+02:00"},
            {"digital_twin_instance_id": "twin", "id": "r-newer", "time_received": "2026-03-26T12:00:00.1234568Z"},
        ],
    )

    result = server.list_recent_rejected_data_for_twin(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        limit=20,
    )

    assert result["ok"] is True
    assert result["data"][0]["id"] == "r-newer"


def test_list_recent_rejected_data_for_twin_rejects_limit_above_100():
    result = server.list_recent_rejected_data_for_twin(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        limit=101,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_input"


class FrozenDateTime:
    @staticmethod
    def now(tz=None):
        return datetime(2026, 3, 26, 12, 0, 0, tzinfo=UTC)


def test_list_recent_raw_commands_for_twin_passes_through_impl_error(monkeypatch):
    monkeypatch.setattr(
        server,
        "list_recent_raw_commands_for_twin_impl",
        lambda **kwargs: {"ok": False, "error": {"code": "resource_not_found"}},
    )

    result = server.list_recent_raw_commands_for_twin(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        limit=20,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "resource_not_found"


def test_list_recent_rejected_data_for_twin_passes_through_impl_error(monkeypatch):
    monkeypatch.setattr(
        server,
        "list_recent_rejected_data_for_twin_impl",
        lambda **kwargs: {"ok": False, "error": {"code": "resource_not_found"}},
    )

    result = server.list_recent_rejected_data_for_twin(
        digital_twin_instance_id="ocid1.digitaltwininstance.oc1..aaaa",
        limit=20,
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "resource_not_found"


def test_invoke_raw_command_and_wait_impl_returns_resolved_error(monkeypatch):
    monkeypatch.setattr(
        server,
        "_resolve_twin_with_data_plane_access",
        lambda **kwargs: {"ok": False, "error": {"code": "resource_not_found"}},
    )

    result = server.invoke_raw_command_and_wait_impl(
        digital_twin_instance_name="pump-01",
        request_endpoint="/v1/cmd",
        request_data_format="TEXT",
        request_data="PING",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "resource_not_found"


@pytest.fixture
def command_target(monkeypatch):
    twin = {"id": "twin-1", "iot_domain_id": "domain-1", "name": "Pump"}
    monkeypatch.setattr(resolvers, "get_digital_twin_instance_record", lambda **kw: twin)
    context = {"data_host": "group.data.iot.us-ashburn-1.oci.oraclecloud.com", "domain_short_id": "factory"}
    monkeypatch.setattr(server, "_resolve_data_plane_access",
                        lambda **kw: (context, SimpleNamespace(access_token="synthetic")))
    sdk = Mock()
    sdk.invoke_raw_command.return_value = SimpleNamespace(
        status=202, headers={"Opc-Request-Id": "opc-123"}, data=None,
    )
    monkeypatch.setattr(server, "submit_raw_command", sdk.invoke_raw_command)
    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr(server, "time", clock)
    monkeypatch.setattr(data_plane, "time", clock)
    monkeypatch.setattr(server, "datetime", FrozenDateTime)
    return sdk.invoke_raw_command


COMMAND = dict(digital_twin_instance_id="twin-1", request_endpoint="/cmd", request_data_format="TEXT",
               request_data="PING", opc_retry_token="stable-1", timeout=3)


@pytest.mark.asyncio
async def test_registered_command_never_claims_previous_delivery(monkeypatch, command_target):
    previous = {"id": "previous", "digital_twin_instance_id": "twin-1", "request_endpoint": "/cmd",
                "request_data_format": "TEXT", "time_created": "2026-03-26T11:59:59Z",
                "delivery_status": "COMPLETED"}
    fetch = Mock(return_value={"items": [previous], "hasMore": False})
    monkeypatch.setattr(data_plane, "_get_json", fetch)
    async with Client(server.mcp) as client:
        result = (await client.call_tool("invoke_raw_command_and_wait", COMMAND)).structured_content
    command_target.assert_called_once()
    assert command_target.call_args.kwargs["opc_retry_token"] == "stable-1"
    assert fetch.call_args.kwargs["timeout"] == 3
    data = result["data"]
    assert data["submission"] == "accepted" and data["opc_request_id"] == "opc-123"
    assert data["delivery"] == "unconfirmed" and data["ords_record_id"] is None
    assert "COMPLETED" not in str(result)


@pytest.mark.parametrize("overrides", [
    {"timeout": 0}, {"request_endpoint": " "}, {"iot_domain_id": "other"},
    {"digital_twin_instance_name": "Other"}, {"request_data": {"secret": "private-marker"}},
    {"request_data_format": "BINARY", "request_data": "invalid!"},
])
def test_invalid_command_never_submits(command_target, overrides):
    result = server.invoke_raw_command_and_wait(**{**COMMAND, **overrides})
    assert result["error"]["code"] == "invalid_input"
    assert "private-marker" not in str(result)
    command_target.assert_not_called()


@pytest.mark.parametrize("failure,code", [(TimeoutError(), "timeout"), (RuntimeError("private-marker"), "data_plane_error")])
def test_post_submission_failure_keeps_evidence(monkeypatch, command_target, failure, code):
    monkeypatch.setattr(data_plane, "_get_json", Mock(side_effect=failure))
    error = server.invoke_raw_command_and_wait(**COMMAND)["error"]
    assert error["code"] == code
    assert error["details"]["submission"] == "accepted"
    assert error["details"]["opc_request_id"] == "opc-123"
    assert "Do not resend" in error["retry_hint"] and "private-marker" not in str(error)
    command_target.assert_called_once()


@pytest.mark.parametrize("count", [0, 1, 2])
def test_candidate_metadata_is_never_proof(monkeypatch, command_target, count):
    rows = [{"id": f"row-{index}", "digital_twin_instance_id": "twin-1", "request_endpoint": "/cmd",
             "request_data_format": "TEXT", "time_created": "2026-03-26T12:00:01Z",
             "delivery_status": "COMPLETED"} for index in range(count)]
    monkeypatch.setattr(server, "list_raw_command_records", lambda **kw: rows)
    result = server.invoke_raw_command_and_wait(**COMMAND)["data"]
    assert len(result["candidates"]) == count
    assert result["request_id"] == result["ords_record_id"] == ("row-0" if count == 1 else None)
    assert result["delivery"] == "unconfirmed"
    command_target.assert_called_once()


def test_unknown_submission_never_recommends_replay(command_target, caplog):
    command_target.side_effect = ValueError("private-marker")
    error = server.invoke_raw_command_and_wait(**COMMAND)["error"]
    assert error["details"]["submission"] == "unknown"
    assert "private-marker" not in str(error) + caplog.text
    assert "Do not resend" in error["retry_hint"]
    command_target.assert_called_once()


def test_wait_for_twin_update_impl_handles_error_and_success_paths(monkeypatch):
    token = DataApiTokenModel.model_validate(
        {
            "access_token": "token-123",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": "2026-03-26T13:00:00Z",
        }
    )
    monkeypatch.setattr(
        server,
        "_resolve_twin_with_data_plane_access",
        lambda **kwargs: {"ok": False, "error": {"code": "resource_not_found"}},
    )
    assert server.wait_for_twin_update_impl(digital_twin_instance_name="pump-01", since="2026-03-26T12:00:00Z")[
        "error"
    ]["code"] == "resource_not_found"

    monkeypatch.setattr(
        server,
        "_resolve_twin_with_data_plane_access",
        lambda **kwargs: ({"id": "twin-1"}, {"data_host": "data.example.com", "domain_short_id": "abc123"}, token),
    )
    monkeypatch.setattr(server, "build_ords_base_url", lambda context: "https://example.com/base")
    monkeypatch.setattr(
        server,
        "list_snapshot_records",
        lambda **kwargs: [
            {"content_path": "humidity", "time_observed": "2026-03-26T12:00:00Z"},
            {"content_path": "temperature", "time_observed": "2026-03-26T12:00:01Z", "value": 72},
        ],
    )
    monkeypatch.setattr(
        server,
        "wait_for_snapshot_update",
        lambda **kwargs: kwargs["fetch_rows"](10)[0],
    )
    assert server.wait_for_twin_update_impl(
        digital_twin_instance_id="twin-1",
        content_path="temperature",
        since="2026-03-26T12:00:00Z",
    ) == {"content_path": "temperature", "time_observed": "2026-03-26T12:00:01Z", "value": 72}

    monkeypatch.setattr(
        server,
        "wait_for_snapshot_update",
        lambda **kwargs: (_ for _ in ()).throw(ValueError("bad timestamp")),
    )
    assert server.wait_for_twin_update_impl(
        digital_twin_instance_id="twin-1",
        since="bad",
    )["error"]["code"] == "invalid_input"

    monkeypatch.setattr(
        server,
        "wait_for_snapshot_update",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("feed unavailable")),
    )
    assert server.wait_for_twin_update_impl(
        digital_twin_instance_id="twin-1",
        since="2026-03-26T12:00:00Z",
    )["error"]["code"] == "data_plane_error"


def test_list_recent_rejected_data_for_twin_impl_handles_error_and_success_paths(monkeypatch):
    token = DataApiTokenModel.model_validate(
        {
            "access_token": "token-123",
            "token_type": "Bearer",
            "expires_in": 3600,
            "expires_at": "2026-03-26T13:00:00Z",
        }
    )
    monkeypatch.setattr(
        server,
        "_resolve_twin_with_data_plane_access",
        lambda **kwargs: ({"id": "twin-1"}, {"data_host": "data.example.com", "domain_short_id": "abc123"}, token),
    )
    monkeypatch.setattr(server, "build_ords_base_url", lambda context: "https://example.com/base")
    monkeypatch.setattr(
        server,
        "list_rejected_data_records",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("feed unavailable")),
    )
    assert server.list_recent_rejected_data_for_twin_impl(digital_twin_instance_id="twin-1")["error"]["code"] == (
        "data_plane_error"
    )

    monkeypatch.setattr(
        server,
        "list_rejected_data_records",
        lambda **kwargs: [{"id": "rej-1", "digital_twin_instance_id": "twin-1", "time_received": "bad"}],
    )
    assert server.list_recent_rejected_data_for_twin_impl(
        digital_twin_instance_id="twin-1",
        since="2026-03-26T12:00:00Z",
    )["unusable_time_count"] == 1

    monkeypatch.setattr(
        server,
        "list_rejected_data_records",
        lambda **kwargs: [
            {"id": "rej-1", "digital_twin_instance_id": "twin-1", "time_received": "2026-03-26T12:00:00Z"},
            {"id": "rej-2", "digital_twin_instance_id": "twin-2", "time_received": "2026-03-26T12:00:00Z"},
            {"id": "rej-3", "digital_twin_instance_id": "twin-1", "time_received": "2026-03-26T11:00:00Z"},
        ],
    )
    assert server.list_recent_rejected_data_for_twin_impl(
        digital_twin_instance_id="twin-1",
        since="2026-03-26T11:59:00Z",
    )["data"] == [{"id": "rej-1", "digital_twin_instance_id": "twin-1", "time_received": "2026-03-26T12:00:00Z"}]


def test_server_health_check_and_main_cover_success_and_error_paths(monkeypatch):
    assert server.health_check()["service"] == "oci-iot-mcp-server"

    monkeypatch.setattr(server.sys, "argv", ["server"])
    runs = []
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: runs.append(kwargs))
    server.main()
    assert runs == [{"transport": "stdio"}]

    logged = []
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(server.logger, "error", lambda message: logged.append(message))

    with pytest.raises(RuntimeError, match="boom"):
        server.main()

    assert logged == ["Error running MCP server"]

@pytest.mark.parametrize("parser_error", [False, True])
def test_sdk_command_transport_has_one_attempt(monkeypatch, parser_error):
    from oci._vendor import requests
    from oci.auth.signers import SecurityTokenSigner
    from urllib3.exceptions import HeaderParsingError
    from oracle.oci_iot_mcp_server import control_plane

    signer = Mock(spec=SecurityTokenSigner)
    selected = SimpleNamespace(config={"region": "us-phoenix-1"}, signer=signer)
    monkeypatch.setattr(control_plane, "get_iot_client", lambda: SimpleNamespace(base_client=selected))
    monkeypatch.setenv("OCI_HEADER_PARSING_ERROR_MAX_RETRIES", "2")
    response = requests.Response()
    response.status_code = 202
    response.headers["opc-request-id"] = "oci-1"
    response._content = b""
    send = Mock(return_value=response)
    if parser_error:
        send.side_effect = HeaderParsingError([], b"private-marker")
    monkeypatch.setattr(requests.Session, "request", send)
    result = server.invoke_raw_command("twin-1", "/cmd", "TEXT", "PING")
    send.assert_called_once()
    assert send.call_args.kwargs["allow_redirects"] is False
    assert "private-marker" not in str(result)
    if parser_error:
        assert result["error"]["details"]["submission"] == "unknown"
    else:
        assert result["status"] == 202 and result["request_id"] == "oci-1"


def test_malformed_time_window_and_expired_wait_do_no_reads(monkeypatch):
    monkeypatch.setattr(server, "_resolve_twin_with_data_plane_access", lambda **kw: pytest.fail("unexpected read"))
    since = "2026-04-01T00:00:00Z"
    assert not server.wait_for_twin_update(since=since, timeout=0)["ok"]
    assert not server.list_recent_raw_commands_for_twin(since=since, until="2026-03-31T23:59:00Z")["ok"]
    assert not server.list_recent_rejected_data_for_twin(since="2026-03-31T23:59:00")["ok"]


def test_lookup_reports_refusal_of_specific_record(monkeypatch):
    context = {"data_host": "group.data.iot.us-phoenix-1.oci.oraclecloud.com", "domain_short_id": "factory"}
    monkeypatch.setattr(server, "_resolve_data_plane_access",
                        lambda **kw: (context, SimpleNamespace(access_token="synthetic")))
    monkeypatch.setattr(data_plane, "_get_json", lambda **kw: {"id": "ords-1", "delivery_status": "REFUSED"})
    result = server.get_raw_command_by_request_id(request_id="ords-1", iot_domain_id="domain")
    assert result["data"]["delivery"] == "failed"
