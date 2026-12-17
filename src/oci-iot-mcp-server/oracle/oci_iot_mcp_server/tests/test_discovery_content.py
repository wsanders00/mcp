"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at
https://oss.oracle.com/licenses/upl.
"""

"""Exercise hooks through OCI's actual vendored Requests Session boundary."""

import io

import pytest
from oci._vendor import requests
from oci._vendor.requests.adapters import BaseAdapter
from oci._vendor.requests.exceptions import ConnectionError
from urllib3.exceptions import ReadTimeoutError
from urllib3.response import HTTPResponse

from oracle.oci_iot_mcp_server.discovery_content import (
    MAX_CONTENT_BYTES,
    ReadStop,
    guard_response,
    is_timeout,
)


class Stream(io.BytesIO):
    def __init__(self, body, events, fail=None):
        super().__init__(body)
        self.events = events
        self.fail = fail
        self.reads = 0

    def read(self, amount, decode_content=False):
        self.events.append("read")
        self.reads += 1
        assert not decode_content
        assert amount <= 65536
        if self.fail:
            raise self.fail
        return super().read(amount)

    def read1(self, amount, decode_content=False):
        return self.read(amount, decode_content=decode_content)

    def close(self):
        self.events.append("close")
        super().close()

    def release_conn(self):
        pass


class Adapter(BaseAdapter):
    def __init__(self, response):
        self.response = response
        self.sends = 0

    def send(self, request, **kwargs):
        self.sends += 1
        self.response.request = request
        self.response.url = request.url
        return self.response

    def close(self):
        pass


def transport(body=b'{"zero":0,"false":false}', status=200, headers=None, fail=None):
    events = []
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response.raw = Stream(body, events, fail)
    adapter = Adapter(response)
    session = requests.Session()
    session.trust_env = False
    session.mount("https://", adapter)
    return session, response, adapter, events


def run(session, events, content=True, checkpoint=lambda: None):
    def hook(response, **kwargs):
        return guard_response(response, content=content, checkpoint=checkpoint, phase=events.append)

    return session.get("https://synthetic.invalid/content", stream=True, hooks={"response": hook})


def test_urllib3_identity_stream():
    session, response, adapter, events = transport(headers={"Content-Length": "7"})
    response.raw = HTTPResponse(
        body=io.BytesIO(b'{"n":0}'), preload_content=False, headers=response.headers, status=200
    )
    assert run(session, events).json() == {"n": 0}
    assert response.raw.closed and adapter.sends == 1


@pytest.mark.parametrize(
    "status,headers,reason",
    [
        (204, {}, "empty_content"),
        (206, {}, "invalid_content"),
        (200, {"Content-Range": "bytes 0-1/9"}, "invalid_content"),
        (200, {"Transfer-Encoding": "chunked", "Content-Length": "2"}, "invalid_content"),
        (200, {"Transfer-Encoding": "gzip, chunked"}, "invalid_content"),
    ],
)
def test_no_partial_or_ambiguous_response(status, headers, reason):
    session, response, adapter, events = transport(b"{}", status=status, headers=headers)
    with pytest.raises(ReadStop, match=reason):
        run(session, events)
    assert adapter.sends == 1 and response.raw.closed and not response.raw.reads


def test_success_preserves_sdk_json_after_close():
    session, response, adapter, events = transport()
    assert run(session, events).json() == {"zero": 0, "false": False}
    assert events[0] == "headers"
    assert events[-2:] == ["body", "close"]
    assert response.raw.closed
    assert adapter.sends == 1


@pytest.mark.parametrize(
    "status,reason",
    [
        (401, "access_denied"),
        (403, "access_denied"),
        (429, "rate_limited"),
        (302, "redirect_refused"),
        (503, "read_failed"),
    ],
)
def test_status_precedes_hazardous_body_and_redirect_preparation(status, reason):
    session, response, adapter, events = transport(
        status=status,
        headers={"Location": "https://other.invalid/", "Content-Encoding": "gzip"},
        fail=AssertionError("must never read"),
    )
    with pytest.raises(ReadStop, match=reason):
        run(session, events)
    assert events == ["headers", "close"]
    assert adapter.sends == 1
    assert response.raw.closed


