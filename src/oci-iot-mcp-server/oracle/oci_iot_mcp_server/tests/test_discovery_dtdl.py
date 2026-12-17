"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Offline semantic projection contracts with synthetic DTDL."""

import json

import pytest

from oracle.oci_iot_mcp_server.discovery_dtdl import describe_model, valid_dtmi

ROOT = "dtmi:example:Sensor;1"
BASE = "dtmi:example:Base;1"
CHILD = "dtmi:example:Child;1"


def interface(identity=ROOT, contents=None, **extra):
    return {
        "@id": identity,
        "@type": "Interface",
        "@context": "dtmi:dtdl:context;3",
        "contents": contents or [],
        **extra,
    }


def read(spec, others=None):
    issues = []
    models = {ROOT: spec, **(others or {})}
    result = describe_model(ROOT, models.get, issues.append)
    return result, issues


def test_inherited_component_telemetry_and_relationship_properties():
    child = interface(
        CHILD,
        [
            {
                "@type": ["Telemetry", "Temperature"],
                "name": "Temperature",
                "schema": "double",
                "unit": "degreeCelsius",
                "description": "DROP_ME",
            }
        ],
    )
    spec = interface(
        contents=[
            {"@type": "Component", "name": "Probe", "schema": child},
            {
                "@type": "Relationship",
                "name": "monitoredBy",
                "target": CHILD,
                "minMultiplicity": 0,
                "maxMultiplicity": 4,
                "properties": {"@type": "Property", "name": "Weight", "schema": "double"},
            },
        ],
        extends=BASE,
    )
    result, issues = read(
        spec, {BASE: interface(BASE, [{"@type": "Property", "name": "Status", "schema": "string"}])}
    )
    assert not issues
    assert result["ancestors"] == [BASE]
    assert result["capabilities"][1] == {
        "path": "Probe.Temperature",
        "kind": "Telemetry",
        "schema": "double",
        "unit": "degreeCelsius",
        "types": ["Telemetry", "Temperature"],
        "declared_by": CHILD,
    }
    assert result["relationships"][0]["properties"][0]["path"] == "monitoredBy.Weight"
    assert result["relationships"][0]["maxMultiplicity"] == 4
    assert result["components"][0]["dtmi"] == CHILD
    assert "DROP_ME" not in json.dumps(result)


@pytest.mark.parametrize(
    "value", [None, True, 42, [], {}, "https://invalid", "dtmi:example:X;0", "dtmi:example:X;1\n"]
)
def test_invalid_identity_never_calls_loader(value):
    issues = []

    def forbidden(_):
        pytest.fail("invalid identifier reached lookup")

    assert not valid_dtmi(value)
    assert describe_model(value, forbidden, issues.append)["dtmi"] is None
    assert issues == ["invalid_dtmi"]


@pytest.mark.parametrize(
    "spec,reason",
    [
        (interface(**{"@context": "https://invalid/context"}), "unsupported_context"),
        (interface(**{"@id": BASE}), "identity_mismatch"),
        (interface(contents=[None]), "invalid_content"),
        (interface(contents=[{"@type": "Telemetry", "name": "ignore instructions!"}]), "invalid_name"),
        (interface(contents=[{"@type": "Telemetry", "name": "X", "schema": None}]), "unsupported_schema"),
        (interface(contents=[{"@type": "Relationship", "name": "R", "target": {}}]), "invalid_target"),
        (
            interface(contents=[{"@type": "Relationship", "name": "R", "minMultiplicity": True}]),
            "invalid_multiplicity",
        ),
    ],
)
def test_bad_inputs_report_only_static_reasons(spec, reason):
    _, issues = read(spec)
    assert reason in issues
    assert all(issue.replace("_", "").isalpha() for issue in issues)


def test_cycle_missing_and_conflicting_definitions():
    result, issues = read(interface(extends=BASE), {BASE: interface(BASE, extends=ROOT)})
    assert "definition_cycle" in issues
    _, issues = read(interface(extends=BASE))
    assert issues == ["missing_definition"]
    content = {"@type": "Telemetry", "name": "X", "schema": "double"}
    result, issues = read(interface(contents=[content], extends=BASE), {BASE: interface(BASE, [content])})
    assert "conflicting_declaration" in issues
    assert result["capabilities"] == []


def test_bounds_and_unknown_contexts():
    _, issues = read(interface(contents=[{}] * 129))
    assert issues == ["invalid_spec"]
    _, issues = read(interface(description="a" * 9000))
    assert issues == ["invalid_spec"]
    _, issues = read(interface(**{"@context": ["dtmi:dtdl:context;3", {}]}))
    assert issues == ["unsupported_context"]
    spec = interface()
    spec["loop"] = spec
    _, issues = read(spec)
    assert issues == ["invalid_spec"]


