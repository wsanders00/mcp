import pytest

from oracle.oci_iot_mcp_server.polling import command_outcome, wait_for_snapshot_update


@pytest.mark.parametrize(("status", "outcome"), [
    ("COMPLETED", "completed"), ("PENDING", "unconfirmed"), ("REFUSED", "failed"),
    ("NOT_RESPONDED", "failed"), ("BAD_RESPONSE", "failed"), ("EXPIRED", "failed"),
])
def test_command_outcome_depends_on_delivery_status(status, outcome):
    assert command_outcome(status) == outcome


def test_late_snapshot_is_never_reported_as_on_time():
    assert wait_for_snapshot_update(
        fetch_rows=lambda deadline: [{"time_observed": "2026-03-26T12:01:00Z"}],
        since="2026-03-26T12:00:00Z", timeout_seconds=1,
        sleep=lambda _: pytest.fail("late response must not sleep"),
        monotonic=iter([0, 0, 1.1]).__next__,
    ) == {"timed_out": True}


def test_wait_for_snapshot_update_returns_first_record_after_since():
    rows = iter(
        [
            [
                {
                    "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
                    "content_path": "temperature",
                    "value": 71,
                    "time_observed": "2026-03-26T11:59:59Z",
                }
            ],
            [
                {
                    "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
                    "content_path": "temperature",
                    "value": 72,
                    "time_observed": "2026-03-26T12:00:05Z",
                }
            ],
        ]
    )
    ticks = iter([0.0, 0.2, 0.4, 0.5, 1.5, 1.6])

    result = wait_for_snapshot_update(
        fetch_rows=lambda deadline: next(rows),
        since="2026-03-26T12:00:00Z",
        timeout_seconds=2,
        sleep=lambda _: None,
        monotonic=lambda: next(ticks),
    )

    assert result["content_path"] == "temperature"
    assert result["value"] == 72


def test_wait_for_snapshot_update_preserves_fractional_precision():
    equal = {"time_observed": "2026-03-26T13:00:00.1234567+01:00"}
    newer = {"time_observed": "2026-03-26T12:00:00.123456789Z"}
    sleeps = []
    result = wait_for_snapshot_update(
        fetch_rows=lambda deadline: [equal, newer],
        since="2026-03-26T12:00:00.123456700Z",
        timeout_seconds=2,
        sleep=sleeps.append,
        monotonic=iter([0.0, 0.2, 0.3]).__next__,
    )
    assert result == newer
    assert sleeps == []


def test_wait_for_snapshot_update_times_out_when_no_rows_are_newer():
    rows = iter(
        [
            [
                {
                    "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
                    "content_path": "temperature",
                    "value": 71,
                    "time_observed": "2026-03-26T11:59:59Z",
                },
                {"time_observed": "2026-03-26T13:00:00.1234567+01:00"},
            ]
        ]
    )
    ticks = iter([0.0, 0.2, 0.3, 0.5, 2.1]).__next__
    sleeps = []

    result = wait_for_snapshot_update(
        fetch_rows=lambda deadline: next(rows),
        since="2026-03-26T12:00:00.123456700Z",
        timeout_seconds=2,
        sleep=lambda seconds: sleeps.append(seconds),
        monotonic=ticks,
    )

    assert result == {"timed_out": True}
    assert sleeps == [1.5]


def test_wait_for_snapshot_update_skips_rows_missing_time_observed():
    rows = iter(
        [
            [
                {
                    "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
                    "content_path": "temperature",
                    "value": 71,
                }
            ],
            [
                {
                    "digital_twin_instance_id": "ocid1.digitaltwininstance.oc1..aaaa",
                    "content_path": "temperature",
                    "value": 72,
                    "time_observed": "2026-03-26T12:00:05Z",
                }
            ],
        ]
    )
    ticks = iter([0.0, 0.2, 0.4, 0.5, 1.5, 1.6])

    result = wait_for_snapshot_update(
        fetch_rows=lambda deadline: next(rows),
        since="2026-03-26T12:00:00Z",
        timeout_seconds=2,
        sleep=lambda _: None,
        monotonic=lambda: next(ticks),
    )

    assert result["content_path"] == "temperature"
    assert result["value"] == 72
