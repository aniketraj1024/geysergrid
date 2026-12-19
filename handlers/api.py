"""HTTP API handler.

Routes:
    POST /wing                      create the wing (idempotent-ish)
    GET  /wing                      current state + power forecast
    POST /bookings                  {user, room, at:"07:45"}
    POST /bookings/{id}/confirm     answer the pre-slot ping
    POST /bookings/{id}/checkin     QR scanned at the door

The booking route is the one worth reading. It runs admission control
before writing, and when it refuses it returns a concrete alternative
rather than just "no" -- which is the difference between this and a
calendar.
"""

from __future__ import annotations

import os
from typing import Any

from geysergrid.booking import (
    BookingConflict,
    BookingState,
    ConcurrencyError,
    cooled_view,
)
from geysergrid.scheduler import DEFAULT_CAP_W, Appliance, simulate
from geysergrid.store import DynamoLedger, ScheduleStore
from geysergrid.thermal import Tank

from .common import (
    body_of,
    clock,
    effective_now,
    minutes_until_planning_start,
    now_epoch,
    now_minute,
    parse_hhmm,
    response,
)

# Never extrapolate staleness further than this in one read.
MAX_READ_COOLING_MIN = 48 * 60

WING_ID = os.environ.get("WING_ID", "a-block")
ROOMS = int(os.environ.get("ROOMS", "12"))
CAP_W = float(os.environ.get("CAP_W", DEFAULT_CAP_W))
GEYSER_W = float(os.environ.get("GEYSER_W", "2000"))
TANK_LITRES = float(os.environ.get("TANK_LITRES", "15"))

# Shared secret for the destructive route. Reset exists for demos, but
# it wipes the whole wing and the API is deliberately unauthenticated
# for everything else -- so this one route gets a door on it. An empty
# token disables reset entirely rather than leaving it open, because
# "misconfigured" should fail closed.
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


def _ledger() -> DynamoLedger:
    return DynamoLedger(ScheduleStore(wing_id=WING_ID))


def _now_for(schedule) -> int:
    """The wing's clock: pinned if a demo is driving it, else real time.

    One clock for bookings, check-in and the forecast. Two clocks is
    how you end up refusing a check-in because the wall says 16:38
    while the wing is being stepped through 07:30.
    """
    if schedule.demo_now_min is not None:
        return schedule.demo_now_min
    return now_minute()


def _current_view(schedule):
    """What this request should see, given how stale the store is.

    Between ticks -- and especially outside the scheduling window,
    where there are no ticks at all -- the persisted temperatures lag
    real time. Admission control and the board both need the present,
    not the last thing written down.
    """
    # A pinned demo clock means the tick is driving time by hand, so
    # wall-clock staleness is not a thing that is happening.
    if schedule.last_updated_at is None or schedule.demo_now_min is not None:
        return schedule
    elapsed = (now_epoch() - schedule.last_updated_at) / 60.0
    return cooled_view(schedule, min(elapsed, MAX_READ_COOLING_MIN))


def _default_appliances() -> list[Appliance]:
    tank = Tank(volume_l=TANK_LITRES, power_w=GEYSER_W)
    return [
        Appliance(id=f"room-{i:02d}", tank=tank, temp_c=22.0)
        for i in range(ROOMS)
    ]


def handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    route = event.get("routeKey") or ""
    method, _, path = route.partition(" ")
    params = event.get("pathParameters") or {}

    # The $default route reports routeKey "$default" rather than
    # "VERB /path", so fall back to what the request actually was.
    if route == "$default" or not path:
        http = (event.get("requestContext") or {}).get("http") or {}
        method = http.get("method", method)
        path = http.get("path", path)
        route = f"{method} {path}"

    try:
        if method == "OPTIONS":
            return response(204, {})
        if route == "POST /wing":
            return create_wing()
        if route == "GET /wing":
            return wing_state()
        if route == "DELETE /wing":
            return reset_wing(event)
        if route == "POST /bookings":
            return create_booking(body_of(event))
        if route == "POST /tick":
            return run_tick(event)
        if path == "/bookings/{id}/confirm":
            return set_state(params.get("id", ""), BookingState.CONFIRMED)
        if path == "/bookings/{id}/checkin":
            return check_in(params.get("id", ""))
        return response(404, {"error": f"no route for {route!r}"})
    except KeyError as exc:
        return response(404, {"error": str(exc)})
    # BookingConflict subclasses ValueError, so it has to be caught
    # first or it is reported as a 400 bad request rather than a 409
    # conflict -- "your request is malformed" instead of "that room is
    # taken", which sends the caller looking at their own payload.
    except BookingConflict as exc:
        return response(409, {"accepted": False, "reason": str(exc)})
    except ValueError as exc:
        return response(400, {"error": str(exc)})
    except ConcurrencyError as exc:
        # The caller should simply try again; the state they were
        # working from is gone, not broken.
        return response(409, {"error": str(exc), "retryable": True})


