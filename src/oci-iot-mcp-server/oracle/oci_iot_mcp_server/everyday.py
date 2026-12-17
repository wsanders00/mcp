# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

"""Safe projections for everyday scoped, read-only operations."""

import json
import math
import re
from datetime import datetime

from oracle.oci_iot_mcp_server.discovery_dtdl import describe_model, valid_dtmi
from oracle.oci_iot_mcp_server.discovery_reads import DiscoveryReads
from oracle.oci_iot_mcp_server.discovery_graph import safe_label, valid_identifier


class Everyday:
    """Request-local business logic; all provider access uses the scoped reader."""

    def __init__(self, client, domain, cancel=None):
        self.gaps = []
        self.reads = DiscoveryReads(client, domain, self._issue, cancel=cancel)

    def _issue(self, reason):
        if reason not in self.gaps:
            self.gaps.append(reason)

    def _result(self, items, **extra):
        if "access_denied" in self.gaps or "binding_changed" in self.gaps:
            # Never return earlier rows, identities or ambiguity after losing authorization.
            return dict(
                items=[], count=0, coverage="partial", gaps=["access_denied"], truncated=False, narrowing=None
            )
        truncated = len(items) > 40 or "gateway_limit" in self.gaps or "output_limit" in self.gaps
        items = items[:40]
        while len(json.dumps(items, allow_nan=False).encode()) > 32768:
            items.pop()
            truncated = True
        if truncated:
            self._issue("output_limit")
        narrowing = "Use an exact name or twin ID." if truncated else None
        if "rate_limited" in self.gaps:
            narrowing = "Wait before requesting a narrower search. Do not infer absence."
        return dict(
            items=items[:40],
            count=min(len(items), 40),
            coverage="partial" if self.gaps else "complete",
            gaps=list(self.gaps),
            truncated=truncated,
            narrowing=narrowing,
            **extra,
        )

    @staticmethod
    def _identity(row):
        result = {}
        if valid_identifier(row.get("id")):
            result["id"] = row["id"]
        label = safe_label(row.get("display_name"))
        if label is not None:
            result["display_name"] = label
        if valid_dtmi(row.get("spec_uri")):
            result["spec_uri"] = row["spec_uri"]
        return result

    def inventory(self, kind, name=None):
        if kind not in ("twins", "models", "relationships", "adapters"):
            self._issue("invalid_kind")
            return self._result([])
        reader = self.reads.all_relationships if kind == "relationships" else getattr(self.reads, kind)
        rows = reader(name=name, preview=True)
        if not rows:
            return self._result([], ambiguous=False)
        items = []
        twins = None
        if kind == "relationships":
            twins = {r["id"]: r for r in self.reads.twins()}
        models = {r["id"]: r for r in self.reads.models()} if kind == "twins" else {}
        for row in rows:
            item = self._identity(row)
            if kind == "twins":
                model = models.get(row.get("digital_twin_model_id"))
                if model is None:
                    self._issue("missing_model")
                elif not self._matches_model(row, model):
                    model = None
                item["model"] = self._identity(model) if model else None
            if kind == "relationships":
                for key, label in (
                    ("source_digital_twin_instance_id", "source"),
                    ("target_digital_twin_instance_id", "target"),
                ):
                    endpoint = twins.get(row.get(key))
                    item[label] = self._identity(endpoint) if endpoint else None
                    if endpoint is None:
                        self._issue("unverified_endpoint")
                if item["source"] is None or item["target"] is None:
                    continue
                path = row.get("content_path")
                if (
                    isinstance(path, str)
                    and len(path) <= 255
                    and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*", path)
                ):
                    item["content_path"] = path
            items.append(item)
        return self._result(items, ambiguous=name is not None and len(items) > 1)

    def _twin(self, twin_name, twin_id):
        if (twin_name is None) == (twin_id is None):
            self._issue("one_twin_selector_required")
            return None
        rows = self.reads.twins(name=twin_name, id=twin_id)
        if not self.reads.complete or len(rows) != 1:
            self._issue("ambiguous_twin" if len(rows) > 1 else "unresolved_twin")
            return None
        return rows[0]

    def _model(self, twin):
        identifier = twin.get("digital_twin_model_id")
        if not identifier:
            self._issue("missing_model")
            return None
        rows = self.reads.models(id=identifier)
        if not self.reads.complete or len(rows) != 1:
            self._issue("missing_model")
            return None
        return rows[0] if self._matches_model(twin, rows[0]) else None

    def _matches_model(self, twin, model):
        if (
            model.get("id") != twin.get("digital_twin_model_id")
            or not valid_dtmi(model.get("spec_uri"))
            or (
                twin.get("digital_twin_model_spec_uri") is not None
                and twin["digital_twin_model_spec_uri"] != model.get("spec_uri")
            )
        ):
            self._issue("model_identity_mismatch")
            return False
        return True

    def readings(self, twin_name=None, twin_id=None):
        twin = self._twin(twin_name, twin_id)
        if twin is None:
            return self._result([])
        model = self._model(twin)
        if model is None:
            return self._result([], twin=self._identity(twin))

        def load(dtmi):
            if dtmi == model["spec_uri"]:
                return self.reads.spec(model["id"])
            rows = self.reads.models(dtmi=dtmi)
            if not self.reads.complete or len(rows) != 1 or rows[0].get("spec_uri") != dtmi:
                return None
            return self.reads.spec(rows[0]["id"])

        description = describe_model(model.get("spec_uri"), load, self._issue)
        if not description["capabilities"]:
            self._issue("no_modeled_readings")
            return self._result([], twin=self._identity(twin), model=self._identity(model))
        eligible = []
        for fact in description["capabilities"]:
            schema = fact["schema"]
            if isinstance(schema, dict) and schema.get("@type") == "Object":
                fields = {f["name"]: f["schema"] for f in schema.get("fields", [])}
                if len(fields) != len(schema.get("fields", [])):
                    self._issue("invalid_schema_field")
                    continue
                schema = fields.get("value") if fields.get("observedAt") == "dateTime" else None
            if schema in ("double", "float", "integer", "long", "boolean"):
                eligible.append((fact, schema))
        identity = dict(twin=self._identity(twin), model=self._identity(model))
        if not eligible:
            self._issue("no_supported_measurements")
            return self._result([], **identity)
        content = self.reads.content(twin["id"])
        if not isinstance(content, dict):
            if not self.gaps:
                self._issue("missing_content")
            return self._result([], **identity)
        if not content:
            self._issue("empty_content")
            return self._result([], **identity)
        items = []
        for fact, schema in eligible:
            path = fact["path"]
            value = self._path(content, path)
            observed = None
            if isinstance(value, dict):
                observed = value.get("observedAt")
                value = value.get("value")
            if observed is None:
                observed = self._path(content.get("_metadata"), path)
                observed = observed.get("timeObserved") if isinstance(observed, dict) else None
            valid = (
                type(value) is bool
                if schema == "boolean"
                else (
                    (type(value) is int and value.bit_length() <= 1024)
                    or (type(value) is float and math.isfinite(value))
                )
            )
            if schema in ("integer", "long"):
                valid = type(value) is int and value.bit_length() <= 1024
            if not valid:
                self._issue("missing_or_invalid_reading")
                items.append(
                    dict(
                        path=path,
                        value=None,
                        unit=fact["unit"],
                        observed_at=None,
                        declared_by=fact["declared_by"],
                        status="missing_or_invalid",
                    )
                )
                continue
            items.append(
                dict(
                    path=path,
                    value=value,
                    unit=fact["unit"],
                    observed_at=self._timestamp(observed),
                    declared_by=fact["declared_by"],
                )
            )
        return self._result(items, **identity)

    @staticmethod
    def _path(content, path):
        for part in path.split("."):
            if not isinstance(content, dict):
                return None
            content = content.get(part)
        return content

    def _timestamp(self, value):
        if value is None:
            self._issue("missing_timestamp")
            return None
        if isinstance(value, str) and len(value) <= 64:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    return value
            except ValueError:
                pass
        self._issue("invalid_timestamp")
        return None

    def diagnostics(self, twin_name=None, twin_id=None):
        twin = self._twin(twin_name, twin_id)
        if twin is None:
            return self._result([])
        model = self._model(twin)
        gateways = twin.get("gateways")
        verified = []
        status = "unknown"
        if gateways:
            scoped = {row["id"]: row for row in self.reads.twins()}
            if isinstance(gateways, list):
                verified = [self._identity(scoped[g]) for g in gateways if isinstance(g, str) and g in scoped]
            status = (
                "verified" if isinstance(gateways, list) and len(verified) == len(gateways) else "unverified"
            )
            if status == "unverified":
                self._issue("unverified_gateway")
            if len(verified) > 40:
                status = "partial"
                self._issue("gateway_limit")
        item = dict(
            model_status="resolved" if model else "missing",
            gateway_status=status,
            gateways=verified[:40],
            forwarding_status="unknown",
        )
        connectivity = twin.get("connectivity_type")
        if connectivity in ("DIRECT", "INDIRECT", "GATEWAY"):
            item["connectivity_type"] = connectivity
        return self._result([item], twin=self._identity(twin), model=self._identity(model) if model else None)
