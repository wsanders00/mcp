# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

from unittest.mock import Mock

import pytest

from oracle.oci_iot_mcp_server.everyday import Everyday


@pytest.fixture
def everyday():
    app = Everyday(Mock(), "domain")
    reads = Mock(complete=True)
    reads.twins.return_value = [{"id": "t", "display_name": "Sensor", "digital_twin_model_id": "m"}]
    reads.models.return_value = [{"id": "m", "spec_uri": "dtmi:Sensor;1"}]
    reads.spec.return_value = {
        "@id": "dtmi:Sensor;1",
        "@type": "Interface",
        "@context": "dtmi:dtdl:context;2",
        "contents": [
            {"name": "temperature", "@type": "Telemetry", "schema": "double", "unit": "degreeCelsius"},
            {"name": "enabled", "@type": "Property", "schema": "boolean"},
            {"name": "password", "@type": "Property", "schema": "string"},
        ],
    }
    reads.content.return_value = {
        "temperature": {"value": 23.5, "observedAt": "2026-12-16T10:00:00Z"},
        "enabled": True,
        "_metadata": {"enabled": {"timeObserved": "2026-12-16T10:01:00Z"}},
        "password": "SECRET",
        "unmodeled": 91,
    }
    app.reads = reads
    return app


def test_project_readings(everyday):
    result = everyday.readings(twin_id="t")
    assert result["coverage"] == "complete"
    assert [r["value"] for r in result["items"]] == [23.5, True]
    assert result["items"][0]["unit"] == "degreeCelsius"
    assert result["items"][1]["observed_at"] == "2026-12-16T10:01:00Z"
    assert "SECRET" not in str(result) and "unmodeled" not in str(result)
    everyday.reads.content.assert_called_once_with("t")


@pytest.mark.parametrize(
    "rows,complete", [([], True), ([{"id": "t"}, {"id": "u"}], True), ([{"id": "t"}], False)]
)
def test_no_content_without_unique_complete_scope(everyday, rows, complete):
    everyday.reads.twins.return_value = rows
    everyday.reads.complete = complete
    assert everyday.readings(twin_name="Sensor")["coverage"] == "partial"
    everyday.reads.content.assert_not_called()


def test_missing_model_blocks_content(everyday):
    everyday.reads.models.return_value = []
    assert "missing_model" in everyday.readings(twin_id="t")["gaps"]
    everyday.reads.content.assert_not_called()


def test_invalid_values_and_time(everyday):
    everyday.reads.content.return_value = {
        "temperature": float("nan"),
        "enabled": {"value": True, "observedAt": "SECRET"},
    }
    result = everyday.readings(twin_id="t")
    assert result["count"] == 2
    assert result["items"][1]["observed_at"] is None
    assert set(result["gaps"]) == {"missing_or_invalid_reading", "invalid_timestamp"}


def test_inventory_bounded_ambiguous(everyday):
    everyday.reads.adapters.return_value = [
        {"id": str(i), "display_name": "same", "password": "SECRET"} for i in range(41)
    ]
    result = everyday.inventory("adapters", name="same")
    assert result["truncated"] and result["ambiguous"] and result["count"] == 40
    assert result["narrowing"] and "SECRET" not in str(result)


def test_relationships_only_verified_endpoints(everyday):
    everyday.reads.all_relationships.return_value = [
        {"id": "r", "source_digital_twin_instance_id": "t", "target_digital_twin_instance_id": "FOREIGN"}
    ]
    result = everyday.inventory("relationships")
    assert result["items"] == []
    assert "FOREIGN" not in str(result)


def test_diagnostics_does_not_read_payload_or_reveal_gateway(everyday):
    everyday.reads.twins.return_value[0]["gateways"] = ["FOREIGN"]
    result = everyday.diagnostics(twin_id="t")
    assert result["items"][0]["gateway_status"] == "unverified"
    assert result["items"][0]["forwarding_status"] == "unknown"
    assert "FOREIGN" not in str(result)
    everyday.reads.content.assert_not_called()


def test_selector_and_kind_validation(everyday):
    assert everyday.inventory("commands")["gaps"] == ["invalid_kind"]
    assert everyday.readings()["count"] == 0
    everyday.reads.twins.assert_not_called()


def test_identity_mismatch_blocks_content(everyday):
    everyday.reads.twins.return_value[0]["digital_twin_model_spec_uri"] = "dtmi:Other;1"
    assert "model_identity_mismatch" in everyday.readings(twin_id="t")["gaps"]
    everyday.reads.content.assert_not_called()


def test_object_schema_and_huge_integer(everyday):
    everyday.reads.spec.return_value["contents"][0]["schema"] = {
        "@type": "Object",
        "fields": [{"name": "value", "schema": "double"}, {"name": "observedAt", "schema": "dateTime"}],
    }
    assert everyday.readings(twin_id="t")["items"][0]["value"] == 23.5
    everyday.reads.content.return_value["temperature"] = 10**1000
    result = everyday.readings(twin_id="t")
    assert result["items"][0]["status"] == "missing_or_invalid"


def test_gateway_absence_is_unknown(everyday):
    assert everyday.diagnostics(twin_id="t")["items"][0]["gateway_status"] == "unknown"


def test_inventory_model_conflict_is_not_reported_as_resolved(everyday):
    everyday.reads.twins.return_value[0]["digital_twin_model_spec_uri"] = "dtmi:Other;1"
    result = everyday.inventory("twins")
    assert result["coverage"] == "partial"
    assert result["items"][0]["model"] is None and "model_identity_mismatch" in result["gaps"]


def test_gateway_projection_limit_is_visible(everyday):
    gateways = [{"id": f"g{i}"} for i in range(41)]
    twin = dict(everyday.reads.twins.return_value[0], gateways=[g["id"] for g in gateways])
    everyday.reads.twins.side_effect = [[twin], gateways]
    result = everyday.diagnostics(twin_id="t")
    assert result["coverage"] == "partial" and result["truncated"]
    assert "gateway_limit" in result["gaps"] and result["items"][0]["gateway_status"] == "partial"
    assert len(result["items"][0]["gateways"]) == 40


def test_unknown_model_does_not_trigger_a_content_read(everyday):
    everyday.reads.spec.return_value = None
    result = everyday.readings(twin_id="t")
    assert result["coverage"] == "partial" and "missing_definition" in result["gaps"]
    everyday.reads.content.assert_not_called()


def test_no_content_for_unprojectable_capabilities(everyday):
    everyday.reads.spec.return_value["contents"] = [
        {"name": "label", "@type": "Property", "schema": "string"}
    ]
    result = everyday.readings(twin_name="Sensor")
    everyday.reads.content.assert_not_called()
    assert result["gaps"] == ["no_supported_measurements"]


def test_empty_content_is_distinct_from_an_unavailable_read(everyday):
    everyday.reads.content.return_value = {}
    result = everyday.readings(twin_name="Sensor")
    assert result["count"] == 0 and result["gaps"] == ["empty_content"]
    assert result["model"]["id"] == "m" and result["twin"]["id"] == "t"


def test_zero_and_false_missing_timestamp(everyday):
    everyday.reads.content.return_value = {
        "temperature": 0,
        "enabled": False,
        "_metadata": {"enabled": {"timeObserved": "2026-12-01T10:00:00Z"}},
    }
    result = everyday.readings(twin_id="t")
    first, second = result["items"]
    assert type(first["value"]) is int and first["value"] == 0 and first["observed_at"] is None
    assert second["value"] is False and second["observed_at"] == "2026-12-01T10:00:00Z"
    assert result["gaps"] == ["missing_timestamp"]