@pytest.mark.parametrize(
    "body,headers,reason",
    [
        (b"", {}, "empty_content"),
        (b"  ", {}, "empty_content"),
        (b"{", {}, "invalid_content"),
        (b"[]", {}, "invalid_content"),
        (b'{"x":NaN}', {}, "invalid_content"),
        (b'{"x":1e999}', {}, "invalid_content"),
        (b'{"x":1,"x":2}', {}, "invalid_content"),
        ("{}".encode("utf-16"), {}, "invalid_content"),
        (b'{"x":0}garbage', {}, "invalid_content"),
        (b"{}", {"Content-Encoding": "gzip"}, "invalid_content"),
        (b"{}", {"Content-Length": str(MAX_CONTENT_BYTES + 1)}, "content_limit"),
        (b"{}", {"Content-Length": "-1"}, "invalid_content"),
        (b"{}", {"Content-Length": "3"}, "invalid_content"),
        (b"x" * (MAX_CONTENT_BYTES + 1), {}, "content_limit"),
        (b"x" * (MAX_CONTENT_BYTES + 1), {"Transfer-Encoding": "chunked"}, "content_limit"),
        (b'{"a":' * 65 + b"0" + b"}" * 65, {}, "content_limit"),
        (b'{"a":[' + b"0," * 100001 + b"0]}", {}, "content_limit"),
    ],
)
def test_unsafe_content_closes(body, headers, reason):
    session, response, adapter, events = transport(body, headers=headers)
    with pytest.raises(ReadStop, match=reason):
        run(session, events)
    assert response.raw.closed
    assert adapter.sends == 1
    if headers.get("Content-Encoding") or headers.get("Content-Length") in ("-1", str(MAX_CONTENT_BYTES + 1)):
        assert response.raw.reads == 0


@pytest.mark.parametrize(
    "failure,reason",
    [
        (ConnectionError(ReadTimeoutError(None, None, "private")), "content_timeout"),
        (ValueError("private"), "read_failed"),
    ],
)
def test_typed_read_failures(failure, reason):
    session, response, adapter, events = transport(fail=failure)
    with pytest.raises(ReadStop) as caught:
        run(session, events)
    assert caught.value.reason == reason
    assert "private" not in str(caught.value)
    assert response.raw.closed
    assert adapter.sends == 1


def test_cancel_between_chunks_closes_without_retry():
    session, response, adapter, events = transport(b"x" * 100000)

    def checkpoint():
        if response.raw.reads:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        run(session, events, checkpoint=checkpoint)
    assert response.raw.reads == 1
    assert response.raw.closed
    assert adapter.sends == 1


def test_noncontent_success_is_unconsumed():
    session, response, adapter, events = transport()
    assert run(session, events, content=False) is response
    assert events == ["headers"]
    assert not response.raw.closed
    response.close()


def test_timeout_recognition_uses_types_and_handles_cycles():
    assert not is_timeout(ValueError("timeout"))
    exc = ValueError("cycle")
    exc.__cause__ = exc
    assert not is_timeout(exc)


def test_exact_byte_limit_and_quoted_structure_are_valid():
    body = b'{"x":"' + b"[" * (MAX_CONTENT_BYTES - 8) + b'"}'
    assert len(body) == MAX_CONTENT_BYTES
    session, response, adapter, events = transport(body)
    assert len(run(session, events).json()["x"]) == MAX_CONTENT_BYTES - 8
    assert response.raw.closed
    assert adapter.sends == 1


def test_close_failure_does_not_mask_access_denial():
    session, response, adapter, events = transport(status=403)
    original = response.raw.close

    def failing_close():
        original()
        raise ValueError("private close failure")

    response.raw.close = failing_close
    with pytest.raises(ReadStop) as caught:
        run(session, events)
    assert caught.value.reason == "access_denied"
    assert response.raw.closed


@pytest.mark.parametrize("reason", ["cancelled", "binding_changed"])
def test_checkpoint_stops_preserve_reason(reason):
    session, response, adapter, events = transport()

    def checkpoint():
        raise ReadStop(reason)

    with pytest.raises(ReadStop) as caught:
        run(session, events, checkpoint=checkpoint)
    assert caught.value.reason == reason
    assert response.raw.reads == 0
    assert response.raw.closed
