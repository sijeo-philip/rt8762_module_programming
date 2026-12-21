"""UnisembleClient 6.1.1 over a FakeTransport: every call, its wire body, and how
every answer the box can give maps to a result or an error."""
import threading
import uuid

import pytest

from unisemble_client import (
    InvalidBatchIdError,
    AccountLocked,
    Block,
    BoxUnreachable,
    ClientBusy,
    InvalidMacError,
    Module,
    NotLoggedIn,
    PinChangeRequired,
    Refused,
    OriginalRecord,
    Rejected,
    ReportResult,
    SessionExpired,
    UnisembleClient,
    User,
    WrongPin,
    errors,
)
from unisemble_client import client as client_mod
from unisemble_client.transport import FakeTransport

BOX = "http://box.test:3001"
KEY = "station-key"
V1 = "/api/v1"


def problem(status, slug, detail="", **extra):
    return status, {"type": f"https://unisem.local/errors/{slug}", "title": slug, "status": status, "detail": detail, **extra}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    waits = []
    monkeypatch.setattr(client_mod, "_sleep", waits.append)
    return waits


@pytest.fixture
def fake():
    return FakeTransport()


def make(fake):
    return UnisembleClient(BOX, KEY, transport=fake)


def login_ok(token="op-token", phone="+919800000001"):
    """The box's 201 answer to POST /operator/login."""
    return {
        "operator_session_token": token,
        "operator": {"identity_user_id": "4711", "phone": phone, "display_name": "Asha K", "role": "supervisor"},
        "expires_at": "2026-11-02T20:00:00.000Z",
        "clock_in_at": "2026-11-02T08:00:00.000Z",
    }


def logged_in(fake, token="op-token"):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: (201, login_ok(token)))
    c = make(fake)
    c.login("+919800000001", "123456")
    return c


def calls(fake, path):
    return [c for c in fake.calls if c["path"] == f"{V1}{path}"]


# ── login / change_pin / logout ────────────────────────────────────────────────
def test_login_sends_phone_pin_and_station_key(fake):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: (201, login_ok("t")))
    make(fake).login("+919800000001", "123456")
    call = calls(fake, "/operator/login")[0]
    assert call["body"] == {"phone": "+919800000001", "pin": "123456"}
    assert call["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "X-Operator-Session" not in call["headers"]


def test_login_returns_the_user(fake):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: (201, login_ok("t")))
    user = make(fake).login("9800000001", "123456")  # typed without +91; the box answers with its own form
    assert user == User(user_id="4711", name="Asha K", phone="+919800000001", role="supervisor")
    with pytest.raises(AttributeError):
        user.role = "admin"  # frozen


@pytest.mark.parametrize("answer, error", [
    (problem(401, "invalid-credentials"), WrongPin),
    (problem(409, "must-change-pin", must_change_pin=True), PinChangeRequired),
    (problem(403, "operator-identity-required"), Refused),
    (problem(401, "unauthorized", "Missing or invalid station API key"), Refused),
])
def test_login_errors(fake, answer, error):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: answer)
    with pytest.raises(error) as e:
        make(fake).login("+919800000001", "123456")
    if error is Refused:
        assert e.value.reason in ("not_allowed", "station_key_rejected")


def test_login_locked_carries_retry_after(fake):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: (*problem(429, "account-locked"), {"Retry-After": "300"}))
    with pytest.raises(AccountLocked) as e:
        make(fake).login("+919800000001", "123456")
    assert e.value.retry_after_seconds == 300


def test_login_is_tried_once(fake):
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: problem(503, "service-unavailable"))
    with pytest.raises(BoxUnreachable):
        make(fake).login("+919800000001", "123456")
    assert len(calls(fake, "/operator/login")) == 1


def test_change_pin_before_login_raises_not_logged_in_without_a_call(fake):
    with pytest.raises(NotLoggedIn):
        make(fake).change_pin("123456", "654321")
    assert fake.calls == []


