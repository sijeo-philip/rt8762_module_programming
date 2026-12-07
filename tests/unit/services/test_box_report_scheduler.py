"""BoxReportScheduler: a tray committed during a running report is not left behind."""

from __future__ import annotations

import threading

import pytest

from stationapp.services.box_reporting import BoxReportScheduler, ReportRun


class _SlowService:
    configured = True

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.triggers: list[str] = []

    def add_hold_listener(self, _callback) -> None: ...

    def add_cleared_listener(self, _callback) -> None: ...

    def report(self, trigger: str) -> ReportRun:
        self.triggers.append(trigger)
        self.started.set()
        self.release.wait(5)
        return ReportRun(trigger, True, modules=len(self.triggers))


@pytest.mark.unit
def test_a_request_during_a_running_report_runs_once_more_afterwards():
    service = _SlowService()
    scheduler = BoxReportScheduler(service, retry_seconds=60)

    assert scheduler.request("RETRY")
    assert service.started.wait(5)
    assert not scheduler.request("TRAY")        # the running report may have missed this tray
    service.release.set()

    run = scheduler.wait_for_report(5)
    assert service.triggers == ["RETRY", "TRAY"]
    assert run is not None and run.trigger == "TRAY" and run.success
    scheduler.shutdown()


@pytest.mark.unit
def test_wait_for_report_gives_none_while_the_box_has_not_answered():
    service = _SlowService()
    scheduler = BoxReportScheduler(service, retry_seconds=60)
    scheduler.request("TRAY")
    assert service.started.wait(5)

    assert scheduler.wait_for_report(0.05) is None
    service.release.set()
    assert scheduler.wait_for_report(5).success
    scheduler.shutdown()
