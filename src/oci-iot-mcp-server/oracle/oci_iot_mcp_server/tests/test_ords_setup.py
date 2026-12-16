from types import SimpleNamespace as S
from unittest.mock import Mock

import pytest
from oracle.oci_iot_mcp_server.ords_setup import find_identity_domain


@pytest.mark.parametrize('regional', [False, True])
def test_signed_filters_and_exact_detail(regional):
    host = 'idcs-example.identity.us-phoenix-1.oci.oraclecloud.com' if regional else 'idcs-example.identity.oraclecloud.com'
    detail = S(id='iam-1', lifecycle_state='ACTIVE', url=None, home_region_url=None)
    setattr(detail, 'home_region_url' if regional else 'url', f'https://{host}')
    client = Mock()
    client.list_domains.return_value = S(data=[S(id='iam-1')], headers={})
    client.get_domain.return_value = S(data=detail)
    assert find_identity_domain(client, host=host, compartment_id='tenancy') is detail
    assert client.list_domains.call_count == 2
    assert client.get_domain.call_count == 1


def test_repeating_pages_emit_no_match():
    client = Mock()
    client.list_domains.return_value = S(data=[], headers={'opc-next-page': 'same'})
    with pytest.raises(ValueError, match='incomplete'):
        find_identity_domain(client, host='idcs-example.identity.oraclecloud.com', compartment_id='tenancy')
    client.get_domain.assert_not_called()


@pytest.mark.parametrize('answer,expected', [('idcs-example.identity.oraclecloud.com', 0), ('no', 1)])
def test_operator_confirmation_is_required(monkeypatch, capsys, answer, expected):
    from oracle.oci_iot_mcp_server import ords_setup, auth, domain_context
    monkeypatch.setenv("OCI_CONFIG_PROFILE", "before")
    host = 'idcs-example.identity.oraclecloud.com'
    monkeypatch.setattr(domain_context, 'resolve_domain_context_for_tool', lambda **kw: {
        'db_allowed_identity_domain_host': host, 'iot_domain_id': 'iot-1',
        'iot_domain_display_name': 'Phoenix Factory'})
    monkeypatch.setattr(auth, 'build_auth_context', lambda **kw: S(config={'tenancy': 'tenancy'}, signer=None))
    monkeypatch.setattr(ords_setup, 'find_identity_domain', lambda *a, **kw: S(id='iam-1', display_name='Factory IAM'))
    import oci
    monkeypatch.setattr(oci.identity, 'IdentityClient', Mock())
    monkeypatch.setattr('builtins.input', lambda prompt: answer)
    assert ords_setup.main(['--profile', 'SYNTHETIC', '--iot-domain-name', 'Phoenix Factory', '--compartment-id', 'scope']) == expected
    output = capsys.readouterr().out
    assert ('OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS=' in output) == (expected == 0)

