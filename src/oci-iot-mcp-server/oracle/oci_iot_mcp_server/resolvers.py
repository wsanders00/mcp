from .control_plane import (
    _IncompleteLookup,
    _iter_iot_domains_for_selector,
    _iter_twin_instances_for_selector,
    get_digital_twin_instance_record,
    get_iot_domain_record,
    list_digital_twin_instances_records,
)
from .errors import ambiguity_error, error_result, invalid_input_error, not_found_error
from .tool_models import success_result


def _first_label(host: str | None) -> str | None:
    return host.split(".", 1)[0] if host else None


def _select_friendly_matches(rows, predicate, resource_type):
    matches = {}
    try:
        for row in rows:
            if predicate(row) and row["id"] not in matches:
                matches[row["id"]] = row
                if len(matches) == 2:
                    break
    except _IncompleteLookup as exc:
        return [], error_result(
            code="incomplete_lookup",
            message="Friendly lookup could not complete within its pagination safeguards.",
            resource_type=resource_type,
            retry_hint="Retry with the OCID of the intended resource.",
            details=exc.details,
        )
    return list(matches.values()), None


def resolve_domain_selector(
    *,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
) -> dict:
    if iot_domain_id:
        return success_result({"id": iot_domain_id})

    if not compartment_id:
        return invalid_input_error(
            resource_type="iot_domain",
            message="Friendly IoT domain lookup requires compartment_id.",
            input_payload={
                "iot_domain_display_name": iot_domain_display_name,
                "domain_short_id": domain_short_id,
            },
            retry_hint="Retry with iot_domain_id or include compartment_id.",
        )

    def domain_rows():
        seen = set()
        details_read = 0
        for row in _iter_iot_domains_for_selector(compartment_id=compartment_id):
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if domain_short_id and not row.get("device_host"):
                if details_read >= 100:
                    raise _IncompleteLookup("detail_limit", None, len(seen))
                details_read += 1
                try:
                    detail = get_iot_domain_record(row["id"])
                    if detail.get("id") != row["id"] or not detail.get("device_host"):
                        raise ValueError
                    row = detail
                except Exception:
                    raise _IncompleteLookup("detail_unavailable", None, len(seen)) from None
            yield row

    unique_matches, error = _select_friendly_matches(
        domain_rows()
        if iot_domain_display_name or domain_short_id else (),
        lambda row: (
            bool(iot_domain_display_name and row.get("name") == iot_domain_display_name)
            or bool(domain_short_id and _first_label(row.get("device_host")) == domain_short_id)
        ),
        "iot_domain",
    )
    if error:
        return error
    if not unique_matches:
        return not_found_error(
            resource_type="iot_domain",
            message="No IoT domain matched the provided selector.",
            input_payload={
                "iot_domain_display_name": iot_domain_display_name,
                "domain_short_id": domain_short_id,
                "compartment_id": compartment_id,
            },
        )

    if len(unique_matches) > 1:
        return ambiguity_error(
            resource_type="iot_domain",
            message="Multiple IoT domains matched the provided selector.",
            input_payload={
                "iot_domain_display_name": iot_domain_display_name,
                "domain_short_id": domain_short_id,
                "compartment_id": compartment_id,
            },
            candidates=[
                {"id": row["id"], "display_name": row.get("name")}
                for row in unique_matches
            ],
        )

    return success_result(unique_matches[0])


