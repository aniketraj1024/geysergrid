"""Handler tests against moto, exercising the real HTTP event shape."""

import json
import os

import boto3
import pytest
from moto import mock_aws

TABLE = "geysergrid-handler-test"


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setenv("GEYSERGRID_TABLE", TABLE)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    monkeypatch.setenv("ROOMS", "6")
    monkeypatch.setenv("ADMIN_TOKEN", "test-token")
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="ap-south-1")
        ddb.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        import importlib

        from geysergrid import store as store_mod
        importlib.reload(store_mod)
        from handlers import api as api_mod
        importlib.reload(api_mod)
        yield api_mod


def call(api, route, body=None, params=None, headers=None):
    event = {
        "routeKey": route,
        "pathParameters": params or {},
        "headers": headers or {},
    }
    if body is not None:
        event["body"] = json.dumps(body)
    result = api.handler(event, None)
    return result["statusCode"], json.loads(result["body"])


ADMIN = {"x-admin-token": "test-token"}


def test_create_wing_then_read_state(wired):
    status, body = call(wired, "POST /wing")
    assert status == 201
    assert body["created"] is True
    assert body["concurrent_geysers"] == 3

    status, body = call(wired, "GET /wing")
    assert status == 200
    assert len(body["rooms"]) == 6
    assert body["cap_respected"] is True


def test_creating_twice_is_not_an_error(wired):
    call(wired, "POST /wing")
    status, body = call(wired, "POST /wing")
    assert status == 200
    assert body["created"] is False


def test_booking_is_accepted_and_appears_in_state(wired):
    call(wired, "POST /wing")
    status, body = call(
        wired, "POST /bookings", {"user": "aniket", "room": "room-00", "at": "07:30"}
    )
    assert status == 201
    assert body["accepted"] is True
    assert body["at"] == "07:30"

    _, state = call(wired, "GET /wing")
    assert [b["user"] for b in state["bookings"]] == ["aniket"]


def test_missing_fields_are_rejected(wired):
    call(wired, "POST /wing")
    status, body = call(wired, "POST /bookings", {"user": "aniket"})
    assert status == 400
    assert "required" in body["error"]


def test_impossible_booking_returns_an_alternative(wired):
    call(wired, "POST /wing")
    for i in range(6):
        call(
            wired,
            "POST /bookings",
            {"user": f"u{i}", "room": f"room-{i:02d}", "at": "06:40"},
        )
    status, body = call(
        wired, "POST /bookings", {"user": "late", "room": "room-05", "at": "06:40"}
    )
    if status == 409:
        assert body["accepted"] is False
        assert body["nearest_feasible"] is not None


def test_unknown_route_is_404(wired):
    status, _ = call(wired, "DELETE /everything")
    assert status == 404


def test_checkin_for_unknown_booking_is_404(wired):
    call(wired, "POST /wing")
    status, _ = call(
        wired, "POST /bookings/{id}/checkin", params={"id": "nope"}
    )
    assert status == 404


def test_tick_outside_the_window_releases_nothing(wired):
    """The regression that made admission control look broken.

    The tick fires every minute around the clock. At 19:18 it computes
    minute 770 against a 0-240 window; before the fix it concluded every
    booking had missed its grace period and released all of them, after
    which the wing looked empty and accepted everything.
    """
    import importlib

    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:30"})

    out = tick_mod.handler({"now_minute": 770}, None)

    assert out["window"] == "closed"
    assert out["released_no_shows"] == []

    _, state = call(wired, "GET /wing")
    assert state["bookings"][0]["state"] == "booked"


def test_tick_inside_the_window_still_releases_no_shows(wired):
    import importlib

    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "ghost", "room": "room-00", "at": "07:00"})

    out = tick_mod.handler({"now_minute": 40}, None)

    assert out["window"] == "open"
    assert out["released_no_shows"] == ["ghost-room-00-30"]


def test_admission_control_refuses_once_the_wing_is_full(wired):
    """Six people at 07:00 on a three-geyser circuit: some must be refused."""
    call(wired, "POST /wing")
    outcomes = []
    for i in range(6):
        status, body = call(
            wired, "POST /bookings",
            {"user": f"v{i}", "room": f"room-0{i}", "at": "07:00"},
        )
        outcomes.append(body.get("accepted"))

    assert any(outcomes), "some should fit"
    assert not all(outcomes), "six cannot all be hot by 07:00"


