
"""Apply a validated Golden Rig report to physical DUT slots."""

from __future__ import annotations

from stationapp.domain.batch import Batch, BatchState
from stationapp.domain.errors import InvalidBatchTransition
from stationapp.domain.golden_rig import (
    GoldenRigOutcome,
    GoldenRigProtocolError,
)
from stationapp.domain.slot import DeviceState

from stationapp.services.golden_rig_eligibility import (
    GoldenRigEligibilityService,
)
from stationapp.services.golden_rig_service import (
    GoldenRigInfrastructureError,
    GoldenRigTestReport,
    INFRASTRUCTURE_ERROR_CODES,
)


# Conservative protocol-v1 device error vocabulary.
DUT_ERROR_CODES = frozenset({
    "CONNECT_FAILED",
    "DISCONNECT_FAILED",
    "ADDRESS_MISMATCH",
    "IDENTITY_UNCERTAIN",
    "TEST_INCOMPLETE",
})


class GoldenRigResultProcessor:
    """Convert complete RF evidence into per-slot state updates."""

    def __init__(self) -> None:
        self._eligibility = GoldenRigEligibilityService()

    def apply(self, batch: Batch, report: GoldenRigTestReport) -> None:

        if batch.state is not BatchState.STOCK_RF_TESTING:
            raise InvalidBatchTransition("Batch is not in Stock RF testing state")

        request = report.request
        response = report.response

        if (request.batch_id != batch.batch_id or request.station_id != batch.station_id or request.jig_id != batch.jig_id):
            raise GoldenRigProtocolError("RF report belongs to another batch or station")

        # Validate before modifying a single DUT.
        response.validate_against(request)

        expected_targets = self._eligibility.build_targets(batch)

        if set(request.targets) != set(expected_targets):
            raise GoldenRigProtocolError("RF targets do not match eligible jig slots")

        self._validate_results(response.results)

        # All results are now structurally validated.
        # Each slot is updated independently.
        for result in response.results:
            slot = batch.slots[result.slot_number]
            slot.record_golden_rf_evidence(result)

        # Completion here means every submitted target
        # received a valid verdict, not that all DUTs passed.
        if any(slot.state is DeviceState.STOCK_RF_CONFIRMED for slot in batch.ordered_slots):
            batch.state = BatchState.STOCK_RF_CONFIRMED
        else:
            # Every module failed RF: still scan and record their QRs.
            batch.begin_qr_scanning_without_survivors()

    def validate_retry(self, batch: Batch, report: GoldenRigTestReport, slot_number: int):
        """validate_retries for one slot: its result."""
        return self.validate_retries(batch, report, (slot_number,))[slot_number]

    def validate_retries(self, batch: Batch, report: GoldenRigTestReport, slot_numbers: tuple[int, ...]) -> dict:
        """Validate the RF report of the slots tested again together
        (manual retry) and return slot -> result; nothing is changed, so a
        report that cannot be trusted leaves every slot as it was."""
        request = report.request
        response = report.response

        if (request.batch_id != batch.batch_id or request.station_id != batch.station_id or request.jig_id != batch.jig_id):
            raise GoldenRigProtocolError("RF report belongs to another batch or station")

        response.validate_against(request)

        requested = {target.slot_number: target.expected_mac for target in request.targets}
        expected = {number: batch.slots[number].stock_mac for number in slot_numbers}
        if len(request.targets) != len(requested) or requested != expected:
            listed = ", ".join(map(str, sorted(slot_numbers)))
            raise GoldenRigProtocolError(f"RF retry targets do not match slot(s) {listed}")

        self._validate_results(response.results)
        results = {result.slot_number: result for result in response.results}
        if set(results) != set(slot_numbers) or len(results) != len(response.results):
            raise GoldenRigProtocolError("RF retry results do not match the slots tested")
        return results

    @staticmethod
    def _validate_results(results) -> None:
        # Reject infrastructure and unknown error codes
        # before committing any individual result.
        for result in results:
            code = result.error_code

            if code in INFRASTRUCTURE_ERROR_CODES:
                raise GoldenRigInfrastructureError(f"Golden Rig infrastructure fault: {code}")

            if code is not None and code not in DUT_ERROR_CODES:
                raise GoldenRigProtocolError(f"Unknown Golden Rig error code: {code}")

            # A successful connection/disconnection without
            # a verified peer identity must never pass.
            if (result.outcome is GoldenRigOutcome.PASS and result.reported_mac != result.expected_mac):
                raise GoldenRigProtocolError("PASS has inconsistent MAC evidence")