def test_voluntary_change_pin_sends_phone_current_new_and_keeps_the_session(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/operator/change-pin", lambda h, b, q: (200, {"ok": True}))
    assert c.change_pin("123456", "654321") is None
    assert calls(fake, "/operator/change-pin")[0]["body"] == {"phone": "+919800000001", "current_pin": "123456", "new_pin": "654321"}
    assert len(calls(fake, "/operator/login")) == 1  # no second login


def test_forced_change_pin_logs_in_with_the_new_pin(fake):
    logins = []

    def login(h, b, q):
        logins.append(b)
        if b["pin"] == "000000":
            return problem(409, "must-change-pin")
        return 201, login_ok("after-change")

    fake.handle("POST", f"{V1}/operator/login", login)
    fake.handle("POST", f"{V1}/operator/change-pin", lambda h, b, q: (200, {"ok": True}))
    fake.handle("POST", f"{V1}/reports", lambda h, b, q: (200, {"results": [{"outcome": "accepted"}], "on_hold": False, "hold_reason": None}))
    c = make(fake)
    with pytest.raises(PinChangeRequired):
        c.login("+919800000001", "000000")
    user = c.change_pin("000000", "112233")
    assert user == User(user_id="4711", name="Asha K", phone="+919800000001", role="supervisor")
    assert logins[-1] == {"phone": "+919800000001", "pin": "112233"}
    c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])
    assert calls(fake, "/reports")[0]["headers"]["X-Operator-Session"] == "after-change"


def test_login_ends_the_previous_session_whatever_the_outcome(fake):
    # One person per client: A is logged out on the box before B's login is tried.
    c = logged_in(fake, token="a-token")
    fake.handle("POST", f"{V1}/operator/logout", lambda h, b, q: (200, {}))
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: problem(401, "invalid-credentials"))
    with pytest.raises(WrongPin):
        c.login("+919800000002", "999999")
    assert calls(fake, "/operator/logout")[0]["headers"]["X-Operator-Session"] == "a-token"
    with pytest.raises(NotLoggedIn):
        c.change_pin("123456", "654321")
    with pytest.raises(NotLoggedIn):
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])


def test_change_pin_after_a_forced_login_targets_that_person_not_the_previous_one(fake):
    # A logged in, B's login raises PinChangeRequired; change_pin is B's.
    c = logged_in(fake, token="a-token")
    fake.handle("POST", f"{V1}/operator/logout", lambda h, b, q: (200, {}))
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: problem(409, "must-change-pin"))
    with pytest.raises(PinChangeRequired):
        c.login("+919800000002", "000000")
    assert len(calls(fake, "/operator/logout")) == 1
    fake.handle("POST", f"{V1}/operator/change-pin", lambda h, b, q: (200, {"ok": True}))
    fake.handle("POST", f"{V1}/operator/login", lambda h, b, q: (201, login_ok("b-token", "+919800000002")))
    c.change_pin("000000", "112233")
    assert calls(fake, "/operator/change-pin")[0]["body"]["phone"] == "+919800000002"
    assert calls(fake, "/operator/login")[-1]["body"] == {"phone": "+919800000002", "pin": "112233"}


def test_change_pin_after_logout_raises_not_logged_in(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/operator/logout", lambda h, b, q: (200, {}))
    c.logout()
    with pytest.raises(NotLoggedIn):
        c.change_pin("123456", "654321")


@pytest.mark.parametrize("answer, error", [
    (problem(401, "invalid-credentials"), WrongPin),
    (problem(400, "invalid-request", "new_pin must be exactly 6 digits"), Refused),
])
def test_change_pin_errors(fake, answer, error):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/operator/change-pin", lambda h, b, q: answer)
    with pytest.raises(error) as e:
        c.change_pin("123456", "1")
    if error is Refused:
        assert e.value.reason == "bad_request"


def test_logout_sends_the_session_once_and_forgets_it(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/operator/logout", lambda h, b, q: (200, {"clock_out_at": "x", "session_duration_s": 5}))
    c.logout()
    assert calls(fake, "/operator/logout")[0]["headers"]["X-Operator-Session"] == "op-token"
    c.logout()  # nobody logged in: nothing sent
    assert len(calls(fake, "/operator/logout")) == 1
    with pytest.raises(NotLoggedIn):
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])


def test_logout_forgets_the_session_even_when_the_box_is_unreachable(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/operator/logout", lambda h, b, q: problem(503, "service-unavailable"))
    with pytest.raises(BoxUnreachable):
        c.logout()
    with pytest.raises(NotLoggedIn):
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])


# ── blocks ─────────────────────────────────────────────────────────────────────
def test_request_block_returns_a_block(fake):
    fake.handle("POST", f"{V1}/blocks/request", lambda h, b, q: (201, {
        "block_id": 11, "state": "open", "range_start": "70B3D5A00000", "range_end": "70B3D5A01387", "size": 5000}))
    blk = make(fake).request_block(5000, "UNISEM-A")
    assert blk == Block(block_id=11, first_mac="70B3D5A00000", last_mac="70B3D5A01387", size=5000, master_range="UNISEM-A")
    body = calls(fake, "/blocks/request")[0]["body"]
    assert body["requested_size"] == 5000 and body["master_range"] == "UNISEM-A"
    uuid.UUID(body["request_id"])


