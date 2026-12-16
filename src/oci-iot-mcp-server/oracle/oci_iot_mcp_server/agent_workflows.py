import os
from datetime import UTC, datetime

from .control_plane import (
    get_digital_twin_adapter_record,
    get_digital_twin_instance_record,
    get_digital_twin_model_record,
    get_iot_domain_group_record,
    get_iot_domain_record,
    list_digital_twin_instances_page_record,
)
from .data_plane import (
    DataApiTokenError,
    build_ords_base_url,
    get_cached_data_api_token,
    list_historized_records,
    list_raw_command_records,
    list_rejected_data_records,
    list_snapshot_records,
    require_token_credentials,
    require_operator_trust,
)
from .errors import error_result
from .domain_context import derive_domain_context
from .polling import observation_time_key
from .resolvers import resolve_twin_for_tool


def _is_error(payload) -> bool:
    return isinstance(payload, dict) and payload.get("ok") is False


def _latest_by_field(rows: list[dict], field_name: str) -> dict | None:
    if not rows:
        return None
    return max(rows, key=lambda row: observation_time_key(row.get(field_name)) or (datetime.min.replace(tzinfo=UTC), ""))


def _latest_observation(rows: list[dict]) -> tuple[dict | None, str | None]:
    latest = rows[0] if rows else None
    latest_key = None
    observed_at = None
    for row in rows:
        value = row.get("time_observed")
        key = observation_time_key(value)
        if key is None:
            continue
        if latest_key is None or key > latest_key:
            latest_key = key
            latest = row
            observed_at = value
    return latest, observed_at


