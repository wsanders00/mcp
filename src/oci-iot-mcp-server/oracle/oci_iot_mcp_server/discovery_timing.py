# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at https://oss.oracle.com/licenses/upl/.

"""Request-local monotonic timing for restricted SDK reads. No arguments or provider data."""

import logging
import time
from contextvars import ContextVar

from .discovery_content import ReadStop

_active = ContextVar("discovery_call", default=None)
_log = logging.getLogger(__name__)


class Call:
    def __init__(self, mode, cancelled, stable):
        self.start = time.monotonic()
        self.mode = mode
        self.cancelled = cancelled
        self.stable = stable
        self.sdk = self.sends = 0
        self.first_edge = None
        self.verified = {}
        self.guards = 0.0
        self.outcome = "returned"
        self.operation = None

    def __enter__(self):
        self.token = _active.set(self)
        return self

    def __exit__(self, exc_type, exc, tb):
        _active.reset(self.token)
        if exc:
            self.outcome = exc.reason if isinstance(exc, ReadStop) else "stopped"
        if self.cancelled.is_set():
            self.outcome = "cancelled"
        if exc or self.cancelled.is_set():
            self.first_edge = None
        _log.debug(
            "Restricted tool mode=%s sdk=%d sends=%d first_edge_ms=%s guard_ms=%.3f elapsed_ms=%.3f outcome=%s",
            self.mode,
            self.sdk,
            self.sends,
            self.first_edge,
            self.guards * 1000,
            (time.monotonic() - self.start) * 1000,
            self.outcome,
        )

    def check(self):
        if self.cancelled.is_set():
            raise ReadStop("cancelled")
        start = time.monotonic()
        try:
            stable = self.stable()
        except Exception:
            stable = False
        self.guards += time.monotonic() - start
        if not stable:
            raise ReadStop("binding_changed")


def check():
    state = _active.get()
    if state:
        state.check()


def check_cancelled():
    state = _active.get()
    if state and state.cancelled.is_set():
        raise ReadStop("cancelled")


def mark_edge(edge):
    state = _active.get()
    if state:
        state.verified[id(edge)] = time.monotonic()


def retained_edges(edges):
    """Report only times for configured edges still present after pruning."""
    state = _active.get()
    if state:
        first = min((state.verified[id(e)] for e in edges if id(e) in state.verified), default=None)
        state.first_edge = None if first is None else round((first - state.start) * 1000, 3)


def phase(name):
    state = _active.get()
    if state and state.operation is not None:
        if name == "send":
            state.sends += 1
        state.operation.times[name] = time.monotonic()


class Operation:
    """Times at successive boundaries are monotonic offsets, not additive durations."""

    def __init__(self, kind):
        self.kind = kind
        self.state = _active.get()
        self.times = {}
        self.start = time.monotonic()
        self.reason = "ok"

    def __enter__(self):
        if self.state:
            self.state.sdk += 1
            self.state.operation = self
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.state:
            self.state.operation = None
            offsets = {k: round((v - self.start) * 1000, 3) for k, v in self.times.items()}
            _log.debug(
                "Restricted read ordinal=%d kind=%s outcome=%s offsets_ms=%s elapsed_ms=%.3f",
                self.state.sdk,
                self.kind,
                self.reason,
                offsets,
                (time.monotonic() - self.start) * 1000,
            )