@pytest.mark.parametrize("answer, reason", [
    (problem(404, "not-found"), "master_range_unknown"),
    (problem(409, "pool-exhausted"), "master_range_used_up"),
    (problem(422, "unprocessable"), "bad_request"),
    (problem(403, "station-mismatch"), "station_key_rejected"),
])
def test_request_block_refusals(fake, answer, reason):
    fake.handle("POST", f"{V1}/blocks/request", lambda h, b, q: answer)
    with pytest.raises(Refused) as e:
        make(fake).request_block(5000, "UNISEM-A")
    assert e.value.reason == reason


def test_request_block_reserve_already_held_names_both_blocks(fake):
    fake.handle("POST", f"{V1}/blocks/request", lambda h, b, q: problem(409, "reserve-already-held", open_block_id=11, reserved_block_id=12))
    with pytest.raises(Refused) as e:
        make(fake).request_block(5000, "UNISEM-A")
    assert (e.value.reason, e.value.open_block_id, e.value.reserve_block_id) == ("reserve_already_held", 11, 12)


def test_promote_block(fake):
    fake.handle("POST", f"{V1}/blocks/promote", lambda h, b, q: (200, {"outcome": "SATISFIED"}))
    assert make(fake).promote_block(11, 12) is None
    body = calls(fake, "/blocks/promote")[0]["body"]
    assert (body["old_block_id"], body["new_block_id"]) == (11, 12)
    uuid.UUID(body["nonce"])


@pytest.mark.parametrize("answer", [problem(404, "not-found"), (409, {"outcome": "NOT_YET", "detail": "owed"})])
def test_promote_refusals_are_block_not_found(fake, answer):
    fake.handle("POST", f"{V1}/blocks/promote", lambda h, b, q: answer)
    with pytest.raises(Refused) as e:
        make(fake).promote_block(11, 12)
    assert e.value.reason == "block_not_found"


# ── report ─────────────────────────────────────────────────────────────────────
def answer_with(outcomes, on_hold=False, hold_reason=None):
    def handler(h, b, q):
        results = []
        for m, o in zip(b["modules"], outcomes):
            r = {"qr": m["qr"], "mac": m["mac"], "outcome": o if o in ("accepted", "reprogrammed", "set_aside") else "rejected"}
            if r["outcome"] == "rejected":
                r["reason"] = o
            results.append(r)
        return 200, {"report_id": b["report_id"], "results": results, "on_hold": on_hold, "hold_reason": hold_reason}
    return handler