def create_wing() -> dict[str, Any]:
    store = ScheduleStore(wing_id=WING_ID)
    try:
        schedule = store.create_wing(_default_appliances(), cap_w=CAP_W)
    except ConcurrencyError:
        return response(200, {"created": False, "reason": "wing exists"})
    return response(
        201,
        {
            "created": True,
            "wing": WING_ID,
            "rooms": len(schedule.appliances),
            "cap_w": schedule.cap_w,
            "concurrent_geysers": int(schedule.cap_w // GEYSER_W),
        },
    )


def reset_wing(event: dict[str, Any]) -> dict[str, Any]:
    """Delete the wing so POST /wing can recreate it clean.

    For demos and testing. Bookings pile up across experiments and
    quietly change what admission control decides, which makes every
    later result hard to interpret.

    Guarded by a shared secret: everything else here is read-or-append
    and survives being poked at, but this route destroys the wing, and
    a public URL that wipes your demo mid-recording is a bad afternoon.
    """
    if not ADMIN_TOKEN:
        return response(
            403,
            {"error": "reset is disabled; no ADMIN_TOKEN configured"},
        )

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if headers.get("x-admin-token") != ADMIN_TOKEN:
        return response(403, {"error": "x-admin-token missing or incorrect"})

    existed = ScheduleStore(wing_id=WING_ID).delete_wing()
    return response(200, {"deleted": existed, "wing": WING_ID})


def create_booking(payload: dict[str, Any]) -> dict[str, Any]:
    user = payload.get("user")
    room = payload.get("room")
    at = payload.get("at")
    if not (user and room and at):
        raise ValueError("user, room and at are required")

    slot = parse_hhmm(at) if isinstance(at, str) else int(at)
    ledger = _ledger()
    # The room is part of the identity. Without it, the same person
    # asking for two different rooms at the same minute produces one
    # id, and the second request returns success describing a room the
    # database does not hold.
    booking_id = f"{user}-{room}-{slot}"

    # Admission control plans from the current minute, not from the
    # start of the window -- otherwise at 07:30 it would cheerfully
    # spend the heating minutes between 06:30 and 07:30 that have
    # already gone by.
    stored = ledger.read()
    raw_now = _now_for(stored)
    now = effective_now(raw_now, stored.horizon_min)

    # Inside the window, cool to now. Outside it, we are planning for
    # the *next* window, so cool through to when that one opens --
    # tonight's temperature is not tomorrow morning's starting state.
    stale = None
    if stored.demo_now_min is None and not (0 <= raw_now < stored.horizon_min):
        stale = minutes_until_planning_start(stored.last_updated_at)

    accepted, schedule = ledger.book(
        user, room, slot, booking_id=booking_id, now_min=now,
        stale_minutes=stale,
    )

    if accepted and schedule is not None:
        return response(
            201,
            {
                "accepted": True,
                "booking_id": booking_id,
                "room": room,
                "at": clock(slot),
                "version": schedule.version,
            },
        )

    # Refused. Say when it would work instead.
    alternative = ledger.nearest_feasible_slot(
        user, room, slot, now_min=now, stale_minutes=stale
    )
    return response(
        409,
        {
            "accepted": False,
            "reason": "the wing cannot heat that many tanks by then",
            "requested": clock(slot),
            "nearest_feasible": clock(alternative) if alternative else None,
        },
    )


def set_state(booking_id: str, state: BookingState) -> dict[str, Any]:
    schedule = _ledger().set_state(booking_id, state)
    return response(
        200, {"booking_id": booking_id, "state": state.value,
              "version": schedule.version}
    )


def check_in(booking_id: str) -> dict[str, Any]:
    ledger = _ledger()
    now = _now_for(ledger.read())
    schedule = ledger.check_in(booking_id, now)
    return response(
        200,
        {
            "booking_id": booking_id,
            "state": BookingState.CHECKED_IN.value,
            "at": clock(now),
            "version": schedule.version,
        },
    )


def wing_state() -> dict[str, Any]:
    """Everything the board needs in one call.

    Includes a forward simulation from current tank state, which is
    what lets the board draw the power forecast rather than only the
    history. Recomputed on every request from actual temperatures --
    never read from a stored plan, because a stored plan goes stale the
    moment anything unexpected happens.
    """
    schedule = _current_view(_ledger().read())
    jobs, draws = schedule.to_jobs_and_draws()
    now = _now_for(schedule)
    forecast_from = effective_now(now, schedule.horizon_min)

    # The forecast runs from now forward. Replaying the morning from
    # minute zero would show a plan that has already partly happened,
    # which is a different and much less useful chart.
    result = simulate(
        [Appliance(id=a.id, tank=a.tank, temp_c=a.temp_c)
         for a in schedule.appliances],
        jobs,
        draws,
        cap_w=schedule.cap_w,
        horizon_min=schedule.horizon_min,
        start_min=forecast_from,
    )

    return response(
        200,
        {
            "wing": WING_ID,
            "now": clock(now),
            "now_minute": now,
            "forecast_from": clock(forecast_from),
            "forecast_from_minute": forecast_from,
            "cap_w": schedule.cap_w,
            "peak_w": result.peak_w,
            "cap_respected": result.cap_respected(),
            "energy_kwh": round(result.energy_kwh, 2),
            "version": schedule.version,
            "rooms": [
                {
                    "id": a.id,
                    "temp_c": round(a.temp_c, 1),
                    "setpoint_c": a.tank.setpoint_c,
                }
                for a in schedule.appliances
            ],
            "bookings": [
                {
                    "id": b.id,
                    "user": b.user,
                    "room": b.appliance_id,
                    "at": clock(b.slot_min),
                    "slot_minute": b.slot_min,
                    "state": b.state.value,
                    "checked_in_at": (
                        clock(b.checked_in_min)
                        if b.checked_in_min is not None
                        else None
                    ),
                }
                for b in schedule.bookings
            ],
            "power_trace_w": result.power_trace_w,
            "missed_deadlines": [
                {"room": r, "at": clock(m)} for r, m in result.missed_deadlines
            ],
        },
    )


def run_tick(event: dict[str, Any]) -> dict[str, Any]:
    """Drive the minute tick by hand.

    EventBridge fires this every minute on its own. This route exists
    so a demo can step a whole morning in a few seconds -- the rush is
    at 07:30 and nobody records a video at 07:30. Guarded by the same
    admin token as reset, because it mutates persisted state.
    """
    if not ADMIN_TOKEN:
        return response(403, {"error": "tick route disabled; no ADMIN_TOKEN"})

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if headers.get("x-admin-token") != ADMIN_TOKEN:
        return response(403, {"error": "x-admin-token missing or incorrect"})

    from .tick import handler as tick_handler

    payload = body_of(event)
    tick_event = {}
    if "now_minute" in payload:
        tick_event["now_minute"] = int(payload["now_minute"])
    return response(200, tick_handler(tick_event, None))