@pytest.mark.asyncio
async def test_guided_setup_and_registered_access_recheck_trust(monkeypatch, capsys):
    import oci
    from fastmcp import Client
    from oracle.oci_iot_mcp_server import auth, data_plane, domain_context, ords_setup, resolvers, server

    host = "factory.identity.us-phoenix-1.oci.oraclecloud.com"
    domain = {"id": "factory-1", "name": "Phoenix Factory", "iot_domain_group_id": "group",
              "device_host": "factory.device.iot.us-phoenix-1.oci.oraclecloud.com",
              "db_allowed_identity_domain_host": host}
    group = {"id": "group", "data_host": "group.data.iot.us-phoenix-1.oci.oraclecloud.com"}
    monkeypatch.setattr(resolvers, "_iter_iot_domains_for_selector", lambda **kw: iter([domain]))
    monkeypatch.setattr(domain_context, "get_iot_domain_record", lambda id: domain)
    monkeypatch.setattr(domain_context, "get_iot_domain_group_record", lambda id: group)
    monkeypatch.setattr(auth, "build_auth_context", lambda **kw: S(config={"tenancy": "root"}, signer=None))
    iam = Mock()
    iam.list_domains.return_value = S(data=[S(id="iam")], headers={})
    iam.get_domain.return_value = S(data=S(
        display_name="Factory IAM", id="iam", home_region_url=f"https://{host}", lifecycle_state="ACTIVE"))
    monkeypatch.setattr(oci.identity, "IdentityClient", lambda *a, **kw: iam)
    monkeypatch.setenv("OCI_CONFIG_PROFILE", "before")
    monkeypatch.setattr("builtins.input", lambda prompt: host)
    response = Mock()
    response.json.return_value = {"access_token": "synthetic-bearer", "token_type": "Bearer", "expires_in": 3600}
    post = Mock(return_value=response)
    monkeypatch.setattr(data_plane.httpx, "post", post)
    monkeypatch.setattr(data_plane, "_DATA_API_TOKEN_CACHE", {})
    selectors = {"iot_domain_display_name": "Phoenix Factory", "compartment_id": "scope"}
    setting = "OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS"
    monkeypatch.delenv(setting, raising=False)
    async with Client(server.mcp) as client:
        async def read(name):
            return (await client.call_tool(name, selectors)).structured_content

        assert (await read("derive_domain_context"))["data"]["ords_readiness"]["state"] == "missing_operator_trust"
        assert (await read("get_data_api_token"))["error"]["code"] == "ords_operator_trust_required"
        iam.list_domains.assert_not_called()
        assert ords_setup.main(["--profile", "SYNTHETIC", "--iot-domain-name", "Phoenix Factory",
                                "--compartment-id", "scope"]) == 0
        output = capsys.readouterr().out
        assert f"{setting}={host}" in output and "Factory IAM" in output
        post.assert_not_called()
        monkeypatch.setenv(setting, host)
        assert (await read("derive_domain_context"))["data"]["ords_readiness"]["state"] == "missing_token_credentials"
        for name in ("CLIENT_ID", "CLIENT_SECRET", "USERNAME", "PASSWORD"):
            monkeypatch.setenv("OCI_IOT_ORDS_" + name, "private-marker")
        assert (await read("get_data_api_token"))["data"]["access_token"] == "synthetic-bearer"
        assert (await read("get_data_api_token"))["data"]["access_token"] == "synthetic-bearer"
        post.assert_called_once()
        group["id"] = "different-group"
        domain["iot_domain_group_id"] = "different-group"
        await read("get_data_api_token")
        assert post.call_count == 2
        domain["db_allowed_identity_domain_host"] = "other.identity.oraclecloud.com"
        assert (await read("derive_domain_context"))["data"]["ords_readiness"]["state"] == "issuer_mismatch"
        denied = await read("get_data_api_token")
        assert denied["error"]["code"] == "ords_operator_trust_required"
        assert post.call_count == 2 and "synthetic-bearer" not in str(denied)
        assert "private-marker" not in output + str(denied)


@pytest.mark.parametrize("case,guidance", [
    ("ambiguous", "ambiguous"), ("denied", "policies"), ("unconfigured", "Configure ORDS"),
    ("invalid", "correct"), ("no_match", "absent"), ("unresolved", "exact name"),
])
def test_setup_stops_before_confirmation_on_unverified_destination(monkeypatch, capsys, case, guidance):
    import oci
    from oracle.oci_iot_mcp_server import auth, domain_context, ords_setup

    host = "factory.identity.oraclecloud.com"
    context = {"iot_domain_id": "test", "db_allowed_identity_domain_host": host}
    iam = Mock()
    iam.list_domains.return_value = S(data=[S(id="one"), S(id="two")], headers={})
    if case == "unconfigured":
        context.pop("db_allowed_identity_domain_host")
    elif case == "invalid":
        context["db_allowed_identity_domain_host"] = "invalid.example"
    elif case == "unresolved":
        context["ok"] = False
    elif case == "denied":
        iam.list_domains.side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "private-marker")
    elif case == "no_match":
        host = "other.identity.oraclecloud.com"
    iam.get_domain.side_effect = lambda id: S(data=S(id=id, lifecycle_state="ACTIVE", url=f"https://{host}"))
    monkeypatch.setattr(domain_context, "resolve_domain_context_for_tool", lambda **kw: context)
    monkeypatch.setattr(auth, "build_auth_context", lambda **kw: S(config={"tenancy": "scope"}, signer=None))
    monkeypatch.setattr(oci.identity, "IdentityClient", lambda *a, **kw: iam)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("unexpected approval prompt"))
    assert ords_setup.main(["--profile", "SYNTHETIC", "--iot-domain-id", "test"]) == 1
    output = capsys.readouterr().out
    assert guidance in output and "private-marker" not in output and "OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS=" not in output


def test_direct_iam_lookup_requires_active_exact_host():
    host = "factory.identity.oraclecloud.com"
    iam = Mock()
    detail = S(id="iam", url=f"https://{host}", lifecycle_state="ACTIVE")
    iam.get_domain.return_value = S(data=detail)
    kwargs = dict(host=host, compartment_id="scope", identity_domain_id="iam")
    assert find_identity_domain(iam, **kwargs) is detail
    detail.lifecycle_state = "INACTIVE"
    with pytest.raises(ValueError, match="active"):
        find_identity_domain(iam, **kwargs)
    iam.list_domains.assert_not_called()
