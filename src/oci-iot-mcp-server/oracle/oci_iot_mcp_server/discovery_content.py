"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Bounded response consumption for the dedicated read-only SDK session."""

import json
import math
import socket

from oci._vendor.requests.exceptions import Timeout
from urllib3.exceptions import TimeoutError as UrllibTimeout

MAX_CONTENT_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_JSON_WORK = 100_000
_REASONS = frozenset(
    {
        "access_denied",
        "rate_limited",
        "redirect_refused",
        "content_limit",
        "cancelled",
        "binding_changed",
        "content_timeout",
        "empty_content",
        "invalid_content",
        "read_failed",
    }
)


class ReadStop(RuntimeError):
    """A sanitized stopping reason; never retain response or exception text."""

    def __init__(self, reason):
        self.reason = reason if reason in _REASONS else "read_failed"
        super().__init__(self.reason)


def is_timeout(exc):
    """Recognize typed timeout causes, including Requests body-read wrappers."""
    pending, seen = [exc], set()
    while pending and len(seen) < 32:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (Timeout, UrllibTimeout, socket.timeout)):
            return True
        pending.extend(item for item in current.args if isinstance(item, BaseException))
        pending.extend(
            item for item in (current.__cause__, current.__context__) if isinstance(item, BaseException)
        )
    return False


def _validate_json(body):
    # Bound nesting before the recursive decoder runs. Strings do not count as structure.
    quoted = escaped = False
    depth = work = 0
    for byte in body:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (123, 91):
            depth += 1
            work += 1
        elif byte in (125, 93):
            depth -= 1
            work += 1
        elif byte in (44, 58):
            work += 1
        if depth > MAX_JSON_DEPTH or work > MAX_JSON_WORK:
            raise ReadStop("content_limit")

    def invalid_constant(value):
        raise ValueError("Non-JSON constant")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate key")
            result[key] = value
        return result

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("Nonfinite number")
        return result

    try:
        text = body.decode("utf-8", errors="strict")
        value = json.loads(
            text, parse_constant=invalid_constant, object_pairs_hook=unique_object, parse_float=finite_float
        )
    except (ValueError, UnicodeError, RecursionError):
        raise ReadStop("invalid_content") from None
    if not isinstance(value, dict):
        raise ReadStop("invalid_content")


def guard_response(response, *, content, checkpoint, phase):
    """Run as a Requests response hook before redirect preparation/body consumption.

    Content callers must request streaming and identity encoding. The byte cap
    limits memory and decoder work; SDK connect/read timeouts still bound each
    blocking read, rather than providing a hard wall-clock deadline.
    """
    keep_open = False
    try:
        phase("headers")
        status = response.status_code
        if status in (401, 403):
            raise ReadStop("access_denied")
        if status == 429:
            raise ReadStop("rate_limited")
        if 300 <= status < 400:
            raise ReadStop("redirect_refused")
        checkpoint()
        if not 200 <= status < 300:
            raise ReadStop("read_failed")
        if not content:
            keep_open = True
            return response
        if status == 204:
            raise ReadStop("empty_content")
        if status != 200 or "Content-Range" in response.headers:
            raise ReadStop("invalid_content")
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise ReadStop("invalid_content")
        length = response.headers.get("Content-Length")
        transfer = response.headers.get("Transfer-Encoding")
        if transfer is not None and (transfer.strip().lower() != "chunked" or length is not None):
            raise ReadStop("invalid_content")
        if length is not None:
            if not length.isascii() or not length.isdecimal():
                raise ReadStop("invalid_content")
            if len(length) > 10 or int(length) > MAX_CONTENT_BYTES:
                raise ReadStop("content_limit")
        body = bytearray()
        while True:
            checkpoint()
            try:
                reader = getattr(response.raw, "read1", response.raw.read)
                chunk = reader(min(65536, MAX_CONTENT_BYTES + 1 - len(body)), decode_content=False)
            except Exception as exc:
                raise ReadStop("content_timeout" if is_timeout(exc) else "read_failed") from None
            checkpoint()
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > MAX_CONTENT_BYTES:
                raise ReadStop("content_limit")
        phase("body")
        checkpoint()
        if length is not None and len(body) != int(length):
            raise ReadStop("invalid_content")
        if not body or not body.strip():
            raise ReadStop("empty_content")
        _validate_json(body)
        checkpoint()
        response._content = bytes(body)
        response._content_consumed = True
        return response
    finally:
        if not keep_open:
            try:
                if response._content_consumed:
                    response.raw.close()
            except Exception:
                pass
            try:
                response.close()
            except Exception:
                pass  # Closing must never mask status, cancellation or parse failures.
