"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Build bounded evidence graphs from domain-scoped OCI control-plane records."""

from collections import deque
import hashlib
import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, Field

from . import discovery_timing as timing
from .discovery_dtdl import describe_model, valid_dtmi
from .discovery_reads import DiscoveryReads

Direction = Literal["in", "out", "both"]
MAX_NODES = 40
MAX_EDGES = 60
_PATH = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}")


def valid_identifier(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def safe_label(value):
    """Expose names as bounded data, excluding formatting and control characters."""
    if not isinstance(value, str) or not 0 < len(value) <= 255:
        return None
    if any(unicodedata.category(c).startswith("C") for c in value):
        return None
    return value.replace("<", "‹").replace(">", "›")


class Coverage(BaseModel):
    search: Literal["complete", "partial", "failed"] = "complete"
    definitions: Literal["complete", "partial", "not_requested"] = "not_requested"
    reasons: list[str] = Field(default_factory=list)
    sdk_calls: int = 0


class DiscoveryResult(BaseModel):
    """Coverage is relative to the selected domain, direction and requested depth."""

    scope: str
    direction: Direction
    depth: int
    status: Literal["ok", "ambiguous", "not_found", "partial", "unavailable"] = "ok"
    root: str | None = None
    candidates: list[dict] = Field(default_factory=list)
    nodes: list[dict] = Field(default_factory=list)
    edges: list[dict] = Field(default_factory=list)
    models: list[dict] = Field(default_factory=list)
    coverage: Coverage = Field(default_factory=Coverage)
    next_action: str | None = None


class DiscoveryGraph:
    """One invocation owns all selection state, evidence and caches."""

    def __init__(self, client, domain, direction, depth, cancel=None):
        self.result = DiscoveryResult(
            scope="active-domain-" + hashlib.sha256(domain.encode()).hexdigest()[:12],
            direction=direction,
            depth=depth,
        )
        self.reads = DiscoveryReads(client, domain, self._problem, cancel=cancel)
        self._semantic = False
        self._model_rows = {}
        self._specs = {}
        self._facts = {}
        self._incomplete = set()
        self._node_index = {}
        self._edges = set()
        self._twins = {}

    def _problem(self, reason):
        coverage = self.result.coverage
        if self._semantic:
            coverage.definitions = "partial"
        else:
            coverage.search = "partial"
        if reason not in coverage.reasons:
            coverage.reasons.append(reason)

    def _choose(self, rows, *, model=False):
        if not self.reads.complete:
            self.result.status = "partial"
            return None
        if not rows:
            self.result.status = "not_found"
            return None
        if len(rows) > 1:
            self.result.status = "ambiguous"
            self.result.next_action = "Ask which exact reference to use. Do not guess."
            for item in rows[:10]:
                ref = item.get("spec_uri") if model else item.get("id")
                if valid_dtmi(ref) if model else valid_identifier(ref):
                    self.result.candidates.append({"ref": ref, "label": safe_label(item.get("display_name"))})
            if len(rows) > 10:
                self._problem("candidate_limit")
            return None
        return rows[0]

    def _find_model(self, dtmi):
        if dtmi not in self._model_rows:
            rows = self.reads.models(dtmi=dtmi)
            self._model_rows[dtmi] = rows[0] if self.reads.complete and len(rows) == 1 else None
        return self._model_rows[dtmi]

    def _load_spec(self, dtmi):
        if dtmi not in self._specs:
            row = self._find_model(dtmi)
            self._specs[dtmi] = self.reads.spec(row["id"]) if row else None
        return self._specs[dtmi]

    def _describe(self, dtmi):
        if dtmi not in self._facts:
            prior = self._semantic
            self._semantic = True
            if self.result.coverage.definitions == "not_requested":
                self.result.coverage.definitions = "complete"

            def issue(reason):
                self._incomplete.add(dtmi)
                if reason == "missing_definition" and any(
                    r in self.result.coverage.reasons
                    for r in ("deadline", "operation_limit", "spec_limit", "rate_limited", "cancelled")
                ):
                    reason = "definition_unavailable"
                self._problem(reason)

            facts = describe_model(dtmi, self._load_spec, issue)
            facts["coverage"] = "partial" if dtmi in self._incomplete else "complete"
            self._facts[dtmi] = facts
            self._semantic = prior
        return self._facts[dtmi]

    def _model_for_twin(self, twin):
        self._semantic = True
        model_id = twin.get("digital_twin_model_id")
        uri = twin.get("digital_twin_model_spec_uri")
        if model_id is not None and not valid_identifier(model_id):
            self._problem("invalid_model_reference")
            return None
        if uri is None and model_id:
            rows = self.reads.models(id=model_id)
            if self.reads.complete and len(rows) == 1:
                uri = rows[0].get("spec_uri")
        if not valid_dtmi(uri):
            self._problem("missing_model_reference")
            return None
        row = self._find_model(uri)
        if row is None or (model_id and model_id != row["id"]):
            self._problem("unresolved_model_identity")
            return None
        self._describe(uri)
        return uri

    def _node(self, twin):
        identifier = twin["id"]
        if not valid_identifier(identifier):
            self._problem("invalid_identifier")
            return None
        if identifier not in self._node_index:
            if len(self.result.nodes) >= MAX_NODES:
                self._problem("node_limit")
                return None
            self._twins[identifier] = twin
            node = {"id": identifier, "label": safe_label(twin.get("display_name")), "model": None}
            self._node_index[identifier] = node
            self.result.nodes.append(node)
        return self._node_index[identifier]

    def _verify(self, source, target, path):
        src, dst = source["model"], target["model"]
        if not src or src not in self._facts or src in self._incomplete:
            return "unknown"
        declaration = next((r for r in self._facts[src]["relationships"] if r["path"] == path), None)
        if not declaration:
            return "undeclared"
        expected = declaration["target"]
        if not expected:
            return "unconstrained"
        if not dst or dst not in self._facts or dst in self._incomplete:
            return "unknown"
        if expected == dst or expected in self._facts[dst]["ancestors"]:
            return "compatible"
        return "target_mismatch"

    def _follow(self, current, row, direction):
        key, path = row["id"], row.get("content_path")
        src, dst = row.get("source_digital_twin_instance_id"), row.get("target_digital_twin_instance_id")
        if not all(valid_identifier(item) for item in (key, src, dst)):
            self._problem("invalid_endpoint")
            return None
        if not isinstance(path, str) or len(path) > 512 or not _PATH.fullmatch(path):
            self._problem("invalid_relationship_path")
            return None
        other = dst if direction == "out" else src
        if (src if direction == "out" else dst) != current:
            self._problem("endpoint_mismatch")
            return None
        if key in self._edges:
            return None
        if other not in self._node_index:
            if len(self._node_index) >= MAX_NODES:
                self._problem("node_limit")
                return None
            matches = self.reads.twins(id=other)
            if (
                not self.reads.complete
                or len(matches) != 1
                or matches[0].get("id") != other
                or not self._node(matches[0])
            ):
                self._problem("unverified_endpoint")
                return None
        check = "unknown"
        self.result.edges.append(
            {
                "id": key,
                "source": src,
                "target": dst,
                "path": path,
                "evidence": "configured",
                "declaration": check,
            }
        )
        self._edges.add(key)
        timing.mark_edge(self.result.edges[-1])
        return other

    def trace(self, *, twin_name=None, twin_id=None):
        root = self._choose(self.reads.twins(name=twin_name, id=twin_id))
        if root and self._node(root):
            self.result.root = root["id"]
            self._walk(root["id"], self._twin_steps)
            self._prune()
            self._semantic = True
            self.result.coverage.definitions = "complete"
            for node in self.result.nodes:
                node["model"] = self._model_for_twin(self._twins[node["id"]])
            for edge in self.result.edges:
                edge["declaration"] = self._verify(
                    self._node_index[edge["source"]], self._node_index[edge["target"]], edge["path"]
                )
            self._semantic = False
            self.result.models = list(self._facts.values())
        result = self._finish()
        timing.retained_edges(result.edges)
        return result

    def _prune(self):
        """Keep only undisputed paths reachable within the requested scope."""
        edges = [e for e in self.result.edges if e["id"] not in self.reads.disputed_edges]
        reached = {self.result.root}
        retained = set()
        frontier = {self.result.root}
        for _ in range(self.result.depth):
            following = set()
            for e in edges:
                src, dst = e["source"], e["target"]
                if (self.result.direction in ("out", "both") and src in frontier) or (
                    self.result.direction in ("in", "both") and dst in frontier
                ):
                    retained.add(e["id"])
                    following.update((src, dst))
            frontier = following - reached
            reached.update(following)
        self.result.edges = [e for e in edges if e["id"] in retained]
        self.result.nodes = [n for n in self.result.nodes if n["id"] in reached]
        self._node_index = {n["id"]: n for n in self.result.nodes}

    def _twin_steps(self, current, direction):
        confirmed = []

        def visit(row):
            if len(self._edges) >= MAX_EDGES:
                self._problem("edge_limit")
                return False
            if other := self._follow(current, row, direction):
                confirmed.append((row["id"], other))
            return True

        rows = self.reads.relationships(current, direction, visit=visit)
        valid = {row["id"] for row in rows}
        yield from (other for key, other in confirmed if key in valid)

    def _walk(self, root, steps):
        direction = self.result.direction
        directions = ("out", "in") if direction == "both" else (direction,)
        queue = deque([(root, 0)])
        seen = {root}
        while queue:
            current, level = queue.popleft()
            if level >= self.result.depth:
                continue
            for way in directions:
                for other in steps(current, way):
                    if other not in seen:
                        seen.add(other)
                        queue.append((other, level + 1))

    def _model_steps(self, current, direction):
        # Search inbound declarations only on explicit request. Never treat a
        # type hierarchy or a model declaration as a configured twin edge.
        sources = (current,) if direction == "out" else self._reverse_sources
        for src in sources:
            facts = self._describe(src)
            if src in self._incomplete:
                self._problem("incomplete_declarations")
            for rel in facts["relationships"]:
                dst = rel["target"]
                if not dst or (direction == "in" and dst != current):
                    continue
                key = (src, rel["path"], dst)
                if key in self._edges:
                    continue
                if len(self._edges) >= MAX_EDGES:
                    self._problem("edge_limit")
                    return
                other = dst if direction == "out" else src
                if other not in self._node_index:
                    if len(self._node_index) >= MAX_NODES:
                        self._problem("node_limit")
                        return
                    self._node_index[other] = self._describe(other)
                self.result.edges.append(
                    {
                        "source": src,
                        "target": dst,
                        "path": rel["path"],
                        "evidence": "declared",
                        "declared_by": rel["declared_by"],
                    }
                )
                self._edges.add(key)
                yield other

    def model(self, *, dtmi=None, model_name=None):
        row = self._choose(self.reads.models(dtmi=dtmi, name=model_name), model=True)
        if row:
            uri = row.get("spec_uri")
            if valid_dtmi(uri):
                self.result.root = uri
                self._model_rows[uri] = row
                self._node_index[uri] = self._describe(uri)
                if self.result.direction != "out":
                    self._reverse_sources = []
                    for item in self.reads.models():
                        ref = item.get("spec_uri")
                        if not valid_dtmi(ref):
                            self._problem("invalid_model_reference")
                            continue
                        if len(self._reverse_sources) >= 12:
                            self._problem("reverse_scan_limit")
                            break
                        self._reverse_sources.append(ref)
                self._walk(uri, self._model_steps)
                self.result.models = list(self._node_index.values())
            else:
                self._problem("invalid_model_reference")
        return self._finish()

    def _finish(self):
        result = self.result
        result.coverage.sdk_calls = self.reads.calls
        if self.reads.denied:
            result.root = None
            result.candidates.clear()
            result.nodes.clear()
            result.edges.clear()
            result.models.clear()
            result.status = "unavailable"
            result.coverage.search = "failed"
            result.coverage.definitions = "partial"
            result.coverage.reasons = ["access_denied"]
            result.next_action = "Restore access before requesting discovery."
            return result
        if result.coverage.reasons and result.status == "ok":
            result.status = "partial"
        if result.status == "partial":
            result.next_action = "Report gaps. Narrow the root, direction or depth. Do not infer absence."
        if "rate_limited" in result.coverage.reasons:
            result.next_action = "Wait before requesting a narrower search. Do not infer absence."
        # Enforce the serialized projection cap while keeping structural evidence.
        if len(json.dumps(result.model_dump()).encode()) > 65536:
            result.models.clear()
            result.coverage.definitions = "partial"
            if "result_limit" not in result.coverage.reasons:
                result.coverage.reasons.append("result_limit")
            result.status = "partial"
            result.next_action = "Request a smaller neighborhood or inspect one model."
            if len(json.dumps(result.model_dump()).encode()) > 65536:
                result.coverage.search = "partial"
                if result.root in self._twins:
                    # Drop whole paths, preserving closure and the first verified link.
                    while result.edges and len(json.dumps(result.model_dump()).encode()) > 65536:
                        result.edges.pop()
                        self._prune()
                else:
                    result.nodes.clear()
                    result.edges.clear()
        return result