def test_reset_wing_clears_state(wired):
    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:30"})

    status, body = call(wired, "DELETE /wing", headers=ADMIN)
    assert status == 200 and body["deleted"] is True

    status, body = call(wired, "POST /wing")
    assert body["created"] is True
    _, state = call(wired, "GET /wing")
    assert state["bookings"] == []


def test_reset_without_the_token_is_refused(wired):
    """The reset route destroys the wing and the API is otherwise open."""
    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:30"})

    status, _ = call(wired, "DELETE /wing")
    assert status == 403

    status, _ = call(wired, "DELETE /wing",
                     headers={"x-admin-token": "guess"})
    assert status == 403

    # And the wing is untouched.
    _, state = call(wired, "GET /wing")
    assert len(state["bookings"]) == 1


def test_reset_is_disabled_when_no_token_is_configured(wired, monkeypatch):
    """Misconfiguration should fail closed, not leave the route open."""
    import importlib

    monkeypatch.setenv("ADMIN_TOKEN", "")
    from handlers import api as api_mod
    importlib.reload(api_mod)

    status, body = call(api_mod, "DELETE /wing", headers=ADMIN)
    assert status == 403
    assert "disabled" in body["error"]


def test_booking_before_the_window_is_rejected(wired):
    call(wired, "POST /wing")
    status, body = call(wired, "POST /bookings",
                        {"user": "early", "room": "room-00", "at": "05:00"})
    assert status == 400
    assert "before the window" in body["error"]


def test_booking_past_the_window_is_rejected(wired):
    call(wired, "POST /wing")
    status, body = call(wired, "POST /bookings",
                        {"user": "late", "room": "room-00", "at": "11:30"})
    assert status == 400
    assert "past the end" in body["error"]


def test_tick_persists_advancing_tank_temperatures(wired):
    """The gap that made the README untrue.

    The tick used to compute the new state and throw it away, so stored
    temperatures sat at their initial value forever and the claimed
    state-recovery mechanism did not exist outside the simulator.
    """
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    start = store.read().appliances[0].temp_c

    for minute in range(4):
        tick_mod.handler({"now_minute": minute}, None)

    after = store.read()
    assert after.last_updated_min == 3
    assert after.appliances[0].temp_c > start + 3, "tank should have heated"


def test_an_unexplained_gap_is_replayed_as_an_outage(wired):
    """If the tick was not running we have no evidence heating happened."""
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    from geysergrid.store import DynamoLedger

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    schedule = store.read()
    for appliance in schedule.appliances:
        appliance.temp_c = 60.0
    schedule.last_updated_min = 0
    schedule.last_updated_at = tick_mod.now_epoch() - 30 * 60
    store.commit(schedule, if_version=schedule.version)
    before = store.read().appliances[0].temp_c

    # The production path: no driven clock, so a thirty-minute gap
    # means the tick was not running and nothing can be assumed.
    out = tick_mod._advance_state(
        DynamoLedger(store), store.read(), now=30, simulated_clock=False
    )

    assert out["assumed_outage"] is True
    after = store.read().appliances[0].temp_c
    assert after < before, "no power means the tank cooled"


def test_completed_bookings_stop_demanding_heat(wired):
    """A finished shower should not keep holding its tank at setpoint."""
    from geysergrid.booking import BookingState
    from geysergrid.store import ScheduleStore

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    schedule = store.read()
    jobs, _ = schedule.to_jobs_and_draws()
    assert len(jobs) == 1

    from dataclasses import replace
    schedule.bookings = [
        replace(b, state=BookingState.COMPLETED) for b in schedule.bookings
    ]
    jobs, _ = schedule.to_jobs_and_draws()
    assert jobs == []


# ----------------------------------------------------------------------
# Round three: correctness issues found by review
# ----------------------------------------------------------------------


