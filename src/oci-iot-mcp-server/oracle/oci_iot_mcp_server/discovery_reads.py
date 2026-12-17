# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

"""Request-local, bounded SDK boundary for domain discovery."""

import json
import re
import time
from collections.abc import Callable, Mapping

from oci.exceptions import ServiceError
from oci.retry import NoneRetryStrategy

_FIELDS = (
    "id",
    "iot_domain_id",
    "lifecycle_state",
    "display_name",
    "spec_uri",
    "digital_twin_model_id",
    "digital_twin_model_spec_uri",
    "connectivity_type",
    "digital_twin_adapter_id",
    "source_digital_twin_instance_id",
    "target_digital_twin_instance_id",
    "content_path",
)


def _field(value, key):
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


class DiscoveryReads:
    """Bounded reads with no scope expansion or retries within a tool call."""

    def __init__(self, client, domain: str, issue: Callable[[str], None], *, cancel=None):
        self._client = client
        self._domain = domain
        self.complete = True
        self._report = issue
        self._cancel = cancel
        self._issue = self._mark_partial
        self._started = time.monotonic()
        self.calls = 0
        self._specs = 0
        self._models = {}
        self._verified_twin = None
        self._blocked = set()
        self._rows = 0
        self._halted = None

    def _mark_partial(self, reason):
        self.complete = False
        self._report(reason)

    def _call(self, operation, **kwargs):
        if self._halted:
            self._issue(self._halted)
            return None
        if self._cancel is not None and self._cancel.is_set():
            self._issue("cancelled")
            return None
        if self.calls >= 32:
            self._issue("operation_limit")
            return None
        if time.monotonic() - self._started >= 15:
            self._issue("deadline")
            return None
        self.calls += 1
        try:
            # Explicit dispatch prevents caller-controlled SDK method names.
            methods = {
                "models": "list_digital_twin_models",
                "twins": "list_digital_twin_instances",
                "relationships": "list_digital_twin_relationships",
                "spec": "get_digital_twin_model_spec",
                "adapters": "list_digital_twin_adapters",
                "content": "get_digital_twin_instance_content",
            }
            return getattr(self._client, methods[operation])(retry_strategy=NoneRetryStrategy(), **kwargs)
        except ServiceError as error:
            if error.status == 429:
                self._halted = "rate_limited"
            elif error.status in (401, 403):
                self._halted = "access_denied"
            self._issue(self._halted or "read_failed")
            return None
        except Exception:
            self._issue("read_failed")
            return None

    def _list(self, operation, filters, *, preview=False):
        self.complete = True
        if any(not isinstance(v, str) or not v or len(v) > 2048 for v in filters.values()):
            self._issue("invalid_selector")
            return []
        found, blocked, tokens = {}, set(), set()
        token = None
        while True:
            kwargs = dict(iot_domain_id=self._domain, lifecycle_state="ACTIVE", limit=40)
            kwargs.update(filters)
            if token:
                kwargs["page"] = token
            response = self._call(operation, **kwargs)
            if response is None:
                break
            data = _field(response, "data")
            items = data if isinstance(data, list) else _field(data, "items")
            if not isinstance(items, list):
                self._issue("invalid_page")
                break
            if len(items) > 40:
                self._issue("over_return")
                break
            for item in items:
                self._rows += 1
                if self._rows > 1280:
                    self._issue("row_limit")
                    return list(found.values())
                identifier = _field(item, "id")
                if not isinstance(identifier, str) or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", identifier
                ):
                    self._issue("invalid_record")
                    continue
                record = {key: _field(item, key) for key in _FIELDS if _field(item, key) is not None}
                if any(not isinstance(v, str) or len(v) > 2048 for v in record.values()):
                    self._issue("invalid_record")
                    blocked.add(identifier)
                    found.pop(identifier, None)
                    continue
                if operation == "twins" and (gateways := _field(item, "gateways")) is not None:
                    if (
                        not isinstance(gateways, list)
                        or len(gateways) > 128
                        or any(not isinstance(g, str) or len(g) > 255 for g in gateways)
                    ):
                        self._issue("invalid_gateways")
                    else:
                        record["gateways"] = gateways
                if (
                    filters.get("spec_uri_starts_with") is not None
                    and record.get("spec_uri") != filters["spec_uri_starts_with"]
                    and record.get("iot_domain_id") == self._domain
                    and record.get("lifecycle_state") == "ACTIVE"
                    and record.get("spec_uri", "").startswith(filters["spec_uri_starts_with"])
                ):
                    continue
                valid = (
                    record.get("iot_domain_id") == self._domain and record.get("lifecycle_state") == "ACTIVE"
                )
                for key, value in filters.items():
                    match_key = "spec_uri" if key == "spec_uri_starts_with" else key
                    valid = valid and record.get(match_key) == value
                if not valid:
                    self._issue("scope_or_filter_mismatch")
                    # A prefix sibling is expected, but cannot authorize a spec.
                    blocked.add(identifier)
                if identifier in found and found[identifier] != record:
                    self._issue("conflicting_record")
                    blocked.add(identifier)
                if valid and identifier not in blocked:
                    found[identifier] = record
                else:
                    found.pop(identifier, None)
            headers = _field(response, "headers")
            if not isinstance(headers, Mapping):
                self._issue("invalid_page")
                break
            token = next(
                (
                    value
                    for key, value in headers.items()
                    if isinstance(key, str) and key.lower() == "opc-next-page"
                ),
                None,
            )
            if token is None or token == "":
                break
            if not isinstance(token, str) or len(token) > 4096:
                self._issue("invalid_page")
                break
            if token in tokens:
                self._issue("repeated_page")
                break
            # A preview cannot return more than 40 rows. Identity checks and
            # graph traversal still follow every page up to their own budgets.
            if preview and len(found) >= 40:
                self._issue("output_limit")
                break
            tokens.add(token)
        if operation == "models":
            self._blocked.update(blocked)
            for identifier, record in found.items():
                if identifier in self._models and self._models[identifier] != record:
                    self._blocked.add(identifier)
                    self._issue("conflicting_record")
                else:
                    self._models[identifier] = record
            for identifier in self._blocked:
                self._models.pop(identifier, None)
                found.pop(identifier, None)
        return list(found.values())

    def models(self, *, dtmi=None, name=None, id=None, preview=False):
        filters = {
            k: v
            for k, v in [("spec_uri_starts_with", dtmi), ("display_name", name), ("id", id)]
            if v is not None
        }
        return self._list("models", filters, preview=preview)

    def twins(self, *, name=None, id=None, preview=False):
        filters = {k: v for k, v in [("display_name", name), ("id", id)] if v is not None}
        rows = self._list("twins", filters, preview=preview)
        self._verified_twin = (
            rows[0]["id"]
            if self.complete and len(rows) == 1 and (id is not None or name is not None)
            else None
        )
        return rows

    def adapters(self, *, name=None, preview=False):
        return self._list("adapters", {"display_name": name} if name is not None else {}, preview=preview)

    def all_relationships(self, *, name=None, preview=False):
        filters = {"display_name": name} if name is not None else {}
        return self._list("relationships", filters, preview=preview)

    def content(self, twin_id):
        if not self._verified_twin or self._verified_twin != twin_id:
            self._issue("unverified_twin")
            return None
        response = self._call("content", digital_twin_instance_id=twin_id, should_include_metadata=True)
        data = _field(response, "data")
        if response is not None and not isinstance(data, dict):
            self._issue("invalid_content")
        return data if isinstance(data, dict) else None

    def relationships(self, twin_id: str, direction: str):
        if direction not in ("in", "out"):
            self._issue("invalid_direction")
            return []
        key = "source_digital_twin_instance_id" if direction == "out" else "target_digital_twin_instance_id"
        return self._list("relationships", {key: twin_id})

    def spec(self, model_id: str):
        if model_id not in self._models or model_id in self._blocked:
            self._issue("unverified_model")
            return None
        if self._specs >= 12:
            self._issue("spec_limit")
            return None
        self._specs += 1
        response = self._call("spec", digital_twin_model_id=model_id)
        if response is None:
            return None
        data = _field(response, "data")
        try:
            if not isinstance(data, dict) or len(json.dumps(data)) > 65536:
                self._issue("invalid_spec")
                return None
        except (TypeError, ValueError, RecursionError):
            self._issue("invalid_spec")
            return None
        if data.get("@id") != self._models[model_id].get("spec_uri"):
            self._issue("spec_identity_mismatch")
            return None
        return data