def test_report_wire_body(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted", "accepted"]))
    c.report([Module("Q1", "0x70b3d5a00001", True, batch_id="S5A01"), Module("Q2", "70B3D5A00002", False, note="AT test: no RF", batch_id="S5A01")])
    call = calls(fake, "/reports")[0]
    assert call["headers"]["X-Operator-Session"] == "op-token"
    body = call["body"]
    uuid.UUID(body["report_id"])
    assert body["finished_at"].endswith("Z")
    assert body["modules"] == [
        {"qr": "Q1", "mac": "70B3D5A00001", "passed": True, "batch_id": "S5A01"},
        {"qr": "Q2", "mac": "70B3D5A00002", "passed": False, "note": "AT test: no RF", "batch_id": "S5A01"},
    ]


def test_report_result_keeps_the_callers_objects_in_order(fake):
    c = logged_in(fake)
    mods = [Module(f"Q{i}", f"70B3D5A0000{i}", True, batch_id="S5A01") for i in range(5)]
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted", "duplicate", "reprogrammed", "not_this_station", "accepted"], True, "Address already on another module"))
    r = c.report(mods)
    assert isinstance(r, ReportResult)
    assert [m is x for m, x in zip(r.accepted, [mods[0], mods[4]])] == [True, True]
    assert r.reprogrammed[0] is mods[2]
    assert r.rejected[0].module is mods[1] and r.rejected[0].reason == "duplicate" and r.rejected[0].original is None
    assert r.rejected[1].module is mods[3] and r.rejected[1].reason == "not_this_station"
    assert r.set_aside == []
    assert (r.on_hold, r.hold_reason) == (True, "Address already on another module")


# ── report: repeated QR (8.0.0) ───────────────────────────
def test_report_sends_repeated_qr_only_when_set(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted", "reprogrammed", "set_aside"]))
    c.report([
        Module("Q1", "70B3D5A00001", True, batch_id="S5A01"),
        Module("Q2", "70B3D5A00002", True, batch_id="S5A01", repeated_qr="reprogrammed"),
        Module("Q3", "70B3D5A00003", False, batch_id="S5A01", repeated_qr="supplier_duplicate"),
    ])
    mods = calls(fake, "/reports")[0]["body"]["modules"]
    assert "repeated_qr" not in mods[0]
    assert mods[1]["repeated_qr"] == "reprogrammed"
    assert mods[2]["repeated_qr"] == "supplier_duplicate"


@pytest.mark.parametrize("bad", ["reprogram", "", "REPROGRAMMED", True, 1])
def test_report_bad_repeated_qr_raises_value_error_before_anything_is_sent(fake, bad):
    c = logged_in(fake)
    with pytest.raises(ValueError) as e:
        c.report([Module("Q9", "70B3D5A00009", True, batch_id="S5A01", repeated_qr=bad)])
    assert str(e.value) == f"Module Q9: repeated_qr must be None, 'reprogrammed' or 'supplier_duplicate', got {bad!r}"
    assert calls(fake, "/reports") == []


def test_report_set_aside_list_keeps_the_callers_objects(fake):
    c = logged_in(fake)
    mods = [Module(f"Q{i}", f"70B3D5A0000{i}", True, batch_id="S5A01", repeated_qr="supplier_duplicate") for i in range(2)]
    fake.handle("POST", f"{V1}/reports", answer_with(["set_aside", "accepted"]))
    r = c.report(mods)
    assert r.set_aside[0] is mods[0] and r.accepted[0] is mods[1]
    assert r.rejected == [] and r.reprogrammed == []


def test_report_qr_already_used_carries_the_original(fake):
    c = logged_in(fake)
    m = Module("Q1001", "00A0B0000007", True, batch_id="S5A01")

    def handler(h, b, q):
        return 200, {"report_id": b["report_id"], "on_hold": False, "hold_reason": None, "results": [{
            "qr": "Q1001", "mac": "00A0B0000007", "outcome": "rejected", "reason": "qr_already_used",
            "original": {"mac": "00A0B0000001", "station": "S5A", "first_reported_at": "2026-12-10T09:12:44+05:30",
                         "batch_id": None, "state": "scrapped"},
        }]}
    fake.handle("POST", f"{V1}/reports", handler)
    r = c.report([m])
    assert r.rejected == [Rejected(m, "qr_already_used", OriginalRecord(
        mac="00A0B0000001", station="S5A", first_reported_at="2026-12-10T09:12:44+05:30", batch_id=None, state="scrapped"))]
    assert r.rejected[0].module is m


@pytest.mark.parametrize("missing", ["mac", "first_reported_at", "state"])
def test_report_original_missing_a_required_field_fails_loudly(fake, missing):
    # A malformed answer is an error, never an OriginalRecord holding the text "None".
    c = logged_in(fake)
    m = Module("Q1001", "00A0B0000007", True, batch_id="S5A01")
    original = {"mac": "00A0B0000001", "station": "S5A", "first_reported_at": "2026-12-10T09:12:44+05:30",
                "batch_id": None, "state": "confirmed"}
    del original[missing]

    def handler(h, b, q):
        return 200, {"report_id": b["report_id"], "on_hold": False, "hold_reason": None, "results": [{
            "qr": "Q1001", "mac": "00A0B0000007", "outcome": "rejected", "reason": "qr_already_used",
            "original": original,
        }]}
    fake.handle("POST", f"{V1}/reports", handler)
    with pytest.raises(KeyError, match=missing):
        c.report([m])
    # The client is free again for the next call.
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted"]))
    assert c.report([m]).accepted == [m]


def test_repeated_qr_type_names_the_two_allowed_values():
    import typing
    from unisemble_client import models
    hint = typing.get_type_hints(models.Module)["repeated_qr"]
    literal = [a for a in typing.get_args(hint) if a is not type(None)][0]
    assert typing.get_origin(literal) is typing.Literal
    assert set(typing.get_args(literal)) == {"reprogrammed", "supplier_duplicate"}


def test_report_bad_mac_raises_before_anything_is_sent(fake):
    c = logged_in(fake)
    with pytest.raises(InvalidMacError):
        c.report([Module("Q", "70:B3:D5:A0:00:01", True, batch_id="S5A01")])
    assert calls(fake, "/reports") == []


@pytest.mark.parametrize("n", [0, 501])
def test_report_size_limits(fake, n):
    c = logged_in(fake)
    with pytest.raises(Refused) as e:
        c.report([Module(f"Q{i}", "70B3D5A00001", True, batch_id="S5A01") for i in range(n)])
    assert e.value.reason == "bad_request"
    assert calls(fake, "/reports") == []


def test_report_with_nobody_logged_in_raises_not_logged_in_without_a_call(fake):
    with pytest.raises(NotLoggedIn):
        make(fake).report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])
    assert fake.calls == []