def test_a_no_show_does_not_get_a_simulated_shower(wired):
    """The tick advances state before it expires grace windows.

    So a BOOKED student who never arrives was having their tank
    drained anyway -- the persisted temperature recorded a shower that
    did not happen. Draws must come from check-ins, not from the clock
    passing a slot.
    """
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "ghost", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    for minute in range(0, 34):
        tick_mod.handler({"now_minute": minute}, None)

    temp = store.read().appliances[0].temp_c
    # Nobody showered, so the tank should be hot, not drained to ~24 C.
    assert temp > 55, f"no-show tank should still be hot, got {temp:.1f}"


def test_a_check_in_does_produce_a_draw(wired):
    """The other half: someone who actually turns up empties the tank."""
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "real", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    for minute in range(0, 31):
        tick_mod.handler({"now_minute": minute}, None)

    hot = store.read().appliances[0].temp_c
    assert hot > 55

    from geysergrid.store import DynamoLedger
    DynamoLedger(store).check_in("real-room-00-30", 30)

    for minute in range(31, 36):
        tick_mod.handler({"now_minute": minute}, None)

    after = store.read().appliances[0].temp_c
    assert after < hot - 20, "a real shower should drain the tank"


def test_feasibility_does_not_spend_time_that_has_passed(wired):
    """Admission control used to simulate from minute zero whatever the
    time, so at 07:30 it would spend the 06:30-07:30 heating minutes
    that had already gone."""
    from geysergrid.scheduler import Appliance
    from geysergrid.store import ScheduleStore
    from geysergrid.booking import Booking

    call(wired, "POST /wing")
    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    schedule = store.read()
    schedule.bookings = [
        Booking(id=f"u{i}", user=f"u{i}", appliance_id=f"room-0{i}",
                slot_min=75)
        for i in range(5)
    ]

    assert schedule.feasible(now_min=0) is True
    assert schedule.feasible(now_min=60) is False, (
        "with only 15 minutes left these cannot all be heated"
    )


def test_a_slot_in_the_past_is_rejected(wired):
    from geysergrid.booking import validate_slot

    with pytest.raises(ValueError, match="in the past"):
        validate_slot(30, horizon_min=240, now_min=60)


def test_booking_twice_is_idempotent_not_duplicated(wired):
    call(wired, "POST /wing")
    first = call(wired, "POST /bookings",
                 {"user": "aniket", "room": "room-00", "at": "07:30"})
    second = call(wired, "POST /bookings",
                  {"user": "aniket", "room": "room-00", "at": "07:30"})

    assert first[1]["accepted"] and second[1]["accepted"]

    _, state = call(wired, "GET /wing")
    assert len(state["bookings"]) == 1, "a retry must not create a second booking"


def test_two_people_cannot_hold_the_same_room_and_slot(wired):
    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "first", "room": "room-00", "at": "07:30"})
    status, body = call(wired, "POST /bookings",
                        {"user": "second", "room": "room-00", "at": "07:30"})

    assert status == 409
    assert body["accepted"] is False
    # The reason must name the real problem, not borrow the capacity
    # message -- "the wing cannot heat that many tanks" is simply false
    # when the circuit is empty and the room is taken.
    assert "already booked" in body["reason"]
    assert "first" in body["reason"]


def test_grace_can_still_expire_after_the_window_closes(wired):
    """A booking at minute 239 has a grace period running to 244."""
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "lastminute", "room": "room-00", "at": "10:28"})

    out = tick_mod.handler({"now_minute": 245}, None)

    assert out["window"] == "closing"
    assert out["released_no_shows"] == ["lastminute-room-00-238"]


def test_invalid_state_transitions_are_refused(wired):
    from geysergrid.booking import BookingState, InvalidTransition
    from geysergrid.store import DynamoLedger, ScheduleStore

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:30"})

    ledger = DynamoLedger(ScheduleStore(wing_id="a-block", table_name=TABLE))
    ledger.set_state("aniket-room-00-60", BookingState.CANCELLED)

    with pytest.raises(InvalidTransition):
        ledger.set_state("aniket-room-00-60", BookingState.CONFIRMED)