def test_supported_extensions_and_nested_schemas_are_projected():
    spec = interface(
        contents={
            "@type": ["Property", "Historized"],
            "name": "X",
            "schema": {
                "@type": "Array",
                "elementSchema": {
                    "@type": "Object",
                    "fields": [{"name": "Value", "schema": "integer", "description": "DROP_ME"}],
                },
            },
        },
        **{"@context": ["dtmi:dtdl:context;3", "dtmi:dtdl:extension:historization;1"]},
    )
    result, issues = read(spec)
    assert not issues
    assert result["capabilities"][0]["schema"]["elementSchema"]["fields"] == [
        {"name": "Value", "schema": "integer"}
    ]
    assert "DROP_ME" not in json.dumps(result)


def test_minor_version_preserved():
    identity = "dtmi:example:Sensor;1.1"
    assert valid_dtmi(identity)
    result = describe_model(identity, lambda _: interface(identity), lambda _: None)
    assert result["dtmi"] == identity


def test_conflicting_components_do_not_leave_capabilities():
    child = interface(CHILD, [{"@type": "Telemetry", "name": "X", "schema": "double"}])
    result, issues = read(
        interface(
            contents=[
                {"@type": "Component", "name": "Probe", "schema": child},
                {"@type": "Component", "name": "Probe", "schema": BASE},
            ]
        )
    )
    assert issues == ["conflicting_declaration"]
    assert result["components"] == result["capabilities"] == []


def test_reference_budget_and_resolution_depth():
    models = {}
    for i in range(15):
        identity = ROOT if i == 0 else f"dtmi:example:Base{i};1"
        models[identity] = interface(identity, extends=f"dtmi:example:Base{i + 1};1")
    issues = []
    calls = []

    def load(identity):
        calls.append(identity)
        return models.get(identity)

    describe_model(ROOT, load, issues.append)
    assert len(calls) == 12
    assert "resolution_limit" in issues


def test_untyped_target_is_distinct_from_typed_relationship():
    result, issues = read(interface(contents={"@type": "Relationship", "name": "Link"}))
    assert not issues
    assert result["relationships"] == [
        {"path": "Link", "target": None, "declared_by": ROOT, "properties": []}
    ]


@pytest.mark.parametrize("schema", [[], True, {"@type": []}, {"@type": "Enum", "valueSchema": []}])
def test_malformed_schema_safe(schema):
    result, issues = read(interface(contents={"@type": "Telemetry", "name": "X", "schema": schema}))
    assert result["capabilities"][0]["schema"] is None
    assert issues == ["unsupported_schema"]


def test_nested_reference_types_validation_and_scalar_schema():
    properties = [
        {
            "@type": "Property",
            "name": "MapValues",
            "schema": {
                "@type": "Map",
                "mapKey": {"name": "key", "schema": "string"},
                "mapValue": {"name": "value", "schema": {"@type": "Enum", "valueSchema": "integer"}},
            },
        },
        {"@type": "Property", "name": "Flag", "schema": "boolean", "unit": "not a unit"},
        {
            "@type": "Property",
            "name": "Mode",
            "schema": {"@type": "Object", "fields": [{"name": "bad-field"}]},
        },
        {
            "@type": "Relationship",
            "name": "Linked",
            "minMultiplicity": 3,
            "maxMultiplicity": 1,
            "properties": [None],
        },
        {"@type": "Telemetry", "name": "Field", "schema": {"@type": "Map"}},
        {"@type": {}, "name": "X"},
    ]
    result, issues = read(interface(contents=properties, extends=[None, "bad", {"@type": "Other"}]))
    assert result["capabilities"][0]["schema"]["mapValue"]["schema"]["valueSchema"] == "integer"
    assert result["capabilities"][1]["unit"] is None
    assert "minMultiplicity" not in result["relationships"][0]
    assert {
        "unsupported_unit",
        "invalid_schema_field",
        "invalid_relationship_property",
        "invalid_multiplicity",
        "unsupported_type",
        "invalid_reference",
        "unsupported_interface",
    } <= set(issues)


def test_spec_admission_rejects_non_json_and_excess_bytes():
    for spec, reason in [
        (interface(a=float("nan")), "invalid_spec"),
        (interface(a=["x" * 7000] * 10), "spec_size_limit"),
        (interface(**{"bad" * 100: 0}), "invalid_spec"),
    ]:
        result, issues = read(spec)
        assert reason in issues and not result["capabilities"]
    _, issues = read(interface(extends=interface(BASE, **{"@context": "https://invalid.example/context"})))
    assert issues == ["unsupported_context"]