def test_report_session_expired_forgets_the_session(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/reports", lambda h, b, q: problem(401, "operator-session-expired"))
    with pytest.raises(SessionExpired):
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])
    with pytest.raises(NotLoggedIn):
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])


@pytest.mark.parametrize("answer", [problem(400, "invalid-request"), problem(409, "idempotency-conflict")])
def test_report_refusals_are_bad_request(fake, answer):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/reports", lambda h, b, q: answer)
    with pytest.raises(Refused) as e:
        c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])
    assert e.value.reason == "bad_request"


# ── clear_hold ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cleared", [True, False])
def test_clear_hold_returns_the_boxs_answer(fake, cleared):
    fake.handle("POST", f"{V1}/station/hold/clear", lambda h, b, q: (200, {"cleared": cleared}))
    assert make(fake).clear_hold("+919800000002", "135792") is cleared
    assert calls(fake, "/station/hold/clear")[0]["body"] == {"phone": "+919800000002", "pin": "135792"}


def test_clear_hold_wrong_pin_and_locked(fake):
    c = make(fake)
    fake.handle("POST", f"{V1}/station/hold/clear", lambda h, b, q: problem(401, "invalid-credentials"))
    with pytest.raises(WrongPin):
        c.clear_hold("+919800000002", "000000")
    fake.handle("POST", f"{V1}/station/hold/clear", lambda h, b, q: (*problem(429, "account-locked"), {"Retry-After": "120"}))
    with pytest.raises(AccountLocked):
        c.clear_hold("+919800000002", "000000")


def test_clear_hold_is_tried_once_a_pin_is_never_resent(fake, no_sleep):
    fake.handle("POST", f"{V1}/station/hold/clear", lambda h, b, q: problem(503, "service-unavailable"))
    with pytest.raises(BoxUnreachable):
        make(fake).clear_hold("+919800000002", "135792")
    assert len(calls(fake, "/station/hold/clear")) == 1
    assert no_sleep == []


def test_clear_hold_with_no_answer_is_box_unreachable_after_one_attempt():
    class Down:
        n = 0

        def request(self, *a, **k):
            Down.n += 1
            raise errors.TransportError("timed out")

    with pytest.raises(BoxUnreachable):
        UnisembleClient(BOX, KEY, transport=Down()).clear_hold("+919800000002", "135792")
    assert Down.n == 1


# ── retries and busy ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("path, call", [
    ("/blocks/request", lambda c: c.request_block(10, "M")),
    ("/blocks/promote", lambda c: c.promote_block(1, 2)),
    ("/reports", lambda c: c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")])),
])
def test_retried_calls_reuse_their_body_and_give_up_after_four_attempts(fake, no_sleep, path, call):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}{path}", lambda h, b, q: problem(503, "service-unavailable"))
    with pytest.raises(BoxUnreachable) as e:
        call(c)
    sent = calls(fake, path)
    assert len(sent) == 4
    assert all(s["body"] == sent[0]["body"] for s in sent)  # same request id every time
    assert no_sleep == [1.0, 2.0, 4.0]
    assert "4 attempts" in e.value.detail


def test_retry_recovers_and_honours_retry_after_capped(fake, no_sleep):
    answers = iter([
        (*problem(409, "pairing-syncing"), {"Retry-After": "30"}),
        (200, {"outcome": "SATISFIED"}),
    ])
    fake.handle("POST", f"{V1}/blocks/promote", lambda h, b, q: next(answers))
    make(fake).promote_block(1, 2)
    assert no_sleep == [5.0]


def test_no_answer_is_retried_then_box_unreachable(fake):
    class Down:
        n = 0

        def request(self, *a, **k):
            Down.n += 1
            raise errors.TransportError("connection refused")

    c = UnisembleClient(BOX, KEY, transport=Down())
    with pytest.raises(BoxUnreachable) as e:
        c.request_block(10, "M")
    assert Down.n == 4
    assert "connection refused" in e.value.detail


