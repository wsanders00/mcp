"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Bounded, data-only DTDL projection; never resolves contexts or remote URLs."""

import json
import re
from collections.abc import Callable

_DTMI = re.compile(
    r"dtmi:(?:[A-Za-z][A-Za-z0-9_]*:)*[A-Za-z][A-Za-z0-9_]*;[1-9][0-9]{0,8}(?:\.[1-9][0-9]{0,8})?"
)
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_CONTEXTS = {
    "dtmi:dtdl:context;2",
    "dtmi:dtdl:context;3",
    "dtmi:dtdl:extension:quantitativeTypes;1",
    "dtmi:dtdl:extension:historization;1",
    "dtmi:com:oracle:dtdl:extension:validation;1",
}
_PRIMITIVES = {
    "boolean",
    "date",
    "dateTime",
    "double",
    "duration",
    "float",
    "integer",
    "long",
    "string",
    "time",
}


def valid_dtmi(value: object) -> bool:
    """Accept an exact, versioned DTDL identifier, never a resolvable URL."""
    return isinstance(value, str) and len(value) <= 256 and _DTMI.fullmatch(value) is not None


def describe_model(dtmi: str, load_spec: Callable[[str], dict | None], issue: Callable[[str], None]) -> dict:
    """Project declared facts with bounded recursion and static diagnostics.

    ``load_spec`` is the caller's scoped lookup. No data supplied by a model is
    used as an instruction or dereferenced by this module. Missing facts remain
    null; a reason callback marks incomplete semantics in the caller's envelope.
    """
    result = {
        "dtmi": dtmi if valid_dtmi(dtmi) else None,
        "ancestors": [],
        "capabilities": [],
        "relationships": [],
        "components": [],
    }
    cache: dict[str, dict | None] = {}
    declarations: dict[str, tuple[str, dict]] = {}
    blocked: set[str] = set()
    steps = 0
    admission_steps = 0

    def bounded(value, depth=0, seen=None):
        nonlocal admission_steps
        admission_steps += 1
        if admission_steps > 8192 or depth > 16:
            return False
        if value is None or type(value) in (str, int, float, bool):
            return not isinstance(value, str) or len(value) <= 8192
        if not isinstance(value, (dict, list)) or len(value) > 128:
            return False
        seen = set() if seen is None else seen
        if id(value) in seen:
            return False
        if isinstance(value, dict) and any(not isinstance(k, str) or len(k) > 256 for k in value):
            return False
        seen.add(id(value))
        children = value.values() if isinstance(value, dict) else value
        ok = all(bounded(v, depth + 1, seen) for v in children)
        seen.remove(id(value))
        return ok

    def admit(spec):
        nonlocal admission_steps
        admission_steps = 0
        if not isinstance(spec, dict) or not bounded(spec):
            issue("invalid_spec")
            return False
        try:
            if len(json.dumps(spec, allow_nan=False).encode()) > 65536:
                issue("spec_size_limit")
                return False
        except (ValueError, TypeError, OverflowError):
            issue("invalid_spec")
            return False
        contexts = spec.get("@context", [])
        contexts = contexts if isinstance(contexts, list) else [contexts]
        if not any(
            c in ("dtmi:dtdl:context;2", "dtmi:dtdl:context;3") for c in contexts if isinstance(c, str)
        ) or any(not isinstance(c, str) or c not in _CONTEXTS for c in contexts):
            issue("unsupported_context")
            return False
        return True

    def types(value):
        values = value if isinstance(value, list) else [value]
        if not values or any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in values):
            issue("unsupported_type")
            return []
        return sorted(set(values))

    def schema(value, depth=0):
        if depth > 8:
            issue("schema_depth_limit")
            return None
        if isinstance(value, str):
            if value in _PRIMITIVES or valid_dtmi(value):
                return value
        elif isinstance(value, dict):
            kind = value.get("@type")
            if kind == "Array":
                return {"@type": kind, "elementSchema": schema(value.get("elementSchema"), depth + 1)}
            if kind == "Object":
                fields = value.get("fields")
                if isinstance(fields, list):
                    out = []
                    for field in fields:
                        if (
                            isinstance(field, dict)
                            and isinstance(field.get("name"), str)
                            and _NAME.fullmatch(field["name"])
                        ):
                            out.append(
                                {"name": field["name"], "schema": schema(field.get("schema"), depth + 1)}
                            )
                        else:
                            issue("invalid_schema_field")
                    return {"@type": kind, "fields": out}
            if kind == "Enum" and value.get("valueSchema") in ("integer", "string"):
                return {"@type": kind, "valueSchema": value["valueSchema"]}
            if kind == "Map":
                out = {"@type": kind}
                for key in ("mapKey", "mapValue"):
                    part = value.get(key)
                    if (
                        isinstance(part, dict)
                        and isinstance(part.get("name"), str)
                        and _NAME.fullmatch(part["name"])
                    ):
                        out[key] = {"name": part["name"], "schema": schema(part.get("schema"), depth + 1)}
                    else:
                        issue("invalid_schema_field")
                return out
        issue("unsupported_schema")
        return None

    def capability(content, path, owner):
        ts = types(content.get("@type"))
        unit = content.get("unit")
        if unit is not None and (not isinstance(unit, str) or not _NAME.fullmatch(unit)):
            issue("unsupported_unit")
            unit = None
        return {
            "path": path,
            "kind": "Telemetry" if "Telemetry" in ts else "Property",
            "schema": schema(content.get("schema")),
            "unit": unit,
            "types": ts,
            "declared_by": owner,
        }

    def register(bucket, fact):
        path = fact["path"]
        if any(path == item or path.startswith(item + ".") for item in blocked):
            return False
        old = declarations.get(path)
        if old:
            if old != (bucket, fact):
                issue("conflicting_declaration")
                blocked.add(path)
                for records in (result["capabilities"], result["relationships"], result["components"]):
                    records[:] = [
                        r for r in records if r["path"] != path and not r["path"].startswith(path + ".")
                    ]
            return False
        declarations[path] = (bucket, fact)
        result[bucket].append(fact)
        return True

    def resolve(identity):
        if identity not in cache:
            if len(cache) >= 12:
                issue("spec_limit")
                return None
            spec = load_spec(identity)
            cache[identity] = None
            if spec is None:
                issue("missing_definition")
            elif admit(spec):
                if spec.get("@id") != identity:
                    issue("identity_mismatch")
                else:
                    cache[identity] = spec
        return cache[identity]

    def walk(value, prefix, stack, ancestor=False):
        nonlocal steps
        steps += 1
        if steps > 128 or len(stack) >= 12:
            issue("resolution_limit")
            return
        if isinstance(value, str):
            if not valid_dtmi(value):
                issue("invalid_reference")
                return
            spec = resolve(value)
        elif isinstance(value, dict):
            if "@context" in value and not admit(value):
                return
            spec = value
        else:
            issue("unsupported_interface")
            return
        if spec is None:
            return
        owner = spec.get("@id")
        if not valid_dtmi(owner) or "Interface" not in types(spec.get("@type")):
            issue("unsupported_interface")
            return
        if owner in stack:
            issue("definition_cycle")
            return
        if ancestor and not prefix and owner not in result["ancestors"]:
            result["ancestors"].append(owner)
        parents = spec.get("extends", [])
        parents = parents if isinstance(parents, list) else [parents]
        for parent in parents:
            walk(parent, prefix, stack + (owner,), True)
        contents = spec.get("contents", [])
        contents = contents if isinstance(contents, list) else [contents]
        for content in contents:
            if not isinstance(content, dict):
                issue("invalid_content")
                continue
            name = content.get("name")
            if not isinstance(name, str) or not _NAME.fullmatch(name):
                issue("invalid_name")
                continue
            path = f"{prefix}.{name}" if prefix else name
            ts = types(content.get("@type"))
            kinds = set(ts) & {"Telemetry", "Property", "Component", "Relationship"}
            if len(kinds) != 1:
                issue("unsupported_content")
                continue
            kind = next(iter(kinds))
            if kind in ("Property", "Telemetry"):
                register("capabilities", capability(content, path, owner))
            elif kind == "Component":
                child = content.get("schema")
                target = child.get("@id") if isinstance(child, dict) else child
                if register(
                    "components",
                    {"path": path, "dtmi": target if valid_dtmi(target) else None, "declared_by": owner},
                ):
                    walk(child, path, stack + (owner,))
            else:
                target = content.get("target")
                if target is not None and not valid_dtmi(target):
                    issue("invalid_target")
                    target = None
                fact = {"path": path, "target": target, "declared_by": owner, "properties": []}
                for key in ("minMultiplicity", "maxMultiplicity"):
                    if key in content:
                        number = content[key]
                        if type(number) is int and 0 <= number <= 2147483647:
                            fact[key] = number
                        else:
                            issue("invalid_multiplicity")
                if fact.get("minMultiplicity", 0) > fact.get("maxMultiplicity", 2147483647):
                    issue("invalid_multiplicity")
                    fact.pop("minMultiplicity", None)
                    fact.pop("maxMultiplicity", None)
                props = content.get("properties", [])
                props = props if isinstance(props, list) else [props]
                for prop in props:
                    if (
                        isinstance(prop, dict)
                        and isinstance(prop.get("name"), str)
                        and _NAME.fullmatch(prop["name"])
                        and "Property" in types(prop.get("@type"))
                    ):
                        fact["properties"].append(capability(prop, f"{path}.{prop['name']}", owner))
                    else:
                        issue("invalid_relationship_property")
                register("relationships", fact)

    if not valid_dtmi(dtmi):
        issue("invalid_dtmi")
        return result
    walk(dtmi, "", ())
    return result