def resolve_twin_selector(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
) -> dict:
    if digital_twin_instance_id:
        return success_result(
            get_digital_twin_instance_record(
                digital_twin_instance_id=digital_twin_instance_id
            )
        )

    if not iot_domain_id:
        return invalid_input_error(
            resource_type="digital_twin_instance",
            message="Friendly digital twin lookup requires an IoT domain selector.",
            input_payload={"digital_twin_instance_name": digital_twin_instance_name},
            retry_hint="Retry with digital_twin_instance_id or include iot_domain_id.",
        )

    if not digital_twin_instance_name:
        # Preserve the direct helper's legacy missing-name, single-page behavior.
        matches = [
            row
            for row in list_digital_twin_instances_records(iot_domain_id=iot_domain_id)
            if row.get("name") == digital_twin_instance_name
        ]
    else:
        matches, error = _select_friendly_matches(
            _iter_twin_instances_for_selector(iot_domain_id=iot_domain_id),
            lambda row: row.get("name") == digital_twin_instance_name,
            "digital_twin_instance",
        )
        if error:
            return error
    if not matches:
        return not_found_error(
            resource_type="digital_twin_instance",
            message="No digital twin instance matched the provided selector.",
            input_payload={
                "digital_twin_instance_name": digital_twin_instance_name,
                "iot_domain_id": iot_domain_id,
            },
        )

    if len(matches) > 1:
        return ambiguity_error(
            resource_type="digital_twin_instance",
            message=(
                f"Multiple digital twin instances matched display name "
                f"'{digital_twin_instance_name}'."
            ),
            input_payload={
                "digital_twin_instance_name": digital_twin_instance_name,
                "iot_domain_id": iot_domain_id,
            },
            candidates=[
                {"id": row["id"], "display_name": row.get("name")}
                for row in matches
            ],
        )

    return success_result(matches[0])


def resolve_twin_for_tool(
    *,
    digital_twin_instance_id: str | None = None,
    digital_twin_instance_name: str | None = None,
    iot_domain_id: str | None = None,
    iot_domain_display_name: str | None = None,
    domain_short_id: str | None = None,
    compartment_id: str | None = None,
    for_write: bool = False,
) -> dict:
    def domain_conflicts(domain_id):
        if not (iot_domain_display_name or domain_short_id or compartment_id):
            return False
        domain = get_iot_domain_record(domain_id)
        return (
            (iot_domain_display_name and domain.get("name") != iot_domain_display_name)
            or (domain_short_id and _first_label(domain.get("device_host")) != domain_short_id)
            or (compartment_id and domain.get("compartment_id") != compartment_id)
        )

    def conflict_error():
        return invalid_input_error(
            resource_type="digital_twin_instance", message="Conflicting write target qualifiers.", input_payload={},
        )

    if digital_twin_instance_id:
        result = resolve_twin_selector(digital_twin_instance_id=digital_twin_instance_id)
        if not result["ok"]:
            return result
        twin = result["data"]
        if for_write and (
            twin.get("id") != digital_twin_instance_id
            or (digital_twin_instance_name and twin.get("name") != digital_twin_instance_name)
            or not twin.get("iot_domain_id")
            or (iot_domain_id and twin["iot_domain_id"] != iot_domain_id)
            or domain_conflicts(twin["iot_domain_id"])
        ):
            return conflict_error()
        return twin

    if not digital_twin_instance_name:
        return invalid_input_error(
            resource_type="digital_twin_instance",
            message="A digital twin selector is required.",
            input_payload={
                "digital_twin_instance_id": digital_twin_instance_id,
                "digital_twin_instance_name": digital_twin_instance_name,
            },
            retry_hint="Retry with digital_twin_instance_id or digital_twin_instance_name.",
        )

    domain_result = resolve_domain_selector(
        iot_domain_id=iot_domain_id,
        iot_domain_display_name=iot_domain_display_name,
        domain_short_id=domain_short_id,
        compartment_id=compartment_id,
    )
    if not domain_result["ok"]:
        return domain_result

    if for_write and domain_conflicts(domain_result["data"]["id"]):
        return conflict_error()

    result = resolve_twin_selector(
        digital_twin_instance_name=digital_twin_instance_name,
        iot_domain_id=domain_result["data"]["id"],
    )
    if for_write and result["ok"] and result["data"].get("iot_domain_id") != domain_result["data"]["id"]:
        return conflict_error()
    return result["data"] if result["ok"] else result
