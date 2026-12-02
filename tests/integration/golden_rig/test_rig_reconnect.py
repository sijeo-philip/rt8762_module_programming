"""A Golden Rig on WiFi that drops for a moment is reconnected automatically."""

from __future__ import annotations

import contextlib
import socket
from datetime import datetime, timezone

import pytest

from stationapp.domain.golden_rig_binding import GoldenRigBinding
from stationapp.infrastructure.golden_rig.resolver import HostResolutionError, HostResolver
from stationapp.infrastructure.golden_rig.secure_transport import SecureGoldenRigTransport
from stationapp.infrastructure.golden_rig.tls_test_server import GoldenRigTlsTestServer
from stationapp.infrastructure.golden_rig.transport import GoldenRigConnectionError
from stationapp.services.health import Severity
from stationapp.services.readiness import approved_golden_rig_check
from tests.integration.golden_rig.test_rig_names import RIG_NAME, failing_system, named_rig  # noqa: F401


class FlakyResolver(HostResolver):
    """Refuses the first `failures` connections, then connects normally."""

    def __init__(self, failures: int) -> None:
        super().__init__(system=failing_system, mdns=lambda name, timeout: ["127.0.0.1"])
        self.failures = failures
        self.attempts = 0

    def connect(self, host, port, *, timeout):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ConnectionRefusedError("WiFi dropped")
        return super().connect(host, port, timeout=timeout)


def binding(port: int, fingerprint: str = "0" * 64) -> GoldenRigBinding:
    return GoldenRigBinding("S", "GOLDEN-RIG-TEST-01", RIG_NAME, port, fingerprint, "SUP", datetime.now(timezone.utc))


@pytest.mark.unit
def test_name_falls_back_to_its_last_known_address():
    answers = [["10.0.0.5"], []]
    resolver = HostResolver(system=failing_system, mdns=lambda name, timeout: answers.pop(0))
    assert resolver.lookup(RIG_NAME, 8762) == (["10.0.0.5"], "mDNS")
    # The mDNS answer is lost on WiFi: the rig's last address is used.
    assert resolver.lookup(RIG_NAME, 8762) == (["10.0.0.5"], "last known address")


@pytest.mark.unit
def test_a_name_never_resolved_still_fails():
    resolver = HostResolver(system=failing_system, mdns=lambda name, timeout: [])
    with pytest.raises(HostResolutionError):
        resolver.resolve(RIG_NAME, 8762)


@pytest.mark.integration
def test_rf_request_survives_a_short_connection_drop(named_rig):
    ca, cert, key, fingerprint, _resolver = named_rig
    requests = []
    server = GoldenRigTlsTestServer(certificate=cert, private_key=key, responder=lambda request: requests.append(request) or b"ACK")
    server.start()
    try:
        resolver = FlakyResolver(failures=2)
        transport = SecureGoldenRigTransport(binding=binding(server.port, fingerprint), ca_certificate=ca, resolver=resolver,
                                             connect_timeout=2.0, io_timeout=2.0, operation_timeout=10.0, retry_pause=0.05)
        assert transport.exchange(b"RF") == b"ACK"
        assert resolver.attempts == 3
        assert requests == [b"RF"]                  # the request went once
    finally:
        server.stop()


@pytest.mark.integration
def test_rf_request_gives_up_after_the_last_attempt(named_rig):
    ca, *_ = named_rig
    resolver = FlakyResolver(failures=99)
    transport = SecureGoldenRigTransport(binding=binding(1), ca_certificate=ca, resolver=resolver,
                                         connect_timeout=1.0, io_timeout=1.0, operation_timeout=10.0, retry_pause=0.05)
    with pytest.raises(GoldenRigConnectionError):
        transport.exchange(b"RF")
    assert resolver.attempts == 3


class _Bindings:
    def __init__(self, port: int) -> None:
        self._binding = binding(port)

    def require_binding(self):
        return self._binding


class _ProbeResolver:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts = 0

    def connect(self, host, port, *, timeout):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise socket.timeout("timed out")
        return contextlib.nullcontext()


@pytest.mark.unit
def test_ready_probe_retries_before_reporting_the_rig_unreachable(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("ca")
    pauses = []

    resolver = _ProbeResolver(failures=2)
    check = approved_golden_rig_check(_Bindings(8762), ca, resolver=resolver, sleep=pauses.append)
    assert check().severity is Severity.OK
    assert resolver.attempts == 3 and len(pauses) == 2

    resolver = _ProbeResolver(failures=99)
    result = approved_golden_rig_check(_Bindings(8762), ca, resolver=resolver, sleep=pauses.append)()
    assert result.severity is Severity.FAIL
    assert "re-checks automatically" in result.detail
    assert resolver.attempts == 3