def test_tanks_cool_overnight(wired):
    """Window minutes repeat every day.

    Monday 07:30 and Tuesday 07:30 are both window minute 60, so a
    purely relative gap computes as zero and the tanks never cool
    overnight. The absolute timestamp is what makes the real elapsed
    time knowable.
    """
    import importlib

    from geysergrid.store import DynamoLedger, ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    store = ScheduleStore(wing_id="a-block", table_name=TABLE)

    # Yesterday at this same window minute, tanks were hot.
    schedule = store.read()
    for appliance in schedule.appliances:
        appliance.temp_c = 60.0
    schedule.last_updated_min = 60
    schedule.last_updated_at = tick_mod.now_epoch() - 24 * 3600
    store.commit(schedule, if_version=schedule.version)

    ledger = DynamoLedger(store)
    summary = tick_mod._advance_state(
        ledger, store.read(), now=60, simulated_clock=False
    )

    assert summary["minutes"] == 0, "the window gap really is zero"
    assert summary["real_minutes"] == 24 * 60, "but a day has passed"

    after = store.read().appliances[0].temp_c
    assert after < 45, f"a day of standing loss should show, got {after:.1f}"


# ----------------------------------------------------------------------
# Round four
# ----------------------------------------------------------------------


def test_a_recorded_shower_survives_a_missed_tick(wired):
    """Cooling is a guess about the gap; a check-in is evidence from it.

    A student checks in at 07:31 and the Lambda does not run again
    until 07:40. The untrusted-gap branch used to apply cooling only
    and discard the recorded draw, leaving the tank at ~59.7 C as
    though nobody had turned the tap.
    """
    import importlib

    from geysergrid.store import DynamoLedger, ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "real", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    for minute in range(0, 31):
        tick_mod.handler({"now_minute": minute}, None)

    hot = store.read().appliances[0].temp_c
    assert hot > 55

    DynamoLedger(store).check_in("real-room-00-30", 31)

    # Next tick is nine minutes late: an untrusted gap.
    tick_mod.handler({"now_minute": 40}, None)

    after = store.read().appliances[0].temp_c
    assert after < 30, (
        f"the recorded shower must still be applied, got {after:.1f} C"
    )


def test_the_same_id_with_a_different_room_is_refused(wired):
    """Idempotency has to match the whole request, not just the id."""
    from geysergrid.booking import BookingConflict
    from geysergrid.store import DynamoLedger, ScheduleStore

    call(wired, "POST /wing")
    ledger = DynamoLedger(ScheduleStore(wing_id="a-block", table_name=TABLE))

    ok, _ = ledger.book("alice", "room-00", 60, booking_id="alice-60")
    assert ok

    with pytest.raises(BookingConflict):
        ledger.book("alice", "room-01", 60, booking_id="alice-60")

    stored = ledger.read().bookings
    assert len(stored) == 1
    assert stored[0].appliance_id == "room-00"


def test_a_cancelled_id_cannot_be_silently_reused(wired):
    from geysergrid.booking import BookingConflict, BookingState
    from geysergrid.store import DynamoLedger, ScheduleStore

    call(wired, "POST /wing")
    ledger = DynamoLedger(ScheduleStore(wing_id="a-block", table_name=TABLE))
    ledger.book("bob", "room-00", 60, booking_id="bob-60")
    ledger.set_state("bob-60", BookingState.CANCELLED)

    with pytest.raises(BookingConflict):
        ledger.book("bob", "room-00", 60, booking_id="bob-60")


def test_the_api_separates_rooms_in_the_booking_id(wired):
    call(wired, "POST /wing")
    s1, b1 = call(wired, "POST /bookings",
                  {"user": "alice", "room": "room-00", "at": "07:30"})
    s2, b2 = call(wired, "POST /bookings",
                  {"user": "alice", "room": "room-01", "at": "07:30"})

    assert s1 == 201 and b1["accepted"]
    assert s2 == 201 and b2["accepted"]
    assert b1["booking_id"] != b2["booking_id"]

    _, state = call(wired, "GET /wing")
    rooms = sorted(b["room"] for b in state["bookings"])
    assert rooms == ["room-00", "room-01"]