def resolve_twin_bundle(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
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

    domain = get_iot_domain_record(twin["iot_domain_id"])
    domain_group = get_iot_domain_group_record(domain["iot_domain_group_id"])
    domain_context = derive_domain_context(
        iot_domain=domain,
        iot_domain_group=domain_group,
    ).model_dump()

    adapter = None
    model = None
    model_id = twin.get("digital_twin_model_id")
    if twin.get("digital_twin_adapter_id"):
        adapter = get_digital_twin_adapter_record(twin["digital_twin_adapter_id"])
        if adapter.get("iot_domain_id") not in (None, twin["iot_domain_id"]):
            return error_result(code="conflicting_domain_ids", message="Twin and adapter reference different domains.")
        adapter_model_id = adapter.get("digital_twin_model_id")
        if model_id and adapter_model_id and model_id != adapter_model_id:
            return error_result(
                code="conflicting_model_ids", message="Twin and adapter reference different models.",
                details={"twin_model_id": model_id, "adapter_model_id": adapter_model_id},
            )
        model_id = model_id or adapter_model_id
    if model_id:
        model = get_digital_twin_model_record(model_id)

    return {
        "twin": twin,
        "domain": domain,
        "domain_group": domain_group,
        "domain_context": domain_context,
        "adapter": adapter,
        "model": model,
    }


def resolve_twin_bundle_with_token(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
    bundle = resolve_twin_bundle(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(bundle):
        return bundle

    trust = require_operator_trust(domain_context=bundle["domain_context"], env=os.environ)
    if _is_error(trust):
        return trust
    credentials = require_token_credentials(os.environ)
    if _is_error(credentials):
        return credentials

    try:
        token = get_cached_data_api_token(
            domain_context=bundle["domain_context"],
            env=os.environ,
            now=lambda: datetime.now(UTC),
        )
    except DataApiTokenError as exc:
        return error_result(
            code=exc.code,
            message="IoT Data API token access failed.",
            retry_hint=exc.retry_hint,
            details={key: value for key, value in exc.details.items()
                     if key in {"status", "opc_request_id"}},
        )
    except Exception:
        return error_result(
            code="data_plane_error",
            message="Failed to mint an IoT Data API bearer token.",
            retry_hint="Verify the ORDS credentials and domain access, then retry.",

        )
    return bundle, token


def _summarize_checks(checks: list[dict]) -> str:
    if any(check.get("status") == "error" for check in checks):
        return "error"
    if any(check.get("status") == "warning" for check in checks):
        return "warning"
    return "ok"


def _build_check(name: str, status: str, details: dict | None = None) -> dict:
    return {"name": name, "status": status, "details": details or {}}


def _safe_exception_payload(message: str, exc: Exception) -> dict:
    return {"message": message, "error_type": exc.__class__.__name__}


def resolve_gateway_topology(bundle: dict, *, gateway_children_limit: int = 100) -> dict:
    twin = bundle["twin"]
    connectivity_type = twin.get("connectivity_type")
    gateway_ids = twin.get("gateways") or []
    topology = {
        "connectivity_type": connectivity_type,
        "forwarding_status": "unknown",
        "gateways": gateway_ids,
        "gateway_twins": [],
        "gateway_resolution_errors": [],
        "child_discovery_errors": [],
        "child_discovery_truncated": False,
        "indirect_children": [],
        "warnings": [],
    }

    if connectivity_type == "INDIRECT":
        if not gateway_ids:
            topology["warnings"].append("Indirect twin has no gateway references.")
            return topology
        for gateway_id in gateway_ids:
            try:
                gateway = get_digital_twin_instance_record(gateway_id)
            except Exception as exc:
                topology["gateway_resolution_errors"].append(
                    {
                        "gateway_id": gateway_id,
                        **_safe_exception_payload("Gateway twin could not be resolved.", exc),
                    }
                )
                continue
            if _is_error(gateway):
                topology["gateway_resolution_errors"].append(
                    {"gateway_id": gateway_id, "error": gateway["error"]}
                )
            else:
                topology["gateway_twins"].append(gateway)
        if topology["gateway_resolution_errors"]:
            topology["warnings"].append("One or more gateway twins could not be resolved.")
        return topology

    if connectivity_type == "GATEWAY":
        iot_domain_id = twin.get("iot_domain_id")
        if not iot_domain_id:
            topology["warnings"].append("Gateway child discovery requires the twin iot_domain_id.")
            return topology
        try:
            child_page = list_digital_twin_instances_page_record(
                iot_domain_id=iot_domain_id,
                connectivity_type="INDIRECT",
                limit=gateway_children_limit,
            )
        except Exception as exc:
            topology["child_discovery_errors"].append(
                _safe_exception_payload("Unable to discover indirect child twins for gateway.", exc)
            )
            topology["warnings"].append("Indirect child discovery failed; gateway topology may be incomplete.")
            return topology
        topology["indirect_children"] = [
            child for child in child_page["items"] if twin["id"] in (child.get("gateways") or [])
        ]
        topology["child_discovery_truncated"] = bool(child_page.get("opc_next_page") or child_page.get("incomplete"))
        if topology["child_discovery_truncated"]:
            topology["warnings"].append(
                "Indirect child discovery is bounded to one SDK list call and may not include every child twin."
            )
        return topology

    return topology


def _gateway_topology_check(topology: dict) -> dict:
    connectivity_type = topology.get("connectivity_type")
    if connectivity_type == "INDIRECT" and not topology.get("gateways"):
        return _build_check(
            "gateway_topology",
            "warning",
            {
                "connectivity_type": connectivity_type,
                "message": "Indirect twin has no gateway references.",
            },
        )
    if topology.get("gateway_resolution_errors"):
        return _build_check(
            "gateway_topology",
            "warning",
            {
                "connectivity_type": connectivity_type,
                "gateway_resolution_errors": topology["gateway_resolution_errors"],
            },
        )
    if topology.get("child_discovery_errors"):
        return _build_check(
            "gateway_topology",
            "warning",
            {
                "connectivity_type": connectivity_type,
                "child_discovery_errors": topology["child_discovery_errors"],
            },
        )
    if topology.get("child_discovery_truncated"):
        return _build_check(
            "gateway_topology",
            "warning",
            {
                "connectivity_type": connectivity_type,
                "child_discovery_truncated": True,
                "indirect_child_count": len(topology.get("indirect_children") or []),
                "warnings": topology.get("warnings") or [],
            },
        )
    if topology.get("warnings"):
        return _build_check(
            "gateway_topology",
            "warning",
            {
                "connectivity_type": connectivity_type,
                "gateway_count": len(topology.get("gateway_twins") or []),
                "indirect_child_count": len(topology.get("indirect_children") or []),
                "warnings": topology["warnings"],
            },
        )
    return _build_check(
        "gateway_topology",
        "ok",
        {
            "connectivity_type": connectivity_type,
            "gateway_count": len(topology.get("gateway_twins") or []),
            "indirect_child_count": len(topology.get("indirect_children") or []),
            "warnings": topology.get("warnings") or [],
        },
    )


def validate_twin_readiness_impl(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
    resolved = resolve_twin_bundle_with_token(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(resolved):
        return resolved

    bundle, token = resolved
    twin = bundle["twin"]
    domain_context = bundle["domain_context"]
    base_url = build_ords_base_url(domain_context)
    snapshot_rows, snapshot_error = _read_records(
        list_snapshot_records, base_url=base_url, token=token.access_token,
        digital_twin_instance_id=twin["id"], target_count=10,
    )
    _, observed_at = _latest_observation(snapshot_rows)

    checks = [
        _build_check(
            "selector_resolution",
            "ok",
            {"twin_id": twin["id"], "twin_name": twin.get("name")},
        ),
        _build_check(
            "domain_context",
            "ok",
            {
                "region": domain_context.get("region"),
                "domain_short_id": domain_context.get("domain_short_id"),
            },
        ),
        _build_check(
            "ords_credentials",
            "ok",
            {"validated_during_token_access": True},
        ),
        _build_check(
            "token_access",
            "ok",
            {"expires_at": getattr(token, "expires_at", None),
             "cache_hit": getattr(token, "cache_hit", False)},
        ),
        _build_check(
            "snapshot_read",
            "error" if snapshot_error else "warning" if not snapshot_rows or getattr(snapshot_rows, "incomplete", False) else "ok",
            {
                "count": len(snapshot_rows),
                "incomplete": bool(getattr(snapshot_rows, "incomplete", False)),
                "observed_at": observed_at,
                "reporting_status": "unknown",
                **({"error": snapshot_error} if snapshot_error else {}),
                "message": "No snapshot records found" if not snapshot_rows and not snapshot_error else None,
            },
        ),
    ]
    gateway_topology = bundle.get("gateway_topology") or resolve_gateway_topology(bundle)
    checks.append(_gateway_topology_check(gateway_topology))

    overall_status = _summarize_checks(checks)
    return {
        "overall_status": overall_status,
        "twin": twin,
        "gateway_topology": gateway_topology,
        "checks": checks,
    }


def get_twin_platform_context_impl(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
    bundle = resolve_twin_bundle(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(bundle):
        return bundle
    bundle["gateway_topology"] = resolve_gateway_topology(bundle)
    return bundle


def get_latest_twin_state_impl(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
):
    resolved = resolve_twin_bundle_with_token(
        digital_twin_instance_id=digital_twin_instance_id,
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if _is_error(resolved):
        return resolved

    bundle, token = resolved
    base_url = build_ords_base_url(bundle["domain_context"])
    twin_id = bundle["twin"]["id"]
    source_errors = {}
    rows = {}
    for source, reader in (("snapshot", list_snapshot_records), ("historized", list_historized_records),
                           ("raw_command", list_raw_command_records), ("rejected_data", list_rejected_data_records)):
        rows[source], failure = _read_records(reader, base_url=base_url, token=token.access_token,
                                             digital_twin_instance_id=twin_id, target_count=20)
        if failure:
            source_errors[source] = failure
    snapshot_rows, historized_rows = rows["snapshot"], rows["historized"]
    raw_command_rows, rejected_rows = rows["raw_command"], rows["rejected_data"]

    latest_snapshot, snapshot_time = _latest_observation(snapshot_rows)
    latest_historized, historized_time = _latest_observation(historized_rows)
    latest_raw_command = _latest_by_field(raw_command_rows, "time_created")
    latest_rejected = _latest_by_field(rejected_rows, "time_received")

    return {
        "twin": bundle["twin"],
        "sample_limit_per_source": 20,
        "source_errors": source_errors,
        "sampled_counts": {source: len(records) for source, records in rows.items()},
        "incomplete_sources": [source for source, records in rows.items()
                               if source in source_errors or getattr(records, "incomplete", False)],
        "latest_snapshot": latest_snapshot,
        "latest_historized": latest_historized,
        "latest_raw_command": latest_raw_command,
        "latest_rejected_data": latest_rejected,
        "observed_timestamps": {
            "snapshot": snapshot_time,
            "historized": historized_time,
            "raw_command": latest_raw_command.get("time_created") if latest_raw_command else None,
            "rejected_data": latest_rejected.get("time_received") if latest_rejected else None,
        },
    }


def _read_records(reader, **kwargs):
    """Keep usable sources when another bounded data read fails."""
    try:
        rows = reader(**kwargs)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return [], {"code": "malformed_data", "message": "Data source returned malformed records."}
        return rows, None
    except Exception as exc:
        details = {}
        status = getattr(exc, "status", None)
        if isinstance(status, int):
            details["status"] = status
        request_id = getattr(exc, "request_id", None)
        if isinstance(request_id, str):
            details["opc_request_id"] = request_id
        return [], {"code": "data_source_unavailable", "message": "Data source read failed.", **details}