def test_a_second_call_while_one_retries_raises_client_busy_and_sends_nothing(fake, monkeypatch):
    c = logged_in(fake)
    inside = threading.Event()
    release = threading.Event()

    def slow(_wait):
        inside.set()
        release.wait(5)

    monkeypatch.setattr(client_mod, "_sleep", slow)
    fake.handle("POST", f"{V1}/reports", lambda h, b, q: problem(503, "service-unavailable"))
    worker = threading.Thread(target=lambda: pytest.raises(BoxUnreachable, c.report, [Module("Q", "70B3D5A00001", True, batch_id="S5A01")]))
    worker.start()
    assert inside.wait(5)
    before = len(fake.calls)
    for attempt in (lambda: c.request_block(10, "M"), lambda: c.logout(), lambda: c.clear_hold("+91", "123456")):
        with pytest.raises(ClientBusy):
            attempt()
    assert len(fake.calls) == before
    release.set()
    worker.join(5)
    # ready again once the call has finished
    fake.handle("POST", f"{V1}/blocks/request", lambda h, b, q: (201, {"block_id": 1, "range_start": "000000000000", "range_end": "000000000009", "size": 10}))
    assert c.request_block(10, "M").block_id == 1


def test_all_errors_derive_from_unisemble_error():
    for cls in (ClientBusy, BoxUnreachable, PinChangeRequired, WrongPin, AccountLocked, NotLoggedIn, SessionExpired, Refused):
        assert issubclass(cls, errors.UnisembleError)
    assert issubclass(InvalidMacError, ValueError)
    assert issubclass(InvalidBatchIdError, ValueError)


def test_public_surface_is_the_8_0_surface():
    import unisemble_client as u
    assert u.__version__ == "8.0.0"
    assert "InvalidBatchIdError" in u.__all__
    assert "Rejected" in u.__all__ and "OriginalRecord" in u.__all__
    assert "User" in u.__all__
    for gone in ("Gate", "VerifyEntry", "BatchModule", "DeviceIO", "CentralDegradedWarning", "StationStatus"):
        assert not hasattr(u, gone)
    for gone in ("verify", "commit_batch", "heartbeat", "station_status", "raise_hold", "trace", "operator_login"):
        assert not hasattr(UnisembleClient, gone)


# ── 7.0.0: batch_id is required on every module ────────────────────────────────────────
def test_s1_a_module_without_batch_id_raises_before_anything_is_sent_and_the_client_is_not_busy(fake):
    c = logged_in(fake)
    with pytest.raises(InvalidBatchIdError) as e:
        c.report([Module("Q-OK", "70B3D5A00001", True, batch_id="S5A01"), Module("Q-NONE", "70B3D5A00002", True)])
    assert str(e.value) == "Module Q-NONE: batch_id is required"
    assert calls(fake, "/reports") == []
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted"]))
    assert c.report([Module("Q", "70B3D5A00001", True, batch_id="S5A01")]).accepted


def test_s2_batch_id_is_stripped_then_must_be_1_to_64_printable_ascii(fake):
    c = logged_in(fake)
    fake.handle("POST", f"{V1}/reports", answer_with(["accepted"]))
    c.report([Module("Q", "70B3D5A00001", True, batch_id="  S5A01  ")])
    assert calls(fake, "/reports")[0]["body"]["modules"][0]["batch_id"] == "S5A01"
    for bad, msg in [
        ("", "Module Q: batch_id is required"),
        ("   ", "Module Q: batch_id is required"),
        ("S" * 65, "Module Q: batch_id must be 1 to 64 printable ASCII characters, got " + repr("S" * 65)),
        ("S5A\t01", "Module Q: batch_id must be 1 to 64 printable ASCII characters, got 'S5A\\t01'"),
        ("S5Aé1", "Module Q: batch_id must be 1 to 64 printable ASCII characters, got 'S5Aé1'"),
    ]:
        with pytest.raises(InvalidBatchIdError) as e:
            c.report([Module("Q", "70B3D5A00001", True, batch_id=bad)])
        assert str(e.value) == msg
    assert len(calls(fake, "/reports")) == 1
    c.report([Module("Q", "70B3D5A00001", True, batch_id="B" * 64)])
    assert calls(fake, "/reports")[1]["body"]["modules"][0]["batch_id"] == "B" * 64


def test_s3_positional_note_stays_the_note():
    m = Module("Q", "70B3D5A00001", False, "AT test: no RF", batch_id="S5A01")
    assert (m.note, m.batch_id) == ("AT test: no RF", "S5A01")
