"""
Copyright (c) 2025, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

import json
import logging
import os
import time
import sys
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Optional
from urllib.parse import urlencode

import httpx
import oci
from fastmcp import FastMCP
from mcp_types import ToolAnnotations
from oci.exceptions import ConfigFileNotFound, InvalidConfig
from pydantic import Field, TypeAdapter

from . import __project__, __version__
from .agent_workflows import (
    get_latest_twin_state_impl,
    get_twin_platform_context_impl,
    validate_twin_readiness_impl,
)
from .auth import (
    auth_cache_selectors,
    build_auth_context,
    get_default_region,
    has_inline_auth_secret,
    resolved_auth_type,
    resolved_profile_name,
)
from .client import get_iot_client, get_shared_clients
from .control_plane import (
    build_invoke_raw_command_details as _build_direct_invoke_raw_command_details,
    get_digital_twin_adapter_record,
    get_digital_twin_instance_content_record,
    get_digital_twin_instance_record,
    get_digital_twin_model_record,
    get_digital_twin_model_spec_record,
    get_digital_twin_relationship_record,
    get_iot_domain_group_record,
    get_iot_domain_record,
    get_iot_flow_runtime_flows_record,
    get_iot_flow_runtime_record,
    get_work_request_record,
    list_all_digital_twin_relationships_records,
    list_digital_twin_adapters_page_record,
    list_digital_twin_adapters_records,
    list_digital_twin_instances_page_record,
    list_digital_twin_instances_records,
    list_digital_twin_models_page_record,
    list_digital_twin_models_records,
    list_digital_twin_relationships_page_record,
    list_digital_twin_relationships_records,
    list_iot_domain_groups_page_record,
    list_iot_domain_groups_records,
    list_iot_domains_page_record,
    list_iot_domains_records,
    list_iot_flow_runtimes_page_record,
    list_work_request_errors_page_record,
    list_work_request_errors_records,
    list_work_request_logs_page_record,
    list_work_request_logs_records,
    list_work_requests_page_record,
    list_work_requests_records,
    submit_raw_command,
)
from .data_plane import (
    ORDS_API_DATE,
    DataApiTokenError,
    require_operator_trust,
    build_ords_base_url,
    get_cached_data_api_token,
    get_raw_command_record,
    list_raw_command_records,
    list_rejected_data_records,
    list_snapshot_records,
    require_token_credentials,
)
from .domain_context import resolve_domain_context_for_tool
from .endpoint_validation import build_identity_token_url, validate_data_api_url, validate_region, validate_short_id
from .errors import error_result, invalid_input_error, not_found_error
from .polling import command_outcome, observation_time_key, wait_for_snapshot_update
from .resolvers import resolve_twin_for_tool
from .tool_models import success_result

# Configure logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Create FastMCP instance
mcp = FastMCP(name=__project__)
JSON_ADAPTER = TypeAdapter(Any)
IOT_DATA_API_TIMEOUT_SECONDS = 30.0


def tool(*, description: str):
    def decorator(func):
        name = func.__name__
        read_only = name.startswith(("list_", "get_", "derive_", "validate_", "wait_", "health_"))
        # Issuing a reusable bearer is a separate effect from inspecting a resource.
        if name == "get_data_api_token":
            read_only = False
        hints = ToolAnnotations(
            read_only_hint=read_only,
            destructive_hint=not read_only and not name.startswith(("create_", "get_")),
            idempotent_hint=read_only,
            open_world_hint=name != "health_check",
        )
        mcp.tool(description=description, annotations=hints)(func)
        return func

    return decorator


def _normalize_items(data):
    if hasattr(data, "items"):
        return list(data.items)
    if isinstance(data, (list, tuple)):
        return list(data)
    if data is None:
        return []
    return [data]


def _parse_json_input(value, field_name: str):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            logger.error(f"Invalid JSON for {field_name}: {exc}")
            raise ValueError(f"Invalid JSON for {field_name}: {exc}") from exc
    return value


def _parse_string_list_input(value, field_name: str):
    if value is None:
        return None
    parsed = _parse_json_input(value, field_name)
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) or not item.strip() for item in parsed
    ):
        raise ValueError(
            f"{field_name} must be an array of non-empty strings or a JSON array string"
        )
    return parsed


def _response_to_dict(response):
    headers = dict(getattr(response, "headers", {}) or {})
    normalized = {k.lower(): v for k, v in headers.items()}
    status = getattr(response, "status", None)
    result = {
        "status": status,
        "request_id": getattr(response, "request_id", None) or normalized.get("opc-request-id"),
        "headers": headers,
        "data": getattr(response, "data", None),
    }
    if work_request_id := normalized.get("opc-work-request-id"):
        result["work_request_id"] = work_request_id
    if status == 202 or "work_request_id" in result:
        result["accepted"] = isinstance(status, int) and 200 <= status < 300
    return result


def _provisioning_result(response, model):
    metadata = _response_to_dict(response)
    result = model.from_oci_model(response.data).model_dump() if response.data is not None else {}
    for key in ("status", "request_id", "work_request_id"):
        if metadata.get(key) is not None:
            result[key] = metadata[key]
    if isinstance(metadata["status"], int):
        result["accepted"] = 200 <= metadata["status"] < 300
    return result


def _result_payload(value):
    return {"result": value}


@lru_cache(maxsize=None)
def _get_identity_client_for_profile(
    profile_name: str,
    auth_type: str | None = None,
    _selectors: tuple[object, ...] | None = None,
):
    result = _create_identity_client_for_profile(profile_name, auth_type)
    if _selectors is not None and auth_cache_selectors(profile_name, auth_type) != _selectors:
        raise RuntimeError("OCI profile changed while creating the Identity client.")
    return result


def _create_identity_client_for_profile(profile_name: str, auth_type: str | None = None):
    logger.info(f"Creating Identity client for profile: {profile_name}")
    auth_context = build_auth_context(profile_name=profile_name, auth_type=auth_type)
    identity_client = oci.identity.IdentityClient(auth_context.config, signer=auth_context.signer)
    if not auth_context.tenancy_id:
        raise ValueError(f"Authentication mode '{auth_context.auth_type}' did not provide a tenancy OCID")
    return identity_client, auth_context.tenancy_id


def get_identity_client(
    profile_name: Annotated[Optional[str], "Stored/Authenticated OCI Profile"] = None,
    auth_type: Annotated[Optional[str], "OCI authentication type override"] = None,
):
    shared = get_shared_clients(profile_name, auth_type)
    if shared is not None:
        return shared.identity_client, shared.identity["tenancy"]
    resolved_profile = resolved_profile_name(profile_name)
    resolved_type = resolved_auth_type(auth_type)
    try:
        selectors = auth_cache_selectors(resolved_profile, resolved_type)
        if has_inline_auth_secret():
            return _create_identity_client_for_profile(resolved_profile, resolved_type)
        return _get_identity_client_for_profile(resolved_profile, resolved_type, selectors)
    except ConfigFileNotFound:
        logger.error("OCI config file not found")
        raise
    except InvalidConfig:
        logger.error("Invalid OCI configuration")
        raise
    except Exception:
        logger.error("Error creating Identity client")
        raise


def _get_iot_data_api_access_token(access_token: Optional[str] = None):
    token = access_token or os.getenv("OCI_IOT_DATA_API_ACCESS_TOKEN")
    if not token:
        raise ValueError(
            "IoT Data API access token is required. Pass access_token or set OCI_IOT_DATA_API_ACCESS_TOKEN."
        )
    return token


def _normalize_query_params(query_params: Optional[dict[str, Any] | str]):
    params = _parse_json_input(query_params, "query_params")
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("query_params must be a dictionary or JSON object string")

    normalized = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            normalized[key] = str(value).lower()
        elif isinstance(value, (dict, list)):
            normalized[key] = json.dumps(value)
        else:
            normalized[key] = value
    return normalized


def _build_iot_data_api_url(
    iot_domain_group_short_id: str,
    iot_domain_short_id: str,
    resource_path: str,
    region: Optional[str] = None,
):
    validate_short_id(iot_domain_group_short_id, "iot_domain_group_short_id")
    validate_short_id(iot_domain_short_id, "iot_domain_short_id")
    if region is None:
        region = get_default_region()

    validate_region(region)
    base_url = (
        f"https://{iot_domain_group_short_id}.data.iot.{region}.oci.oraclecloud.com"
        f"/ords/{iot_domain_short_id}/{ORDS_API_DATE}"
    )
    return f"{base_url}{resource_path}"


def _call_iot_data_api(
    *,
    resource_path: str,
    iot_domain_group_short_id: str,
    iot_domain_short_id: str,
    query_params: Optional[dict[str, Any] | str] = None,
    region: Optional[str] = None,
    access_token: Optional[str] = None,
    opc_request_id: Optional[str] = None,
):
    try:
        token = _get_iot_data_api_access_token(access_token)
    except ValueError:
        return error_result(
            code="missing_access_token",
            message="IoT Data API access token is required.",
            retry_hint="Pass access_token or set OCI_IOT_DATA_API_ACCESS_TOKEN, then retry.",
        )
    try:
        url = _build_iot_data_api_url(
            iot_domain_group_short_id=iot_domain_group_short_id,
            iot_domain_short_id=iot_domain_short_id,
            resource_path=resource_path,
            region=region,
        )
        validate_data_api_url(url)
    except ValueError:
        return error_result(
            code="invalid_input",
            message="Invalid IoT Data API endpoint. Supply valid short IDs and an OCI region identifier.",
        )

    normalized_query_params = _normalize_query_params(query_params)
    if normalized_query_params:
        url = f"{url}?{urlencode(normalized_query_params, doseq=True)}"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if opc_request_id is not None:
        headers["opc-request-id"] = opc_request_id

    try:
        response = httpx.get(
            url,
            headers=headers,
            timeout=IOT_DATA_API_TIMEOUT_SECONDS,
            follow_redirects=False,
        )
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        if "application/json" in content_type:
            return response.json()
        return response.text
    except httpx.TimeoutException:
        return error_result(code="data_plane_timeout", message="IoT Data API request timed out.")
    except httpx.HTTPStatusError as exc:
        response = exc.response
        return error_result(
            code="data_plane_http_error",
            message=f"IoT Data API request failed with status {response.status_code}.",
            retry_hint="Verify the token, domain short IDs, and request parameters, then retry.",
            details={"status_code": response.status_code, "request_id": response.headers.get("opc-request-id")},
        )
    except httpx.RequestError:
        return error_result(
            code="data_plane_request_error",
            message="IoT Data API request failed before receiving a response.",
            retry_hint="Verify Data API connectivity, DNS, and TLS settings, then retry.",
        )
    except ValueError:
        return error_result(code="data_plane_error", message="Invalid IoT Data API response.")


def _delegate(message: str, func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception:
        logger.error(message)
        raise


def _is_error(payload) -> bool:
    return isinstance(payload, dict) and payload.get("ok") is False


def _as_tool_result(payload):
    if isinstance(payload, dict) and payload.get("ok") is False:
        return payload
    if isinstance(payload, dict) and payload.get("ok") is True and "data" in payload:
        return JSON_ADAPTER.dump_python(payload, mode="json", fallback=oci.util.to_dict)
    return success_result(JSON_ADAPTER.dump_python(payload, mode="json", fallback=oci.util.to_dict))


def _limit_error(*, field_name: str, value: int):
    if 1 <= value <= 100:
        return None
    return error_result(
        code="invalid_input",
        message=f"{field_name} must be between 1 and 100.",
        retry_hint=f"Retry with {field_name} set between 1 and 100.",
        details={field_name: value},
    )


def _time_window(since, until):
    lower, upper = observation_time_key(since), observation_time_key(until)
    if ((since is not None and lower is None) or (until is not None and upper is None)
            or (lower and upper and lower > upper)):
        return error_result(code="invalid_input", message="Supply ordered RFC 3339 bounds for since and until.")
    return lower, upper


def _in_time_window(observed, lower, upper):
    if observed is None:
        return lower is None and upper is None
    return (lower is None or observed >= lower) and (upper is None or observed <= upper)


def _sort_desc(rows: list[dict], field_name: str) -> list[dict]:
    return sorted(rows, key=lambda row: observation_time_key(row.get(field_name)) or (), reverse=True)


def _resolve_data_plane_access(**selectors):
    domain_context = resolve_domain_context_for_tool(**selectors)
    if _is_error(domain_context):
        return domain_context

    trust = require_operator_trust(domain_context=domain_context, env=os.environ)
    if _is_error(trust):
        return trust
    credentials = require_token_credentials(os.environ)
    if _is_error(credentials):
        return credentials

    try:
        token = get_cached_data_api_token(
            domain_context=domain_context,
            env=os.environ,
            now=lambda: datetime.now(UTC),
        )
    except DataApiTokenError as exc:
        return error_result(
            code=exc.code,
            message=str(exc),
            retry_hint=exc.retry_hint,
            details=exc.details,
        )
    except Exception:
        return error_result(
            code="data_plane_error",
            message="Failed to mint an IoT Data API bearer token.",
            retry_hint="Verify the ORDS credentials and domain access, then retry.",
        )

    return domain_context, token


def _resolve_twin_with_data_plane_access(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
    for_write: bool = False,
):
    twin = resolve_twin_for_tool(
        for_write=for_write,
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(twin):
        return twin

    access = _resolve_data_plane_access(iot_domain_id=twin["iot_domain_id"])
    if _is_error(access):
        return access

    domain_context, token = access
    return twin, domain_context, token


def get_data_api_token_impl(
    *,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
    access = _resolve_data_plane_access(
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(access):
        return access

    domain_context, token = access
    return {**domain_context, **token.model_dump()}


def get_raw_command_by_request_id_impl(
    *,
    request_id: str,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    since: str | None = None,
    until: str | None = None,
):
    window = _time_window(since, until)
    if _is_error(window):
        return window
    access = _resolve_data_plane_access(
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
    )
    if _is_error(access):
        return access

    domain_context, token = access
    try:
        record = get_raw_command_record(
            base_url=build_ords_base_url(domain_context),
            token=token.access_token,
            request_id=request_id,
        )
    except Exception:
        return error_result(
            code="data_plane_error",
            message="Failed to fetch the raw command detail record.",
            retry_hint="Verify the request_id and domain selector, then retry.",
            details={"request_id": request_id},
        )

    if digital_twin_instance_id or digital_twin_instance_name:
        twin = resolve_twin_for_tool(
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
        )
        if _is_error(twin):
            return twin
        if record.get("digital_twin_instance_id") != twin["id"]:
            return not_found_error(
                resource_type="raw_command",
                message="The raw command record did not match the provided twin selector.",
                input_payload={
                    "request_id": request_id,
                    "digital_twin_instance_id": digital_twin_instance_id,
                    "digital_twin_instance_name": digital_twin_instance_name,
                },
            )

    observed = observation_time_key(record.get("time_created"))
    if observed is None and (since or until):
        return error_result(code="data_plane_error", message="The record lacks a usable creation timestamp.")
    if not _in_time_window(observed, *window):
        return not_found_error(
            resource_type="raw_command",
            message="The raw command record did not match the provided time window.",
            input_payload={"request_id": request_id, "since": since, "until": until},
        )

    if "delivery_status" in record:
        return {**record, "delivery": command_outcome(record["delivery_status"])}
    return record


def _recent_records(fetch, time_field, *, limit=20, since=None, until=None, **selectors):
    window = _time_window(since, until)
    if _is_error(window):
        return window
    resolved = _resolve_twin_with_data_plane_access(**selectors)
    if _is_error(resolved):
        return resolved

    twin, domain_context, token = resolved
    try:
        rows = fetch(
            base_url=build_ords_base_url(domain_context),
            token=token.access_token,
            digital_twin_instance_id=twin["id"],
            target_count=500 if since or until else max(limit, 20),
        )
    except Exception:
        return error_result(
            code="data_plane_error", message="Failed to list recent IoT Data API records.",
            retry_hint="Verify the twin selector and domain access, then retry.",
        )
    matches = []
    undated = 0
    for row in rows:
        if row.get("digital_twin_instance_id") != twin["id"]:
            continue
        observed = observation_time_key(row.get(time_field))
        if observed is None:
            undated += 1
        if _in_time_window(observed, *window):
            matches.append(row)
    return {
        **_as_tool_result(_sort_desc(matches, time_field)[:limit]),
        "sampled_count": len(rows),
        "unusable_time_count": undated,
        "incomplete": bool(getattr(rows, "incomplete", False) or undated or len(matches) > limit),
    }


def list_recent_raw_commands_for_twin_impl(**kwargs):
    return _recent_records(list_raw_command_records, "time_created", **kwargs)


def _candidate_matches_invoke(
    *,
    row: dict,
    twin_id: str,
    request_endpoint: str,
    request_data_format: str,
    response_endpoint: str | None,
    request_duration: str | None,
    response_duration: str | None,
    invoke_started_at: datetime,
) -> bool:
    if row.get("digital_twin_instance_id") != twin_id:
        return False
    if row.get("request_endpoint") != request_endpoint:
        return False
    if (row.get("request_data_format") or "").upper() != request_data_format.upper():
        return False
    if response_endpoint is not None and row.get("response_endpoint") != response_endpoint:
        return False
    if request_duration is not None and row.get("request_duration") != request_duration:
        return False
    if response_duration is not None and row.get("response_duration") != response_duration:
        return False
    created = observation_time_key(row.get("time_created"))
    return created is not None and created >= observation_time_key(invoke_started_at.isoformat())


_COMMAND_FOLLOW_UP = (
    "Inspect list_recent_raw_commands_for_twin and use get_raw_command_by_request_id "
    "with an ORDS record ID. Do not resend automatically."
)


def invoke_raw_command_and_wait_impl(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
    request_endpoint: str,
    request_data_format: str,
    request_data: object,
    response_endpoint: str | None = None,
    request_duration: str | None = None,
    response_duration: str | None = None,
    timeout: int = 30,
    opc_retry_token: str | None = None,
    request_data_content_type: str | None = None,
):
    if timeout <= 0 or not request_endpoint.strip():
        return invalid_input_error(
            resource_type="raw_command", message="Supply a nonempty request_endpoint and a positive timeout.",
            input_payload={},
        )
    resolved = _resolve_twin_with_data_plane_access(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
        for_write=True,
    )
    if _is_error(resolved):
        return resolved

    twin, domain_context, token = resolved
    base_url = build_ords_base_url(domain_context)
    started = datetime.now(UTC)
    response = invoke_raw_command(
        digital_twin_instance_id=twin["id"],
        request_endpoint=request_endpoint,
        request_data_format=request_data_format,
        request_data=request_data,
        response_endpoint=response_endpoint,
        request_duration=request_duration,
        response_duration=response_duration,
        request_data_content_type=request_data_content_type,
        opc_retry_token=opc_retry_token,
    )
    if _is_error(response):
        return response

    deadline = time.monotonic() + timeout
    status = response["status"]
    accepted = isinstance(status, int) and 200 <= status < 300
    evidence = {
        "digital_twin_instance_id": twin["id"],
        "submission": "accepted" if accepted else "unknown",
        "status": status,
        "opc_request_id": response["request_id"],
        "delivery": "unconfirmed",
    }
    if not accepted:
        return error_result(code="control_plane_error", message="Command acceptance could not be verified.",
                            retry_hint=_COMMAND_FOLLOW_UP, details=evidence)

    # The SDK returns no record ID. One bounded sample is useful for inspection,
    # but matching fields cannot establish which request produced a record.
    try:
        rows = list_raw_command_records(
            base_url=base_url, token=token.access_token, digital_twin_instance_id=twin["id"],
            target_count=100, deadline=deadline,
        )
        if time.monotonic() >= deadline:
            raise TimeoutError
        candidates = [
            {"id": row["id"], "time_created": row["time_created"]}
            for row in rows
            if row.get("id") and _candidate_matches_invoke(
                row=row, twin_id=twin["id"], request_endpoint=request_endpoint,
                request_data_format=request_data_format, response_endpoint=response_endpoint,
                request_duration=request_duration, response_duration=response_duration,
                invoke_started_at=started,
            )
        ]
    except (TimeoutError, httpx.TimeoutException):
        return error_result(code="timeout", message="Command accepted. The search timed out.",
                            retry_hint=_COMMAND_FOLLOW_UP, details={**evidence, "timed_out": True})
    except Exception:
        return error_result(code="data_plane_error", message="Command accepted. The ORDS search failed.",
                            retry_hint=_COMMAND_FOLLOW_UP, details=evidence)

    record_id = candidates[0]["id"] if len(candidates) == 1 else None
    return {
        **evidence,
        "request_id": record_id,  # Legacy alias for the candidate ORDS ID only.
        "ords_record_id": record_id,
        "candidates": candidates,
        "sampled_count": len(rows),
        "incomplete": getattr(rows, "incomplete", False),
        "timed_out": False,
        "follow_up": _COMMAND_FOLLOW_UP,
    }


def wait_for_twin_update_impl(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
    content_path: str | None = None,
    since: str,
    timeout: int = 30,
):
    if timeout <= 0 or observation_time_key(since) is None:
        return invalid_input_error(
            resource_type="snapshot_data",
            message="Supply an RFC 3339 timestamp for since and a positive timeout.",
            input_payload={},
        )
    resolved = _resolve_twin_with_data_plane_access(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(resolved):
        return resolved

    twin, domain_context, token = resolved
    base_url = build_ords_base_url(domain_context)

    sample = {"sampled_count": 0, "incomplete": False}

    def fetch_rows(deadline):
        rows = list_snapshot_records(
            deadline=deadline,
            base_url=base_url,
            token=token.access_token,
            digital_twin_instance_id=twin["id"],
            target_count=500,
        )
        sample["sampled_count"] = len(rows)
        sample["incomplete"] |= getattr(rows, "incomplete", False)
        if content_path:
            return [row for row in rows if row.get("content_path") == content_path]
        return rows

    try:
        result = wait_for_snapshot_update(
            fetch_rows=fetch_rows,
            since=since,
            timeout_seconds=timeout,
            sleep=time.sleep,
            monotonic=time.monotonic,
        )
    except (TimeoutError, httpx.TimeoutException):
        return {"timed_out": True, **sample, "incomplete": True}
    except Exception:
        return error_result(
            code="data_plane_error",
            message="Failed while waiting for a twin snapshot update.",
            retry_hint="Verify the twin selector and data-plane access, then retry.",
        )
    return {**result, **sample} if result.get("timed_out") else result


def list_recent_rejected_data_for_twin_impl(**kwargs):
    return _recent_records(list_rejected_data_records, "time_received", **kwargs)


@tool(
    description="Retrieves a specific digital twin adapter by its identifier."
)
def get_digital_twin_adapter(
    digital_twin_adapter_id: Annotated[str, "The digital twin adapter identifier"]
):
    return _delegate(
        f"Error getting digital twin adapter {digital_twin_adapter_id}",
        get_digital_twin_adapter_record,
        digital_twin_adapter_id,
    )

@tool(
    description="Retrieves a specific digital twin instance by its identifier."
)
def get_digital_twin_instance(
    digital_twin_instance_id: Annotated[str, "The digital twin instance identifier"]
):
    return _delegate(
        f"Error getting digital twin instance {digital_twin_instance_id}",
        get_digital_twin_instance_record,
        digital_twin_instance_id,
    )

@tool(
    description=(
        "Retrieves the content of a specific digital twin instance by its identifier. "
        "For latest or current telemetry readings, set should_include_metadata=true. "
        "Report each measured value with its own observation time, such as a modeled sample's observedAt "
        "or the property's _metadata.<property>.timeObserved. "
        "Report missing readings or observation times as unavailable. Keep timeLastHeard separate."
    )
)
def get_digital_twin_instance_content(
    digital_twin_instance_id: Annotated[str, "The digital twin instance identifier"],
    should_include_metadata: Annotated[
        bool,
        "If true, includes digital twin instance metadata in the response payload",
    ] = False,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the request",
    ] = None,
):
    if not should_include_metadata and opc_request_id is None:
        return _delegate(
            f"Error getting digital twin instance content {digital_twin_instance_id}",
            get_digital_twin_instance_content_record,
            digital_twin_instance_id,
        )

    try:
        kwargs = {
            "digital_twin_instance_id": digital_twin_instance_id,
            "should_include_metadata": should_include_metadata,
        }
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        return get_iot_client().get_digital_twin_instance_content(**kwargs).data
    except Exception:
        logger.error(f"Error getting digital twin instance content {digital_twin_instance_id}")
        raise

@tool(
    description="Retrieves a specific digital twin model by its identifier."
)
def get_digital_twin_model(
    digital_twin_model_id: Annotated[str, "The digital twin model identifier"]
):
    return _delegate(
        f"Error getting digital twin model {digital_twin_model_id}",
        get_digital_twin_model_record,
        digital_twin_model_id,
    )

@tool(
    description="Retrieves the specification of a specific digital twin model by its identifier."
)
def get_digital_twin_model_spec(
    digital_twin_model_id: Annotated[str, "The digital twin model identifier"]
):
    return _delegate(
        f"Error getting digital twin model spec {digital_twin_model_id}",
        get_digital_twin_model_spec_record,
        digital_twin_model_id,
    )

@tool(
    description="Retrieves a specific digital twin relationship by its identifier."
)
def get_digital_twin_relationship(
    digital_twin_relationship_id: Annotated[str, "The digital twin relationship identifier"]
):
    return _delegate(
        f"Error getting digital twin relationship {digital_twin_relationship_id}",
        get_digital_twin_relationship_record,
        digital_twin_relationship_id,
    )

@tool(
    description="Retrieves a specific IoT domain by its identifier."
)
def get_iot_domain(
    iot_domain_id: Annotated[str, "The IoT domain identifier"]
):
    return _delegate(f"Error getting IoT domain {iot_domain_id}", get_iot_domain_record, iot_domain_id)


@tool(
    description=(
        "Lists one OCI SDK page of IoT Flow Runtimes. Use the returned next-page token "
        "to request another page; limit is bounded to 1–100 per call. Runtime metadata "
        "does not establish managed editor palette, module versions, or node help."
    )
)
def list_iot_flow_runtimes_page(
    compartment_id: Annotated[str, "The OCID of the compartment to list Flow Runtimes in"],
    iot_domain_id: Annotated[Optional[str], "Filter by IoT domain OCID"] = None,
    id: Annotated[Optional[str], "Filter by Flow Runtime OCID"] = None,
    display_name: Annotated[Optional[str], "Filter by Flow Runtime display name"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "OCI page token for a single SDK list page"] = None,
    limit: Annotated[int, Field(description="Results per page, from 1 through 100", ge=1, le=100)] = 100,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned request identifier"] = None,
) -> dict[str, Any]:
    return list_iot_flow_runtimes_page_record(
        compartment_id=compartment_id,
        iot_domain_id=iot_domain_id,
        id=id,
        display_name=display_name,
        lifecycle_state=lifecycle_state,
        page=page,
        limit=limit,
        sort_order=sort_order,
        sort_by=sort_by,
        opc_request_id=opc_request_id,
    )


@tool(
    description=(
        "Retrieves one IoT Flow Runtime by OCID. This returns OCI runtime metadata; "
        "it does not establish managed editor palette, module versions, or node help."
    )
)
def get_iot_flow_runtime(
    iot_flow_runtime_id: Annotated[str, "The IoT Flow Runtime OCID"],
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned request identifier"] = None,
) -> dict[str, Any]:
    return get_iot_flow_runtime_record(
        iot_flow_runtime_id=iot_flow_runtime_id,
        opc_request_id=opc_request_id,
    )


@tool(
    description=(
        "Retrieves the complete SDK-decoded flow document for an IoT Flow Runtime. "
        "The document may contain sensitive configuration and endpoints; protect the "
        "result. Content is returned intact and is not logged, saved, or redacted. "
        "This does not establish that credential-backed nodes can be restored."
    )
)
def get_iot_flow_runtime_flows(
    iot_flow_runtime_id: Annotated[str, "The IoT Flow Runtime OCID"],
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned request identifier"] = None,
) -> dict[str, Any]:
    return get_iot_flow_runtime_flows_record(
        iot_flow_runtime_id=iot_flow_runtime_id,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Retrieves a specific IoT domain group by its identifier."
)
def get_iot_domain_group(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"]
):
    return _delegate(
        f"Error getting IoT domain group {iot_domain_group_id}",
        get_iot_domain_group_record,
        iot_domain_group_id,
    )

@tool(
    description="Retrieves a specific work request by its identifier."
)
def get_work_request(
    work_request_id: Annotated[str, "The work request identifier"]
):
    return _delegate(
        f"Error getting work request {work_request_id}",
        get_work_request_record,
        work_request_id,
    )

@tool(
    description="Lists digital twin adapters in a specified IoT domain."
)
def list_digital_twin_adapters(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    id: Annotated[Optional[str], "Filter by digital twin adapter identifier"] = None,
    digital_twin_model_spec_uri: Annotated[Optional[str], "Filter by digital twin model specification URI"] = None,
    digital_twin_model_id: Annotated[Optional[str], "Filter by digital twin model OCID"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin adapters for domain {iot_domain_id}",
            list_digital_twin_adapters_records,
            iot_domain_id=iot_domain_id,
            id=id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            digital_twin_model_id=digital_twin_model_id,
            display_name=display_name,
            lifecycle_state=lifecycle_state,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description="Lists one SDK page of digital twin adapters and returns pagination metadata."
)
def list_digital_twin_adapters_page(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    id: Annotated[Optional[str], "Filter by digital twin adapter identifier"] = None,
    digital_twin_model_spec_uri: Annotated[Optional[str], "Filter by digital twin model specification URI"] = None,
    digital_twin_model_id: Annotated[Optional[str], "Filter by digital twin model OCID"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin adapter page for domain {iot_domain_id}",
            list_digital_twin_adapters_page_record,
            iot_domain_id=iot_domain_id,
            id=id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            digital_twin_model_id=digital_twin_model_id,
            display_name=display_name,
            lifecycle_state=lifecycle_state,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description="Lists digital twin models in a specified IoT domain."
)
def list_digital_twin_models(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    id: Annotated[Optional[str], "Filter by digital twin model identifier"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    spec_uri_starts_with: Annotated[Optional[str], "Filter by model spec URI prefix"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin models for domain {iot_domain_id}",
            list_digital_twin_models_records,
            iot_domain_id=iot_domain_id,
            id=id,
            display_name=display_name,
            spec_uri_starts_with=spec_uri_starts_with,
            lifecycle_state=lifecycle_state,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description="Lists one SDK page of digital twin models and returns pagination metadata."
)
def list_digital_twin_models_page(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    id: Annotated[Optional[str], "Filter by digital twin model identifier"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    spec_uri_starts_with: Annotated[Optional[str], "Filter by model spec URI prefix"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin model page for domain {iot_domain_id}",
            list_digital_twin_models_page_record,
            iot_domain_id=iot_domain_id,
            id=id,
            display_name=display_name,
            spec_uri_starts_with=spec_uri_starts_with,
            lifecycle_state=lifecycle_state,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description=(
        "Returns one page of twin rows without a continuation token. For a complete list in a domain, "
        "including all twins associated with a model OCID, use list_digital_twin_instances_page."
    )
)
def list_digital_twin_instances(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    digital_twin_model_id: Annotated[Optional[str], "Filter by digital twin model OCID"] = None,
    digital_twin_model_spec_uri: Annotated[Optional[str], "Filter by digital twin model specification URI"] = None,
    connectivity_type: Annotated[Optional[str], "Filter by connectivity type: DIRECT, INDIRECT, GATEWAY, or NONE"] = None,
    id: Annotated[Optional[str], "Filter by digital twin instance identifier"] = None,
    limit: Annotated[int, "The limit of results"] = 1000,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin instances for domain {iot_domain_id}",
            list_digital_twin_instances_records,
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            page=page,
            lifecycle_state=lifecycle_state,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
            digital_twin_model_id=digital_twin_model_id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            connectivity_type=connectivity_type,
            id=id,
            limit=limit,
        )
    )

@tool(
    description=(
        "Lists one page of twins in an IoT domain with continuation metadata. To find every twin "
        "associated with a model OCID, pass iot_domain_id and digital_twin_model_id. Keep the filters "
        "and pass result.opc_next_page as page until a successful response has no next token. "
        "If the scan stops early, report it as incomplete."
    )
)
def list_digital_twin_instances_page(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    page: Annotated[Optional[str], "Continuation token returned by the previous page"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    digital_twin_model_id: Annotated[Optional[str], "Filter by digital twin model OCID"] = None,
    digital_twin_model_spec_uri: Annotated[Optional[str], "Filter by digital twin model specification URI"] = None,
    connectivity_type: Annotated[Optional[str], "Filter by connectivity type: DIRECT, INDIRECT, GATEWAY, or NONE"] = None,
    id: Annotated[Optional[str], "Filter by digital twin instance identifier"] = None,
    limit: Annotated[int, "The limit of results"] = 1000,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin instance page for domain {iot_domain_id}",
            list_digital_twin_instances_page_record,
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            page=page,
            lifecycle_state=lifecycle_state,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
            digital_twin_model_id=digital_twin_model_id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            connectivity_type=connectivity_type,
            id=id,
            limit=limit,
        )
    )

@tool(
    description="Lists digital twin relationships in a specified IoT domain."
)
def list_digital_twin_relationships(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    content_path: Annotated[Optional[str], "Filter by relationship content path"] = None,
    source_digital_twin_instance_id: Annotated[Optional[str], "Filter by source digital twin instance OCID"] = None,
    target_digital_twin_instance_id: Annotated[Optional[str], "Filter by target digital twin instance OCID"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    id: Annotated[Optional[str], "Filter by digital twin relationship identifier"] = None,
    limit: Annotated[int, "The limit of results"] = 1000,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin relationships for domain {iot_domain_id}",
            list_digital_twin_relationships_records,
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            content_path=content_path,
            source_digital_twin_instance_id=source_digital_twin_instance_id,
            target_digital_twin_instance_id=target_digital_twin_instance_id,
            lifecycle_state=lifecycle_state,
            page=page,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
            id=id,
            limit=limit,
        )
    )


@tool(
    description="Lists one SDK page of digital twin relationships and returns pagination metadata."
)
def list_digital_twin_relationships_page(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    content_path: Annotated[Optional[str], "Filter by relationship content path"] = None,
    source_digital_twin_instance_id: Annotated[Optional[str], "Filter by source digital twin instance OCID"] = None,
    target_digital_twin_instance_id: Annotated[Optional[str], "Filter by target digital twin instance OCID"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    id: Annotated[Optional[str], "Filter by digital twin relationship identifier"] = None,
    limit: Annotated[int, "The limit of results"] = 1000,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin relationship page for domain {iot_domain_id}",
            list_digital_twin_relationships_page_record,
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            content_path=content_path,
            source_digital_twin_instance_id=source_digital_twin_instance_id,
            target_digital_twin_instance_id=target_digital_twin_instance_id,
            lifecycle_state=lifecycle_state,
            page=page,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
            id=id,
            limit=limit,
        )
    )


@tool(
    description="Lists digital twin relationships across pages up to a bounded max item count."
)
def list_all_digital_twin_relationships(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    content_path: Annotated[Optional[str], "Filter by relationship content path"] = None,
    source_digital_twin_instance_id: Annotated[Optional[str], "Filter by source digital twin instance OCID"] = None,
    target_digital_twin_instance_id: Annotated[Optional[str], "Filter by target digital twin instance OCID"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    id: Annotated[Optional[str], "Filter by digital twin relationship identifier"] = None,
    max_items: Annotated[
        int,
        Field(
            description="Maximum number of relationships to return across pages",
            ge=1,
            le=1000,
        ),
    ] = 1000,
    page_size: Annotated[
        int,
        Field(
            description="Maximum number of relationships to request per SDK page",
            ge=1,
            le=1000,
        ),
    ] = 100,
):
    return _result_payload(
        _delegate(
            f"Error listing digital twin relationships across pages for domain {iot_domain_id}",
            list_all_digital_twin_relationships_records,
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            content_path=content_path,
            source_digital_twin_instance_id=source_digital_twin_instance_id,
            target_digital_twin_instance_id=target_digital_twin_instance_id,
            lifecycle_state=lifecycle_state,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
            id=id,
            max_items=max_items,
            page_size=page_size,
        )
    )

@tool(
    description="Lists IoT domain groups in a specified compartment."
)
def list_iot_domain_groups(
    compartment_id: Annotated[str, "Compartment containing IoT Domain Groups"],
    id: Annotated[Optional[str], "Filter by IoT domain group identifier"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    type: Annotated[
        Optional[str],
        "Filter by group type: PRODUCTION or DEVELOPMENT. Legacy STANDARD and LIGHTWEIGHT groups remain available until 2027-04-14; this value is passed to OCI unchanged.",
    ] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    include_page_info: Annotated[bool, "Return items and opc_next_page together"] = False,
):
    return _result_payload(
        _delegate(
            f"Error listing IoT domain groups for compartment {compartment_id}",
            list_iot_domain_groups_page_record if include_page_info else list_iot_domain_groups_records,
            compartment_id=compartment_id,
            id=id,
            display_name=display_name,
            lifecycle_state=lifecycle_state,
            type=type,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description="Lists IoT domains in a specified compartment."
)
def list_iot_domains(
    compartment_id: Annotated[str, "Compartment containing IoT Domains"],
    id: Annotated[Optional[str], "Filter by IoT domain identifier"] = None,
    iot_domain_group_id: Annotated[Optional[str], "Filter by containing IoT domain group identifier"] = None,
    display_name: Annotated[Optional[str], "Filter by display name"] = None,
    lifecycle_state: Annotated[Optional[str], "Filter by lifecycle state"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    include_page_info: Annotated[bool, "Return items and opc_next_page together"] = False,
):
    return _result_payload(
        _delegate(
            f"Error listing IoT domains for compartment {compartment_id}",
            list_iot_domains_page_record if include_page_info else list_iot_domains_records,
            compartment_id=compartment_id,
            id=id,
            iot_domain_group_id=iot_domain_group_id,
            display_name=display_name,
            lifecycle_state=lifecycle_state,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )

@tool(
    description="Lists errors for a specific work request."
)
def list_work_request_errors(
    work_request_id: Annotated[str, "The work request identifier"],
    page: Annotated[str | None, "Continuation token from the previous page"] = None,
    limit: Annotated[int | None, "Maximum rows per page"] = None,
    opc_request_id: Annotated[str | None, "OCI request identifier"] = None,
    include_page_info: Annotated[bool, "Return items and opc_next_page together"] = False,
):
    if include_page_info or page is not None or limit is not None or opc_request_id is not None:
        result = list_work_request_errors_page_record(
            work_request_id=work_request_id, page=page, limit=limit, opc_request_id=opc_request_id,
        )
        return _result_payload(result if include_page_info else result["items"])
    return _result_payload(
        _delegate(
            f"Error listing work request errors for {work_request_id}",
            list_work_request_errors_records,
            work_request_id=work_request_id,
        )
    )

@tool(
    description="Lists logs for a specific work request."
)
def list_work_request_logs(
    work_request_id: Annotated[str, "The work request identifier"],
    page: Annotated[str | None, "Continuation token from the previous page"] = None,
    limit: Annotated[int | None, "Maximum rows per page"] = None,
    opc_request_id: Annotated[str | None, "OCI request identifier"] = None,
    include_page_info: Annotated[bool, "Return items and opc_next_page together"] = False,
):
    if include_page_info or page is not None or limit is not None or opc_request_id is not None:
        result = list_work_request_logs_page_record(
            work_request_id=work_request_id, page=page, limit=limit, opc_request_id=opc_request_id,
        )
        return _result_payload(result if include_page_info else result["items"])
    return _result_payload(
        _delegate(
            f"Error listing work request logs for {work_request_id}",
            list_work_request_logs_records,
            work_request_id=work_request_id,
        )
    )

@tool(
    description="Lists work requests in a specified compartment."
)
def list_work_requests(
    compartment_id: Annotated[str, "The compartment ID containing the work requests"],
    id: Annotated[Optional[str], "Filter by work request identifier"] = None,
    status: Annotated[Optional[str], "Filter by work request status"] = None,
    resource_id: Annotated[Optional[str], "Filter by affected resource identifier"] = None,
    page: Annotated[Optional[str], "Page token for a single SDK list page"] = None,
    limit: Annotated[Optional[int], "The limit of results"] = None,
    sort_order: Annotated[Optional[str], "Sort order"] = None,
    sort_by: Annotated[Optional[str], "Sort field"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
    include_page_info: Annotated[bool, "Return items and opc_next_page together"] = False,
):
    return _result_payload(
        _delegate(
            f"Error listing work requests for compartment {compartment_id}",
            list_work_requests_page_record if include_page_info else list_work_requests_records,
            compartment_id=compartment_id,
            id=id,
            status=status,
            resource_id=resource_id,
            page=page,
            limit=limit,
            sort_order=sort_order,
            sort_by=sort_by,
            opc_request_id=opc_request_id,
        )
    )


@tool(
    description=(
        "Creates a digital twin model in an IoT domain. For a compatible additive upgrade, "
        "create the exact next minor version (+.1) in the same model family and major version, "
        "preserving existing model elements. OCI checks compatibility."
    )
)
def create_digital_twin_model(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[str, "A user-friendly display name for the digital twin model"],
    spec: Annotated[
        dict[str, Any] | str,
        "The DTDL v3 specification as a JSON object or string. For a compatible upgrade, use the exact next minor version (+.1) of the same model family and major version and add elements without changing existing ones. OCI checks compatibility; this tool does not validate DTDL compatibility locally.",
    ],
    description: Annotated[Optional[str], "A short description of the digital twin model"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_digital_twin_model_details = oci.iot.models.CreateDigitalTwinModelDetails(
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            description=description,
            spec=_parse_json_input(spec, "spec"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {"create_digital_twin_model_details": create_digital_twin_model_details}
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_model = get_iot_client().create_digital_twin_model(**kwargs)
        from .models import DigitalTwinModelModel

        return DigitalTwinModelModel.from_oci_model(digital_twin_model.data).model_dump()
    except Exception:
        logger.error(f"Error creating digital twin model in domain {iot_domain_id}")
        raise


@tool(
    description=(
        "Creates a digital twin adapter in an IoT domain. For a compatible additive model upgrade, "
        "create an adapter for the new model version, then update the existing twin to this adapter. "
        "OCI checks compatibility; model downgrades are unsupported."
    )
)
def create_digital_twin_adapter(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "A user-friendly display name for the digital twin adapter"] = None,
    description: Annotated[Optional[str], "A short description of the digital twin adapter"] = None,
    digital_twin_model_id: Annotated[
        Optional[str],
        "The digital twin model OCID associated with the adapter",
    ] = None,
    digital_twin_model_spec_uri: Annotated[
        Optional[str],
        "The URI of the digital twin model specification",
    ] = None,
    inbound_envelope: Annotated[
        Optional[dict[str, Any] | str],
        "The adapter inbound envelope as a JSON object or JSON string",
    ] = None,
    inbound_routes: Annotated[
        Optional[list[dict[str, Any]] | str],
        "The adapter inbound routes as a JSON array or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_digital_twin_adapter_details = oci.iot.models.CreateDigitalTwinAdapterDetails(
            iot_domain_id=iot_domain_id,
            display_name=display_name,
            description=description,
            digital_twin_model_id=digital_twin_model_id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            inbound_envelope=_parse_json_input(inbound_envelope, "inbound_envelope"),
            inbound_routes=_parse_json_input(inbound_routes, "inbound_routes"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {"create_digital_twin_adapter_details": create_digital_twin_adapter_details}
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_adapter = get_iot_client().create_digital_twin_adapter(**kwargs)
        from .models import DigitalTwinAdapterModel

        return DigitalTwinAdapterModel.from_oci_model(digital_twin_adapter.data).model_dump()
    except Exception:
        logger.error(f"Error creating digital twin adapter in domain {iot_domain_id}")
        raise


@tool(
    description="Creates a new digital twin instance in a specified IoT domain."
)
def create_digital_twin_instance(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    auth_id: Annotated[Optional[str], "The OCID of the authentication resource for the instance"] = None,
    external_key: Annotated[
        Optional[str],
        "A unique identifier for the physical entity represented by the twin",
    ] = None,
    display_name: Annotated[Optional[str], "A user-friendly display name for the digital twin instance"] = None,
    description: Annotated[Optional[str], "A short description of the digital twin instance"] = None,
    digital_twin_adapter_id: Annotated[
        Optional[str],
        "The digital twin adapter OCID associated with the instance",
    ] = None,
    digital_twin_model_id: Annotated[
        Optional[str],
        "The digital twin model OCID associated with the instance",
    ] = None,
    digital_twin_model_spec_uri: Annotated[
        Optional[str],
        "The URI of the digital twin model specification",
    ] = None,
    connectivity_type: Annotated[
        Optional[str],
        "Digital twin connectivity type: DIRECT, INDIRECT, GATEWAY, or NONE",
    ] = None,
    gateways: Annotated[
        Optional[list[str] | str],
        "Gateway digital twin instance OCIDs for indirectly connected twins as an array or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_digital_twin_instance_details = oci.iot.models.CreateDigitalTwinInstanceDetails(
            iot_domain_id=iot_domain_id,
            auth_id=auth_id,
            external_key=external_key,
            display_name=display_name,
            description=description,
            digital_twin_adapter_id=digital_twin_adapter_id,
            digital_twin_model_id=digital_twin_model_id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            connectivity_type=connectivity_type,
            gateways=_parse_string_list_input(gateways, "gateways"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {"create_digital_twin_instance_details": create_digital_twin_instance_details}
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_instance = get_iot_client().create_digital_twin_instance(**kwargs)
        from .models import DigitalTwinInstanceModel

        return DigitalTwinInstanceModel.from_oci_model(digital_twin_instance.data).model_dump()
    except Exception:
        logger.error(f"Error creating digital twin instance in domain {iot_domain_id}")
        raise


@tool(
    description="Creates a new digital twin relationship in a specified IoT domain."
)
def create_digital_twin_relationship(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    content_path: Annotated[str, "The relationship name from the source digital twin model"],
    source_digital_twin_instance_id: Annotated[str, "The source digital twin instance identifier"],
    target_digital_twin_instance_id: Annotated[str, "The target digital twin instance identifier"],
    display_name: Annotated[
        Optional[str],
        "A user-friendly display name for the digital twin relationship",
    ] = None,
    description: Annotated[Optional[str], "A short description of the digital twin relationship"] = None,
    content: Annotated[
        Optional[dict[str, Any] | str],
        "The relationship property values as an object or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_digital_twin_relationship_details = oci.iot.models.CreateDigitalTwinRelationshipDetails(
            iot_domain_id=iot_domain_id,
            content_path=content_path,
            source_digital_twin_instance_id=source_digital_twin_instance_id,
            target_digital_twin_instance_id=target_digital_twin_instance_id,
            display_name=display_name,
            description=description,
            content=_parse_json_input(content, "content"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "create_digital_twin_relationship_details": create_digital_twin_relationship_details,
        }
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_relationship = get_iot_client().create_digital_twin_relationship(**kwargs)
        from .models import DigitalTwinRelationshipModel

        return DigitalTwinRelationshipModel.from_oci_model(digital_twin_relationship.data).model_dump()
    except Exception:
        logger.error(f"Error creating digital twin relationship in domain {iot_domain_id}")
        raise


@tool(
    description="Deletes a specific digital twin adapter by its identifier."
)
def delete_digital_twin_adapter(
    digital_twin_adapter_id: Annotated[str, "The digital twin adapter identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the digital twin adapter",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete digital twin adapter request",
    ] = None,
):
    try:
        kwargs = {"digital_twin_adapter_id": digital_twin_adapter_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        response = get_iot_client().delete_digital_twin_adapter(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting digital twin adapter {digital_twin_adapter_id}")
        raise


@tool(
    description="Deletes a specific digital twin instance by its identifier."
)
def delete_digital_twin_instance(
    digital_twin_instance_id: Annotated[str, "The digital twin instance identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the digital twin instance",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete digital twin instance request",
    ] = None,
):
    try:
        kwargs = {"digital_twin_instance_id": digital_twin_instance_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        response = get_iot_client().delete_digital_twin_instance(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting digital twin instance {digital_twin_instance_id}")
        raise


@tool(
    description="Deletes a specific digital twin model by its identifier."
)
def delete_digital_twin_model(
    digital_twin_model_id: Annotated[str, "The digital twin model identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the digital twin model",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete digital twin model request",
    ] = None,
):
    try:
        kwargs = {"digital_twin_model_id": digital_twin_model_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        response = get_iot_client().delete_digital_twin_model(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting digital twin model {digital_twin_model_id}")
        raise


@tool(
    description="Deletes a specific digital twin relationship by its identifier."
)
def delete_digital_twin_relationship(
    digital_twin_relationship_id: Annotated[str, "The digital twin relationship identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the digital twin relationship",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete digital twin relationship request",
    ] = None,
):
    try:
        kwargs = {"digital_twin_relationship_id": digital_twin_relationship_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        response = get_iot_client().delete_digital_twin_relationship(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting digital twin relationship {digital_twin_relationship_id}")
        raise


@tool(
    description="Updates a specific digital twin adapter by its identifier."
)
def update_digital_twin_adapter(
    digital_twin_adapter_id: Annotated[str, "The digital twin adapter identifier"],
    display_name: Annotated[Optional[str], "A user-friendly display name for the digital twin adapter"] = None,
    description: Annotated[Optional[str], "A short description of the digital twin adapter"] = None,
    inbound_envelope: Annotated[
        Optional[dict[str, Any] | str],
        "The adapter inbound envelope as a JSON object or JSON string",
    ] = None,
    inbound_routes: Annotated[
        Optional[list[dict[str, Any]] | str],
        "The adapter inbound routes as a JSON array or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the digital twin adapter",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update digital twin adapter request",
    ] = None,
):
    try:
        update_digital_twin_adapter_details = oci.iot.models.UpdateDigitalTwinAdapterDetails(
            display_name=display_name,
            description=description,
            inbound_envelope=_parse_json_input(inbound_envelope, "inbound_envelope"),
            inbound_routes=_parse_json_input(inbound_routes, "inbound_routes"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "digital_twin_adapter_id": digital_twin_adapter_id,
            "update_digital_twin_adapter_details": update_digital_twin_adapter_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_adapter = get_iot_client().update_digital_twin_adapter(**kwargs)
        from .models import DigitalTwinAdapterModel

        return DigitalTwinAdapterModel.from_oci_model(digital_twin_adapter.data).model_dump()
    except Exception:
        logger.error(f"Error updating digital twin adapter {digital_twin_adapter_id}")
        raise


@tool(
    description=(
        "Updates a digital twin instance. To upgrade an existing twin, select an adapter for the same "
        "model version or a compatible higher minor version in the same model family; this preserves "
        "twin identity. OCI checks compatibility. Major-version changes require a new twin, and model downgrades are unsupported."
    )
)
def update_digital_twin_instance(
    digital_twin_instance_id: Annotated[str, "The digital twin instance identifier"],
    auth_id: Annotated[Optional[str], "The OCID of the authentication resource for the instance"] = None,
    external_key: Annotated[
        Optional[str],
        "A unique identifier for the physical entity represented by the twin",
    ] = None,
    display_name: Annotated[
        Optional[str],
        "A user-friendly display name for the digital twin instance",
    ] = None,
    description: Annotated[Optional[str], "A short description of the digital twin instance"] = None,
    digital_twin_adapter_id: Annotated[
        Optional[str],
        "The digital twin adapter OCID associated with the instance",
    ] = None,
    digital_twin_model_id: Annotated[
        Optional[str],
        "The digital twin model OCID associated with the instance",
    ] = None,
    digital_twin_model_spec_uri: Annotated[
        Optional[str],
        "The URI of the digital twin model specification",
    ] = None,
    gateways: Annotated[
        Optional[list[str] | str],
        "Gateway digital twin instance OCIDs for indirectly connected twins as an array or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the digital twin instance",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update digital twin instance request",
    ] = None,
):
    try:
        update_digital_twin_instance_details = oci.iot.models.UpdateDigitalTwinInstanceDetails(
            auth_id=auth_id,
            external_key=external_key,
            display_name=display_name,
            description=description,
            digital_twin_adapter_id=digital_twin_adapter_id,
            digital_twin_model_id=digital_twin_model_id,
            digital_twin_model_spec_uri=digital_twin_model_spec_uri,
            gateways=_parse_string_list_input(gateways, "gateways"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "digital_twin_instance_id": digital_twin_instance_id,
            "update_digital_twin_instance_details": update_digital_twin_instance_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_instance = get_iot_client().update_digital_twin_instance(**kwargs)
        from .models import DigitalTwinInstanceModel

        return DigitalTwinInstanceModel.from_oci_model(digital_twin_instance.data).model_dump()
    except Exception:
        logger.error(f"Error updating digital twin instance {digital_twin_instance_id}")
        raise


@tool(
    description="Updates a specific digital twin model by its identifier."
)
def update_digital_twin_model(
    digital_twin_model_id: Annotated[str, "The digital twin model identifier"],
    display_name: Annotated[Optional[str], "A user-friendly display name for the digital twin model"] = None,
    description: Annotated[Optional[str], "A short description of the digital twin model"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the digital twin model",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update digital twin model request",
    ] = None,
):
    try:
        update_digital_twin_model_details = oci.iot.models.UpdateDigitalTwinModelDetails(
            display_name=display_name,
            description=description,
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "digital_twin_model_id": digital_twin_model_id,
            "update_digital_twin_model_details": update_digital_twin_model_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_model = get_iot_client().update_digital_twin_model(**kwargs)
        from .models import DigitalTwinModelModel

        return DigitalTwinModelModel.from_oci_model(digital_twin_model.data).model_dump()
    except Exception:
        logger.error(f"Error updating digital twin model {digital_twin_model_id}")
        raise


@tool(
    description="Updates a specific digital twin relationship by its identifier."
)
def update_digital_twin_relationship(
    digital_twin_relationship_id: Annotated[str, "The digital twin relationship identifier"],
    display_name: Annotated[
        Optional[str],
        "A user-friendly display name for the digital twin relationship",
    ] = None,
    description: Annotated[Optional[str], "A short description of the digital twin relationship"] = None,
    content: Annotated[
        Optional[dict[str, Any] | str],
        "The relationship property values as an object or JSON string",
    ] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the digital twin relationship",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update digital twin relationship request",
    ] = None,
):
    try:
        update_digital_twin_relationship_details = oci.iot.models.UpdateDigitalTwinRelationshipDetails(
            display_name=display_name,
            description=description,
            content=_parse_json_input(content, "content"),
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "digital_twin_relationship_id": digital_twin_relationship_id,
            "update_digital_twin_relationship_details": update_digital_twin_relationship_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        digital_twin_relationship = get_iot_client().update_digital_twin_relationship(**kwargs)
        from .models import DigitalTwinRelationshipModel

        return DigitalTwinRelationshipModel.from_oci_model(digital_twin_relationship.data).model_dump()
    except Exception:
        logger.error(f"Error updating digital twin relationship {digital_twin_relationship_id}")
        raise


@tool(
    description="Creates a new IoT domain in a specified IoT domain group."
)
def create_iot_domain(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"],
    compartment_id: Annotated[str, "The compartment identifier where the IoT domain will be created"],
    display_name: Annotated[Optional[str], "A user-friendly display name for the IoT domain"] = None,
    description: Annotated[Optional[str], "A short description of the IoT domain"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_iot_domain_details = oci.iot.models.CreateIotDomainDetails(
            iot_domain_group_id=iot_domain_group_id,
            compartment_id=compartment_id,
            display_name=display_name,
            description=description,
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {"create_iot_domain_details": create_iot_domain_details}
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        iot_domain = get_iot_client().create_iot_domain(**kwargs)
        from .models import IoTDomainModel

        return _provisioning_result(iot_domain, IoTDomainModel)
    except Exception:
        logger.error(f"Error creating IoT domain in group {iot_domain_group_id}")
        raise


@tool(
    description=(
        "Creates an IoT domain group in a specified compartment. New groups use PRODUCTION or DEVELOPMENT; "
        "if type is omitted, OCI defaults to DEVELOPMENT. The type cannot be changed after creation. "
        "Legacy STANDARD and LIGHTWEIGHT groups remain available until 2027-04-14."
    )
)
def create_iot_domain_group(
    compartment_id: Annotated[str, "The compartment identifier where the IoT domain group will be created"],
    type: Annotated[
        Optional[str],
        "Group type: PRODUCTION or DEVELOPMENT. OCI defaults to DEVELOPMENT when omitted. Legacy STANDARD and LIGHTWEIGHT types remain available until 2027-04-14. Type is immutable after creation; supplied values are passed through unchanged.",
    ] = None,
    display_name: Annotated[Optional[str], "A user-friendly display name for the IoT domain group"] = None,
    description: Annotated[Optional[str], "A short description of the IoT domain group"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        create_iot_domain_group_details = oci.iot.models.CreateIotDomainGroupDetails(
            compartment_id=compartment_id,
            type=type,
            display_name=display_name,
            description=description,
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {"create_iot_domain_group_details": create_iot_domain_group_details}
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        iot_domain_group = get_iot_client().create_iot_domain_group(**kwargs)
        from .models import IoTDomainGroupModel

        return _provisioning_result(iot_domain_group, IoTDomainGroupModel)
    except Exception:
        logger.error(f"Error creating IoT domain group in compartment {compartment_id}")
        raise


@tool(
    description="Moves a specific IoT domain to a different compartment."
)
def change_iot_domain_compartment(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    compartment_id: Annotated[str, "The target compartment identifier for the IoT domain"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when moving the IoT domain",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the change IoT domain compartment request",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
):
    try:
        change_iot_domain_compartment_details = oci.iot.models.ChangeIotDomainCompartmentDetails(
            compartment_id=compartment_id,
        )

        kwargs = {
            "iot_domain_id": iot_domain_id,
            "change_iot_domain_compartment_details": change_iot_domain_compartment_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token

        response = get_iot_client().change_iot_domain_compartment(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error changing IoT domain compartment for {iot_domain_id}")
        raise


@tool(
    description="Changes the data retention period configuration for a specific IoT domain."
)
def change_iot_domain_data_retention_period(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    type: Annotated[
        str,
        "The retention data type, such as RAW_DATA, REJECTED_DATA, HISTORIZED_DATA, or RAW_COMMAND_DATA",
    ],
    data_retention_period_in_days: Annotated[int, "The number of days to retain the selected data type"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating retention settings",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the data retention period change request",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
):
    try:
        change_iot_domain_data_retention_period_details = (
            oci.iot.models.ChangeIotDomainDataRetentionPeriodDetails(
                type=type,
                data_retention_period_in_days=data_retention_period_in_days,
            )
        )

        kwargs = {
            "iot_domain_id": iot_domain_id,
            "change_iot_domain_data_retention_period_details": (
                change_iot_domain_data_retention_period_details
            ),
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token

        response = get_iot_client().change_iot_domain_data_retention_period(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error changing data retention period for IoT domain {iot_domain_id}")
        raise


@tool(
    description="Moves a specific IoT domain group to a different compartment."
)
def change_iot_domain_group_compartment(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"],
    compartment_id: Annotated[str, "The target compartment identifier for the IoT domain group"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when moving the IoT domain group",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the change IoT domain group compartment request",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
):
    try:
        change_iot_domain_group_compartment_details = (
            oci.iot.models.ChangeIotDomainGroupCompartmentDetails(
                compartment_id=compartment_id,
            )
        )

        kwargs = {
            "iot_domain_group_id": iot_domain_group_id,
            "change_iot_domain_group_compartment_details": change_iot_domain_group_compartment_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token

        response = get_iot_client().change_iot_domain_group_compartment(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error changing IoT domain group compartment for {iot_domain_group_id}")
        raise


@tool(
    description="Configures data access for a specific IoT domain."
)
def configure_iot_domain_data_access(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    type: Annotated[str, "The data access configuration type: DIRECT, ORDS, or APEX"],
    db_allow_listed_identity_group_names: Annotated[
        Optional[list[str] | str],
        "Allowed identity group names for DIRECT access as a list or JSON string",
    ] = None,
    db_allowed_identity_domain_host: Annotated[
        Optional[str],
        "The allowed identity domain host for ORDS access",
    ] = None,
    db_workspace_admin_initial_password: Annotated[
        Optional[str],
        "The initial workspace admin password for APEX access",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when configuring IoT domain data access",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the configure IoT domain data access request",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
):
    try:
        normalized_type = type.upper()
        if normalized_type == "DIRECT":
            if db_allow_listed_identity_group_names is None:
                raise ValueError("DIRECT requires db_allow_listed_identity_group_names.")
            configure_iot_domain_data_access_details = oci.iot.models.DirectDataAccessDetails(
                db_allow_listed_identity_group_names=_parse_string_list_input(
                    db_allow_listed_identity_group_names,
                    "db_allow_listed_identity_group_names",
                ),
            )
        elif normalized_type == "ORDS":
            build_identity_token_url(db_allowed_identity_domain_host)
            configure_iot_domain_data_access_details = oci.iot.models.OrdsDataAccessDetails(
                db_allowed_identity_domain_host=db_allowed_identity_domain_host,
            )
        elif normalized_type == "APEX":
            if not db_workspace_admin_initial_password or not db_workspace_admin_initial_password.strip():
                raise ValueError("APEX requires db_workspace_admin_initial_password.")
            configure_iot_domain_data_access_details = oci.iot.models.ApexDataAccessDetails(
                db_workspace_admin_initial_password=db_workspace_admin_initial_password,
            )
        else:
            raise ValueError("type must be one of: DIRECT, ORDS, APEX")

        kwargs = {
            "iot_domain_id": iot_domain_id,
            "configure_iot_domain_data_access_details": configure_iot_domain_data_access_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token

        try:
            response = get_iot_client().configure_iot_domain_data_access(**kwargs)
        except Exception as exc:
            return error_result(
                code="control_plane_error", message="IoT data access configuration failed.",
                details={"status": getattr(exc, "status", None), "request_id": getattr(exc, "request_id", None)},
            )
        result = _response_to_dict(response)
        # The SDK operation has no response body. Never echo an APEX setup password.
        result["data"] = None
        return result
    except Exception:
        logger.error(f"Error configuring IoT domain data access for {iot_domain_id}")
        raise


@tool(
    description="Configures data access for a specific IoT domain group."
)
def configure_iot_domain_group_data_access(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"],
    db_allow_listed_vcn_ids: Annotated[list[str] | str, "Allowed VCN identifiers as a list or JSON string"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when configuring IoT domain group data access",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the configure IoT domain group data access request",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
):
    try:
        configure_iot_domain_group_data_access_details = (
            oci.iot.models.ConfigureIotDomainGroupDataAccessDetails(
                db_allow_listed_vcn_ids=_parse_string_list_input(
                    db_allow_listed_vcn_ids,
                    "db_allow_listed_vcn_ids",
                ),
            )
        )

        kwargs = {
            "iot_domain_group_id": iot_domain_group_id,
            "configure_iot_domain_group_data_access_details": configure_iot_domain_group_data_access_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id
        if opc_retry_token is not None:
            kwargs["opc_retry_token"] = opc_retry_token

        response = get_iot_client().configure_iot_domain_group_data_access(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error configuring IoT domain group data access for {iot_domain_group_id}")
        raise


@tool(
    description="Updates a specific IoT domain by its identifier."
)
def update_iot_domain(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    display_name: Annotated[Optional[str], "A user-friendly display name for the IoT domain"] = None,
    description: Annotated[Optional[str], "A short description of the IoT domain"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the IoT domain",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update IoT domain request",
    ] = None,
):
    try:
        update_iot_domain_details = oci.iot.models.UpdateIotDomainDetails(
            display_name=display_name,
            description=description,
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "iot_domain_id": iot_domain_id,
            "update_iot_domain_details": update_iot_domain_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        response = get_iot_client().update_iot_domain(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error updating IoT domain {iot_domain_id}")
        raise


@tool(
    description="Updates a specific IoT domain group by its identifier."
)
def update_iot_domain_group(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"],
    display_name: Annotated[
        Optional[str],
        "A user-friendly display name for the IoT domain group",
    ] = None,
    description: Annotated[Optional[str], "A short description of the IoT domain group"] = None,
    freeform_tags: Annotated[Optional[dict[str, str] | str], "Free-form tags as an object or JSON string"] = None,
    defined_tags: Annotated[
        Optional[dict[str, dict[str, Any]] | str],
        "Defined tags as an object or JSON string",
    ] = None,
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when updating the IoT domain group",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the update IoT domain group request",
    ] = None,
):
    try:
        update_iot_domain_group_details = oci.iot.models.UpdateIotDomainGroupDetails(
            display_name=display_name,
            description=description,
            freeform_tags=_parse_json_input(freeform_tags, "freeform_tags"),
            defined_tags=_parse_json_input(defined_tags, "defined_tags"),
        )

        kwargs = {
            "iot_domain_group_id": iot_domain_group_id,
            "update_iot_domain_group_details": update_iot_domain_group_details,
        }
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        response = get_iot_client().update_iot_domain_group(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error updating IoT domain group {iot_domain_group_id}")
        raise


@tool(
    description=(
        "Deletes an IoT domain by its identifier. OCI rejects deletion while active digital twin resources "
        "remain; delete the associated digital twin instances first."
    )
)
def delete_iot_domain(
    iot_domain_id: Annotated[str, "The IoT domain identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the IoT domain",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete IoT domain request",
    ] = None,
):
    try:
        kwargs = {"iot_domain_id": iot_domain_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        response = get_iot_client().delete_iot_domain(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting IoT domain {iot_domain_id}")
        raise


@tool(
    description="Deletes a specific IoT domain group by its identifier."
)
def delete_iot_domain_group(
    iot_domain_group_id: Annotated[str, "The IoT domain group identifier"],
    if_match: Annotated[
        Optional[str],
        "An etag value for optimistic concurrency control when deleting the IoT domain group",
    ] = None,
    opc_request_id: Annotated[
        Optional[str],
        "A unique Oracle-assigned identifier for the delete IoT domain group request",
    ] = None,
):
    try:
        kwargs = {"iot_domain_group_id": iot_domain_group_id}
        if if_match is not None:
            kwargs["if_match"] = if_match
        if opc_request_id is not None:
            kwargs["opc_request_id"] = opc_request_id

        response = get_iot_client().delete_iot_domain_group(**kwargs)
        return _response_to_dict(response)
    except Exception:
        logger.error(f"Error deleting IoT domain group {iot_domain_group_id}")
        raise


@tool(
    description="Invokes a raw command on a specific digital twin instance."
)
def invoke_raw_command(
    digital_twin_instance_id: Annotated[str, "The digital twin instance identifier"],
    request_endpoint: Annotated[str, "The device endpoint where the request should be forwarded"],
    request_data_format: Annotated[str, "The request payload format: JSON, TEXT, or BINARY"],
    request_data: Annotated[
        Optional[dict[str, Any] | str],
        "The request payload as an object, plain text, base64 string, or JSON string",
    ] = None,
    response_endpoint: Annotated[
        Optional[str],
        "The device endpoint from which a response is expected",
    ] = None,
    request_duration: Annotated[Optional[str], "The duration by which the request should be sent"] = None,
    response_duration: Annotated[
        Optional[str],
        "The duration by which the response should be received",
    ] = None,
    request_data_content_type: Annotated[
        Optional[str],
        "The MIME content type for the request payload",
    ] = None,
    opc_retry_token: Annotated[Optional[str], "A retry token for safely retrying the request"] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    try:
        details = _build_direct_invoke_raw_command_details(
            request_data_format=request_data_format,
            request_endpoint=request_endpoint,
            response_endpoint=response_endpoint,
            request_duration=request_duration,
            response_duration=response_duration,
            request_data_content_type=request_data_content_type,
            request_data=request_data,
        )
    except ValueError as exc:
        return invalid_input_error(resource_type="raw_command", message=str(exc), input_payload={})

    kwargs = {}
    if opc_retry_token is not None:
        kwargs["opc_retry_token"] = opc_retry_token
    if opc_request_id is not None:
        kwargs["opc_request_id"] = opc_request_id
    try:
        response = submit_raw_command(
            digital_twin_instance_id=digital_twin_instance_id,
            invoke_raw_command_details=details,
            **kwargs,
        )
        return _response_to_dict(response)
    except Exception as exc:
        return error_result(
            code="control_plane_error",
            message="Command submission could not be verified.",
            retry_hint=_COMMAND_FOLLOW_UP,
            details={
                "submission": "unknown",
                "digital_twin_instance_id": digital_twin_instance_id,
                "opc_request_id": getattr(exc, "request_id", None) or opc_request_id,
                "status": getattr(exc, "status", None),
            },
        )


@tool(
    description="Lists all OCI compartments that the current user has access to."
)
def list_compartments(
    include_root: Annotated[bool, "Include the root tenancy compartment"] = True
):
    from .models import CompartmentModel

    identity_client, tenancy_id = get_identity_client()
    compartments = {}
    warnings = []
    if include_root:
        try:
            root = identity_client.get_compartment(compartment_id=tenancy_id).data
            compartments[root.id] = root
        except Exception:
            warnings.append("The root tenancy compartment was unavailable.")

    kwargs = {"compartment_id": tenancy_id, "compartment_id_in_subtree": True, "access_level": "ACCESSIBLE"}
    seen = set()
    for _ in range(100):
        response = identity_client.list_compartments(**kwargs)
        for item in _normalize_items(response.data):
            if getattr(item, "id", None):
                compartments[item.id] = item
        page = response.headers.get("opc-next-page")
        if not page:
            break
        if page in seen:
            warnings.append("The compartment listing repeated a continuation token.")
            break
        seen.add(page)
        kwargs["page"] = page
    else:
        warnings.append("The compartment listing reached the 100-page limit.")

    result = _result_payload([CompartmentModel.from_oci_model(row).model_dump() for row in compartments.values()])
    if warnings:
        result.update(incomplete=True, warnings=warnings)
    return result


@tool(
    description="Lists raw data records from the Oracle IoT Data API for a specific IoT domain."
)
def list_raw_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    query_params: Annotated[
        Optional[dict[str, Any] | str],
        "Optional Data API query parameters as an object or JSON string",
    ] = None,
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path="/rawData",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        query_params=query_params,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Gets a raw data record by identifier from the Oracle IoT Data API for a specific IoT domain."
)
def get_raw_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    record_id: Annotated[str, "The raw data record identifier"],
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path=f"/rawData/{record_id}",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Lists rejected data records from the Oracle IoT Data API for a specific IoT domain."
)
def list_rejected_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    query_params: Annotated[
        Optional[dict[str, Any] | str],
        "Optional Data API query parameters as an object or JSON string",
    ] = None,
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path="/rejectedData",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        query_params=query_params,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Gets a rejected data record by identifier from the Oracle IoT Data API for a specific IoT domain."
)
def get_rejected_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    record_id: Annotated[str, "The rejected data record identifier"],
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path=f"/rejectedData/{record_id}",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Lists snapshot data records from the Oracle IoT Data API for a specific IoT domain."
)
def list_snapshot_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    query_params: Annotated[
        Optional[dict[str, Any] | str],
        "Optional Data API query parameters as an object or JSON string",
    ] = None,
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path="/snapshotData",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        query_params=query_params,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Lists historized data records from the Oracle IoT Data API for a specific IoT domain."
)
def list_historized_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    query_params: Annotated[
        Optional[dict[str, Any] | str],
        "Optional Data API query parameters as an object or JSON string",
    ] = None,
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path="/historizedData",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        query_params=query_params,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Gets a historized data record by identifier from the Oracle IoT Data API for a specific IoT domain."
)
def get_historized_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    record_id: Annotated[str, "The historized data record identifier"],
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path=f"/historizedData/{record_id}",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Lists raw command data records from the Oracle IoT Data API for a specific IoT domain."
)
def list_raw_command_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    query_params: Annotated[
        Optional[dict[str, Any] | str],
        "Optional Data API query parameters as an object or JSON string",
    ] = None,
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path="/rawCommandData",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        query_params=query_params,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )


@tool(
    description="Gets a raw command data record by identifier from the Oracle IoT Data API for a specific IoT domain."
)
def get_raw_command_data(
    iot_domain_group_short_id: Annotated[
        str,
        "The IoT domain group short identifier used by the Data API host",
    ],
    iot_domain_short_id: Annotated[str, "The IoT domain short identifier used by the Data API path"],
    record_id: Annotated[str, "The raw command data record identifier"],
    region: Annotated[
        Optional[str],
        "OCI region for the IoT Data API endpoint; defaults to the configured OCI profile region",
    ] = None,
    access_token: Annotated[
        Optional[str],
        "Bearer token for the IoT Data API; defaults to OCI_IOT_DATA_API_ACCESS_TOKEN if omitted",
    ] = None,
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    return _call_iot_data_api(
        resource_path=f"/rawCommandData/{record_id}",
        iot_domain_group_short_id=iot_domain_group_short_id,
        iot_domain_short_id=iot_domain_short_id,
        region=region,
        access_token=access_token,
        opc_request_id=opc_request_id,
    )

@tool(
    description="Return the full mapped digital twin adapter payload for debugging and migration workflows."
)
def get_digital_twin_adapter_full(
    digital_twin_adapter_id: Annotated[str, "The digital twin adapter OCID"],
):
    return _as_tool_result(get_digital_twin_adapter_record(digital_twin_adapter_id))


@tool(
    description="Return the full digital twin instance SDK payload for debugging and migration workflows."
)
def get_digital_twin_instance_full(
    digital_twin_instance_id: Annotated[str, "The digital twin instance OCID"],
    opc_request_id: Annotated[Optional[str], "A unique Oracle-assigned identifier for the request"] = None,
):
    kwargs = {"digital_twin_instance_id": digital_twin_instance_id}
    if opc_request_id is not None:
        kwargs["opc_request_id"] = opc_request_id
    response = get_iot_client().get_digital_twin_instance(**kwargs)
    return _as_tool_result(oci.util.to_dict(response.data))


@tool(description="Return the control-plane and domain-context resources that explain how a twin is wired into OCI IoT.")
def get_twin_platform_context(
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
):
    return _as_tool_result(
        get_twin_platform_context_impl(
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
        )
    )


@tool(description="Derive normalized IoT domain context for ORDS and operator workflows.")
def derive_domain_context(
    iot_domain_id: Annotated[str | None, "The IoT domain OCID"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
):
    context = resolve_domain_context_for_tool(
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    return _as_tool_result(context)


@tool(
    description=(
        "Examines up to 20 returned records per collection for one twin and summarizes the latest "
        "snapshot, historized, raw-command, and rejected-data records among them. "
        "For a current telemetry reading, use get_digital_twin_instance_content with should_include_metadata=true. "
        "Report the measured value and its own observation time. If only the value is available, "
        "report its time as unknown. If a successful read contains no measurement, report both "
        "the reading and observation time as unknown from this source."
    )
)
def get_latest_twin_state(
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
):
    return _as_tool_result(
        get_latest_twin_state_impl(
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
        )
    )


@tool(description="Check snapshot availability and observation time. Current reporting requires evidence of change.")
def validate_twin_readiness(
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
):
    return _as_tool_result(
        validate_twin_readiness_impl(
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
        )
    )


@tool(description="Return a reusable IoT Data API bearer from cache or an approved ORDS token request, plus domain context.")
def get_data_api_token(
    iot_domain_id: Annotated[str | None, "The IoT domain OCID"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
):
    token_payload = get_data_api_token_impl(
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    return _as_tool_result(token_payload)


@tool(description="Fetch a raw command by ORDS record ID. The OCI opc-request-id is a separate identifier.")
def get_raw_command_by_request_id(
    request_id: Annotated[str, "The IoT Data API raw command record ID"],
    iot_domain_id: Annotated[str | None, "The IoT domain OCID"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
    digital_twin_instance_id: Annotated[str | None, "Optional digital twin OCID for validation"] = None,
    digital_twin_instance_name: Annotated[str | None, "Optional digital twin display name for validation"] = None,
    since: Annotated[str | None, "Optional RFC 3339 lower bound for validation"] = None,
    until: Annotated[str | None, "Optional RFC 3339 upper bound for validation"] = None,
):
    return _as_tool_result(
        get_raw_command_by_request_id_impl(
            request_id=request_id,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            since=since,
            until=until,
        )
    )


@tool(description="List recent raw command records for a digital twin instance.")
def list_recent_raw_commands_for_twin(
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
    limit: Annotated[int, "Maximum records to return"] = 20,
    since: Annotated[str | None, "Optional RFC 3339 lower bound"] = None,
    until: Annotated[str | None, "Optional RFC 3339 upper bound"] = None,
):
    limit_error = _limit_error(field_name="limit", value=limit)
    if limit_error:
        return limit_error
    return list_recent_raw_commands_for_twin_impl(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
        limit=limit,
        since=since,
        until=until,
    )


@tool(description="Submit one device command and inspect a bounded ORDS sample. Candidate records cannot confirm delivery.")
def invoke_raw_command_and_wait(
    request_endpoint: Annotated[str, "Device endpoint for the outbound request"],
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
    request_data_format: Annotated[str, "TEXT, JSON, or BINARY"] = "TEXT",
    request_data: Annotated[object, "Request payload"] = "",
    response_endpoint: Annotated[str | None, "Optional response endpoint"] = None,
    request_duration: Annotated[str | None, "Request duration string"] = None,
    response_duration: Annotated[str | None, "Response duration string"] = None,
    timeout: Annotated[int, "Maximum seconds for the post-submission ORDS search"] = 30,
    opc_retry_token: Annotated[str | None, "Optional stable OCI retry token for this submission"] = None,
    request_data_content_type: Annotated[str | None, "MIME content type of the payload"] = None,
):
    result = invoke_raw_command_and_wait_impl(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
        request_endpoint=request_endpoint,
        request_data_format=request_data_format,
        request_data=request_data,
        response_endpoint=response_endpoint,
        request_duration=request_duration,
        response_duration=response_duration,
        opc_retry_token=opc_retry_token,
        request_data_content_type=request_data_content_type,
        timeout=timeout,
    )
    return _as_tool_result(result)


@tool(description="Wait for a twin snapshot update after a given timestamp.")
def wait_for_twin_update(
    since: Annotated[str, "RFC 3339 timestamp"],
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
    content_path: Annotated[str | None, "Optional exact snapshot content path"] = None,
    timeout: Annotated[int, "Maximum seconds to wait"] = 30,
):
    if not since:
        return error_result(
            code="invalid_input",
            message="since is required and must be an RFC 3339 timestamp.",
            retry_hint="Retry with since set to an RFC 3339 timestamp.",
            details={"since": since},
        )
    return _as_tool_result(
        wait_for_twin_update_impl(
            digital_twin_instance_id=digital_twin_instance_id,
            digital_twin_instance_name=digital_twin_instance_name,
            iot_domain_id=iot_domain_id,
            iot_domain_display_name=iot_domain_display_name,
            domain_short_id=domain_short_id,
            compartment_id=compartment_id,
            content_path=content_path,
            since=since,
            timeout=timeout,
        )
    )


@tool(description="List recent rejected ingest records for a digital twin instance.")
def list_recent_rejected_data_for_twin(
    digital_twin_instance_id: Annotated[str | None, "The digital twin instance OCID"] = None,
    digital_twin_instance_name: Annotated[str | None, "The digital twin instance display name"] = None,
    iot_domain_id: Annotated[str | None, "The IoT domain OCID for friendly twin lookup"] = None,
    iot_domain_display_name: Annotated[str | None, "The IoT domain display name for friendly twin lookup"] = None,
    domain_short_id: Annotated[str | None, "The IoT domain short ID for friendly twin lookup"] = None,
    compartment_id: Annotated[str | None, "Compartment OCID for friendly domain lookup"] = None,
    limit: Annotated[int, "Maximum records to return"] = 20,
    since: Annotated[str | None, "Optional RFC 3339 lower bound"] = None,
    until: Annotated[str | None, "Optional RFC 3339 upper bound"] = None,
):
    limit_error = _limit_error(field_name="limit", value=limit)
    if limit_error:
        return limit_error
    return list_recent_rejected_data_for_twin_impl(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
        limit=limit,
        since=since,
        until=until,
    )


@tool(
    description="Health check endpoint for the OCI IoT MCP server."
)
def health_check():
    """Health check endpoint that verifies the server is running."""
    return {
        "status": "healthy",
        "service": "oci-iot-mcp-server",
        "version": __version__
    }

def main():
    """Main function to run the MCP server."""
    discovery_modes = {"--explore-domain", "--read-only-domain"}
    if discovery_modes.intersection(sys.argv[1:]):
        if len(sys.argv) != 3 or sys.argv[1] not in discovery_modes:
            raise SystemExit(2)
        from .discovery import build_discovery

        try:
            discovery = build_discovery(sys.argv[2], everyday=sys.argv[1] == "--read-only-domain")
        except Exception:
            raise SystemExit("Discovery requires one valid domain and a stable OCI configuration.") from None
        # FastMCP's optional banner checks for updates over the network.
        discovery.run(transport="stdio", show_banner=False)
        return
    modes = {"--shared-http", "--shared-http-read-only", "--shared-http-cloud-disabled", "--offline-fixture-http"}
    if sys.argv[1:] and sum(arg in modes for arg in sys.argv[1:]) != 1:
        raise SystemExit(2)
    if "--shared-http" in sys.argv[1:]:
        import argparse
        from pathlib import Path
        import uvicorn
        from .shared_http import build_full_shared_http_app, load_caller_tokens

        parser = argparse.ArgumentParser(allow_abbrev=False, description="Authenticated full IoT HTTP service")
        parser.add_argument("--shared-http", action="store_true", required=True)
        parser.add_argument("--caller-config", type=Path, required=True)
        parser.add_argument("--environment-config", type=Path, required=True)
        parser.add_argument("--service-identity", required=True)
        parser.add_argument("--listen-host", choices=("127.0.0.1",), default="127.0.0.1")
        parser.add_argument("--listen-port", type=int, default=8765)
        args = parser.parse_args()
        app = build_full_shared_http_app(
            mcp, caller_tokens=load_caller_tokens(args.caller_config),
            environment_config=args.environment_config, service_identity=args.service_identity,
            port=args.listen_port,
        )
        uvicorn.run(app, host=args.listen_host, port=args.listen_port,
                    access_log=False, log_level="warning")
        return
    if "--shared-http-read-only" in sys.argv[1:]:
        import argparse
        from pathlib import Path

        import uvicorn

        from .shared_http import build_shared_readonly_http_app, load_caller_tokens
        from .shared_readonly import load_read_policy

        parser = argparse.ArgumentParser(allow_abbrev=False, description="Authenticated bounded OCI IoT read-only HTTP mode")
        parser.add_argument("--shared-http-read-only", action="store_true", required=True)
        parser.add_argument("--caller-config", type=Path, required=True)
        parser.add_argument("--read-policy", type=Path, required=True)
        parser.add_argument("--listen-host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
        parser.add_argument("--listen-port", type=int, default=8765)
        args = parser.parse_args()
        tokens = load_caller_tokens(args.caller_config)
        policy = load_read_policy(args.read_policy)
        app = build_shared_readonly_http_app(mcp, caller_tokens=tokens, policy=policy, port=args.listen_port)
        uvicorn.run(app, host=args.listen_host, port=args.listen_port,
                    access_log=False, log_level="warning")
        return
    if "--shared-http-cloud-disabled" in sys.argv[1:]:
        import argparse
        from pathlib import Path

        import uvicorn

        from .shared_http import build_shared_http_app, load_caller_tokens

        parser = argparse.ArgumentParser(
            allow_abbrev=False, description="Authenticated shared HTTP catalog; cloud operations disabled"
        )
        parser.add_argument("--shared-http-cloud-disabled", action="store_true", required=True)
        parser.add_argument("--caller-config", type=Path, required=True)
        parser.add_argument("--listen-host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
        parser.add_argument("--listen-port", type=int, default=8765)
        args = parser.parse_args()
        tokens = load_caller_tokens(args.caller_config)
        app = build_shared_http_app(mcp, caller_tokens=tokens, port=args.listen_port)
        uvicorn.run(app, host=args.listen_host, port=args.listen_port,
                    access_log=False, log_level="warning")
        return
    if "--offline-fixture-http" in sys.argv[1:]:
        import argparse
        import stat
        from pathlib import Path

        import uvicorn

        from .runtime_http import build_fixture_app

        parser = argparse.ArgumentParser(allow_abbrev=False, description="Synthetic local HTTP fixture; no OCI capability")
        parser.add_argument("--offline-fixture-http", action="store_true", required=True)
        parser.add_argument("--caller-config", type=Path, required=True)
        parser.add_argument("--listen-host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
        parser.add_argument("--port", type=int, default=8765)
        args = parser.parse_args()
        try:
            info = args.caller_config.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o777 != 0o600
                    or info.st_uid != os.getuid() or info.st_size > 65536):
                raise ValueError
            tokens = json.loads(args.caller_config.read_text())
            if not isinstance(tokens, dict):
                raise ValueError
            app = build_fixture_app(caller_tokens=tokens, port=args.port)
        except (OSError, ValueError, TypeError):
            raise RuntimeError("fixture_configuration_invalid") from None
        uvicorn.run(app, host=args.listen_host, port=args.port,
                    access_log=False, log_level="warning")
        return
    try:
        mcp.run(transport="stdio")
    except Exception:
        logger.error("Error running MCP server")
        raise

if __name__ == "__main__":
    main()