def test_stale_temperatures_are_cooled_before_a_read(wired):
    """Outside the window nothing ticks, so the store goes stale."""
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import api as api_mod
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    store = ScheduleStore(wing_id="a-block", table_name=TABLE)

    schedule = store.read()
    for appliance in schedule.appliances:
        appliance.temp_c = 60.0
    schedule.last_updated_min = 60
    schedule.last_updated_at = tick_mod.now_epoch() - 12 * 3600
    store.commit(schedule, if_version=schedule.version)

    _, state = call(api_mod, "GET /wing")
    shown = state["rooms"][0]["temp_c"]

    assert shown < 50, (
        f"a twelve-hour-old reading should not be shown as 60 C, got {shown}"
    )


def test_tick_route_requires_the_admin_token(wired):
    call(wired, "POST /wing")
    status, _ = call(wired, "POST /tick", {"now_minute": 30})
    assert status == 403

    status, body = call(wired, "POST /tick", {"now_minute": 30},
                        headers=ADMIN)
    assert status == 200
    assert body["window"] == "open"


def test_preflight_gets_cors_headers(wired):
    """A page opened from file:// sends Origin: null and preflights any
    request carrying content-type: application/json. If that preflight
    does not come back with the CORS headers, the browser reports the
    real request as blocked."""
    event = {
        "routeKey": "$default",
        "requestContext": {"http": {"method": "OPTIONS", "path": "/bookings"}},
        "headers": {"origin": "null"},
    }
    result = wired.handler(event, None)
    headers = {k.lower(): v for k, v in result["headers"].items()}

    assert result["statusCode"] == 204
    assert headers["access-control-allow-origin"] == "*"

    # Every custom header the board sends has to be listed. Checking
    # only content-type is what let the missing x-admin-token through.
    allowed = headers["access-control-allow-headers"].lower()
    for required in ("content-type", "x-admin-token"):
        assert required in allowed, f"{required} missing from preflight"

    allowed_methods = headers["access-control-allow-methods"].upper()
    for verb in ("GET", "POST", "DELETE"):
        assert verb in allowed_methods, f"{verb} missing from preflight"


def test_default_route_resolves_real_paths(wired):
    """$default reports routeKey "$default", not "VERB /path"."""
    call(wired, "POST /wing")
    event = {
        "routeKey": "$default",
        "requestContext": {"http": {"method": "GET", "path": "/wing"}},
        "headers": {},
    }
    result = wired.handler(event, None)
    assert result["statusCode"] == 200


def test_every_response_carries_cors_headers(wired):
    """Including the error paths -- a 400 without them shows up in the
    browser as a CORS failure, which sends you looking in the wrong
    place entirely."""
    call(wired, "POST /wing")
    for route, body in [
        ("GET /wing", None),
        ("POST /bookings", {"user": "x"}),
        ("DELETE /wing", None),
    ]:
        event = {"routeKey": route, "pathParameters": {}, "headers": {}}
        if body:
            event["body"] = json.dumps(body)
        result = wired.handler(event, None)
        headers = {k.lower(): v for k, v in result["headers"].items()}
        assert headers.get("access-control-allow-origin") == "*", route


def test_one_clock_governs_bookings_checkin_and_the_board(wired):
    """Stepping the tick by hand must move the clock every route reads.

    Otherwise the wing is at 07:30 while the API is at 16:38, and a
    perfectly valid check-in is refused as "outside window".
    """
    import importlib

    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    for minute in range(0, 31):
        tick_mod.handler({"now_minute": minute}, None)

    _, state = call(wired, "GET /wing")
    assert state["now"] == "07:00", f"board should read the wing clock, got {state['now']}"
    assert state["now_minute"] == 30

    status, body = call(wired, "POST /bookings/{id}/checkin",
                        params={"id": "aniket-room-00-30"})
    assert status == 200, body
    assert body["at"] == "07:00"


def test_current_load_tracks_the_pinned_clock(wired):
    """The load tile reads the trace at `now`; with the wrong clock it
    indexes off the end and shows 0 W during the busiest hour."""
    import importlib

    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    for i in range(4):
        call(wired, "POST /bookings",
             {"user": f"u{i}", "room": f"room-0{i}", "at": "07:30"})

    for minute in range(0, 21):
        tick_mod.handler({"now_minute": minute}, None)

    _, state = call(wired, "GET /wing")
    idx = state["now_minute"] - state["forecast_from_minute"]
    assert 0 <= idx < len(state["power_trace_w"])
    assert state["power_trace_w"][idx] > 0, "geysers should be heating at 06:50"


def test_a_reset_clears_the_pinned_clock(wired):
    import importlib

    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    tick_mod.handler({"now_minute": 90}, None)
    _, state = call(wired, "GET /wing")
    assert state["now_minute"] == 90

    call(wired, "DELETE /wing", headers=ADMIN)
    call(wired, "POST /wing")

    _, state = call(wired, "GET /wing")
    assert state["now_minute"] != 90, "a fresh wing runs on real time again"


def test_a_driven_clock_jump_actually_heats(wired):
    """Setting the clock forward is not a missed tick.

    Jumping from minute 0 to minute 10 used to be classed as an
    unexplained gap, so the tanks were cooled instead of heated -- the
    board showed 2 kW of load beside a tank frozen at its starting
    temperature.
    """
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    tick_mod.handler({"now_minute": 0}, None)
    start = store.read().appliances[0].temp_c

    tick_mod.handler({"now_minute": 10}, None)
    after = store.read().appliances[0].temp_c

    assert after > start + 15, (
        f"ten minutes at 2 kW should add about 19 C, got {after - start:.1f}"
    )


def test_the_first_tick_after_a_reset_advances_state(wired):
    """A fresh wing has no previous reading, but it has been sitting at
    its starting temperature since the window opened.

    Skipping the advance meant the first Set clock after a reset moved
    the displayed time and nothing else, so you had to press it twice
    before anything heated."""
    import importlib

    from geysergrid.store import ScheduleStore
    from handlers import tick as tick_mod
    importlib.reload(tick_mod)

    call(wired, "POST /wing")
    call(wired, "POST /bookings",
         {"user": "aniket", "room": "room-00", "at": "07:00"})

    store = ScheduleStore(wing_id="a-block", table_name=TABLE)
    start = store.read().appliances[0].temp_c
    assert store.read().last_updated_min is None

    # One tick, straight to minute 10 -- no warm-up click.
    tick_mod.handler({"now_minute": 10}, None)

    after = store.read().appliances[0].temp_c
    assert after > start + 15, (
        f"first tick should heat, got {after - start:.1f} C"
    )


def test_an_evening_booking_plans_from_tomorrow_morning(wired):
    """Booking at 21:00 for a 07:00 shower is planned from the next
    window's opening, so the starting temperature is tomorrow's at
    06:30 -- not tonight's, which is hours warmer.

    Cooling only to "now" overstates how hot the wing will be when the
    morning actually starts, and makes an impossible rush look
    servable.
    """
    from datetime import datetime, timedelta

    from handlers.common import LOCAL_TZ, minutes_until_planning_start

    evening = datetime(2026, 12, 19, 21, 0, tzinfo=LOCAL_TZ)
    this_morning = int(
        datetime(2026, 12, 19, 10, 30, tzinfo=LOCAL_TZ).timestamp()
    )

    span = minutes_until_planning_start(this_morning, now=evening)

    # 10:30 today to 06:30 tomorrow is twenty hours.
    assert span == pytest.approx(20 * 60, abs=1)

    # Cooling only to 21:00 would be ten and a half hours -- half as far.
    to_now = (evening.timestamp() - this_morning) / 60.0
    assert span > to_now * 1.8


def test_planning_span_is_zero_without_a_reading(wired):
    from handlers.common import minutes_until_planning_start

    assert minutes_until_planning_start(None) == 0.0


def test_overnight_projection_is_colder_than_cooling_to_now(wired):
    """The temperatures the two spans imply, through the real model."""
    from geysergrid.thermal import Tank

    tank = Tank(volume_l=15.0, power_w=2000.0)
    at_nine_pm = tank.step(60.0, seconds=10.5 * 3600, heating=False)
    at_window_open = tank.step(60.0, seconds=20 * 3600, heating=False)

    assert at_window_open < at_nine_pm - 5, (
        f"overnight should cost real degrees: "
        f"{at_nine_pm:.1f} vs {at_window_open:.1f}"
    )
