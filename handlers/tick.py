"""Scheduled handler: runs once a minute from EventBridge.

Four jobs, in this order:

  1. Advance tank temperatures from the last persisted state to now.
  2. Persist the advanced state, so the next tick can do the same.
  3. Expire grace windows -- release no-shows, free their capacity.
  4. Replan and report which geysers should be heating.

ON STATE, AND WHY IT IS DERIVED
-------------------------------
Temperature is never stored as a current fact. It is stored as a value
taken at a known time -- `temp_c` plus `last_updated_min` -- and every
reader derives the present from those two plus whether power was
available in between.

An outage is then just a stretch where the heating input was zero,
which the cooling model already handles. Recovery needs no special
case: the scheduler finds every tank colder than it expected and
replans from reality. The restoration spike handles itself for the
same reason -- when power returns, every tank in the wing is cold and
every thermostat wants to close at once, which is a larger load event
than the morning rush, and it comes out staggered because the replan
happens under the same cap.

An earlier version of this handler computed all of that and then threw
it away without writing it back. The simulator told the right story
and the deployed system did not, which is the most expensive kind of
bug: the README was wrong rather than the code being obviously broken.

ON GAPS WE CANNOT ACCOUNT FOR
-----------------------------
If more than a few minutes have passed since the last tick, this
Lambda was not running, and we have no evidence that any heating
happened. Rather than assume the plan was followed, the gap is
replayed as an outage: no power, tanks cool. That is the conservative
direction -- it understates readiness, so the scheduler works harder
than strictly necessary instead of promising hot water that isn't
there.

ON EVENTBRIDGE GRANULARITY
--------------------------
A one-minute polling tick is the MVP. The production shape is
EventBridge Scheduler with a one-shot trigger per booking. Polling was
chosen because it has one failure mode instead of N, and because every
trigger has to be idempotent regardless -- some fire into a dead
circuit during an outage and get replayed after it.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from geysergrid.booking import BookingState, ConcurrencyError
from geysergrid.scheduler import Appliance, simulate
from geysergrid.store import DynamoLedger, ScheduleStore

from .common import LOCAL_TZ, clock, now_epoch, now_minute

WING_ID = os.environ.get("WING_ID", "a-block")

# Beyond this many minutes without a tick we stop believing our own
# plan was carried out, and replay the gap as an outage instead.
MAX_TRUSTED_GAP_MIN = int(os.environ.get("MAX_TRUSTED_GAP_MIN", "3"))

# How long after the window closes grace windows can still expire. A
# booking at minute 239 has a grace period running to 244, and without
# this tail the tick would already have stopped looking -- leaving that
# booking un-released for the rest of time.
GRACE_TAIL_MIN = int(os.environ.get("GRACE_TAIL_MIN", "15"))

# Never integrate more than this in one go. Protects against a wildly
# stale timestamp turning into a pointless multi-week calculation.
MAX_COOLING_MIN = 48 * 60


def handler(event: dict[str, Any] = None, _context: Any = None) -> dict[str, Any]:
    ledger = DynamoLedger(ScheduleStore(wing_id=WING_ID))

    # An explicit now_minute in the event wins, so a demo can be stepped
    # through a morning on command. EventBridge never sends it.
    event = event or {}
    simulated_clock = "now_minute" in event
    if simulated_clock:
        now = int(event["now_minute"])
    else:
        now = now_minute(datetime.now(LOCAL_TZ))

    schedule = ledger.read()

    # Outside the scheduling window there is nothing to expire, and
    # saying so matters. The tick fires every minute around the clock,
    # so at 19:18 it computes minute 770 against a 0-240 window. An
    # earlier version concluded every booking's grace period had lapsed
    # and released the lot; admission control then kept evaluating an
    # empty wing and accepting bookings it should have refused.
    if now < 0 or now >= schedule.horizon_min + GRACE_TAIL_MIN:
        return {
            "at": clock(now),
            "window": "closed",
            "note": "outside the scheduling window; no expiry performed",
            "released_no_shows": [],
            "heating_now": [],
            "load_w": 0.0,
            "cap_w": schedule.cap_w,
            "cap_respected": True,
            "pending_bookings": len(schedule.bookings),
        }

    if now >= schedule.horizon_min:
        # Scheduling is over, but a booking near the end of the window
        # still has a grace period to run out. Expire, heat nothing.
        return {
            "at": clock(now),
            "window": "closing",
            "note": "past the window; grace periods still expiring",
            "released_no_shows": ledger.expire_grace(now),
            "heating_now": [],
            "load_w": 0.0,
            "cap_w": schedule.cap_w,
            "cap_respected": True,
            "pending_bookings": 0,
        }

    advanced = _advance_state(
        ledger, schedule, now, simulated_clock=simulated_clock
    )
    released = ledger.expire_grace(now)

    schedule = ledger.read()
    jobs, draws = schedule.to_jobs_and_draws()

    shadow = [
        Appliance(id=a.id, tank=a.tank, temp_c=a.temp_c)
        for a in schedule.appliances
    ]
    result = simulate(
        shadow,
        jobs,
        draws,
        cap_w=schedule.cap_w,
        horizon_min=schedule.horizon_min,
        start_min=now,
    )

    heating_now = [
        a.id for a in schedule.appliances if result.heating[a.id][0]
    ] if result.heating and result.power_trace_w else []

    load_w = result.power_trace_w[0] if result.power_trace_w else 0.0

    waiting = [
        b.id
        for b in schedule.bookings
        if b.state in {BookingState.BOOKED, BookingState.CONFIRMED}
        and b.slot_min >= now
    ]

    return {
        "at": clock(now),
        "window": "open",
        "state_advanced": advanced,
        "released_no_shows": released,
        "heating_now": heating_now,
        "load_w": load_w,
        "cap_w": schedule.cap_w,
        "cap_respected": result.cap_respected(),
        "pending_bookings": len(waiting),
        "missed_deadlines": [
            {"room": r, "at": clock(m)} for r, m in result.missed_deadlines
        ],
    }


def _advance_state(
    ledger: DynamoLedger,
    schedule,
    now: int,
    *,
    simulated_clock: bool = False,
) -> dict[str, Any]:
    """Integrate every tank from its last known state up to `now`, and persist.

    `simulated_clock` says the caller is driving time rather than the
    wall clock -- stepping a morning for a demo. The two notions of
    elapsed time then disagree (thirty window-minutes pass while one
    real second does), and the simulated one has to win, or stepping
    the demo advances nothing. In production nothing sets it and real
    time is the authority, which is the behaviour that makes overnight
    cooling correct.

    Returns a small summary so the behaviour is visible when stepping
    by hand.
    """
    last = schedule.last_updated_min
    last_at = schedule.last_updated_at
    stamp = now_epoch()

    if last is None:
        # No reading yet, so there is nothing to measure *from* -- but
        # skipping the advance entirely made the first click after a
        # reset silently do nothing, and you had to press twice.
        #
        # A wing with no reading has been sitting at its initial
        # temperature since the window opened, so that is where the
        # integration starts.
        last = 0
        last_at = stamp - max(0, now) * 60

    window_gap = now - last

    # Real elapsed time is the authority, because window minutes repeat
    # every day. Monday 07:30 and Tuesday 07:30 are both minute 60, so
    # a purely relative gap says "no time has passed" and the tanks
    # never cool overnight.
    if simulated_clock:
        real_gap = window_gap
    elif last_at is not None:
        real_gap = (stamp - last_at) // 60
    else:
        real_gap = window_gap

    live = [
        Appliance(id=a.id, tank=a.tank, temp_c=a.temp_c)
        for a in schedule.appliances
    ]

    # Two very different reasons for a gap, and they deserve opposite
    # treatment.
    #
    # Production: the tick fires every minute, so a gap means we were
    # not running. There is no evidence any heating happened, and
    # assuming our plan was carried out would be inventing it.
    #
    # A driven clock: the caller deliberately moved time forward. The
    # gap is intentional, the plan for those minutes is knowable, and
    # simulating them is exactly right. Treating a deliberate jump as
    # an outage froze every tank at its starting temperature while the
    # power trace cheerfully showed the elements running.
    if simulated_clock:
        trusted = window_gap > 0
    else:
        trusted = (
            0 < window_gap <= MAX_TRUSTED_GAP_MIN
            and abs(real_gap - window_gap) <= 1
        )

    if trusted:
        # Draws come only from actual check-ins. A BOOKED student may
        # never arrive, and emptying their tank in persisted state
        # records a shower that did not happen -- which matters because
        # this runs before grace expiry discovers the no-show.
        jobs, draws = schedule.to_jobs_and_draws(actual_only=True)
        simulate(
            live,
            jobs,
            draws,
            cap_w=schedule.cap_w,
            horizon_min=now,
            start_min=last,
        )
    else:
        # We have no evidence any heating happened across this gap --
        # either the tick was not running, or a day has turned over.
        # Cool for the real elapsed time and claim no heating.
        #
        # But a shower that was recorded DID happen, whether or not we
        # were awake to watch it. Losing it here was a real bug: a
        # check-in at 07:31 followed by a missed tick until 07:40 left
        # the tank at 59.7 C in the persisted state, as though the
        # student had never turned the tap. Cooling is a guess about
        # the gap; a check-in is evidence from it, and evidence wins.
        cooling_min = max(0, min(real_gap, MAX_COOLING_MIN))
        _, actual_draws = schedule.to_jobs_and_draws(actual_only=True)
        in_gap = sorted(
            (d for d in actual_draws if last < d.minute <= now),
            key=lambda d: d.minute,
        )

        if window_gap > 0 and in_gap:
            # Missed ticks inside one window: the recorded minutes are
            # meaningful, so cool up to each draw, apply it, continue.
            # Scaled in case real elapsed time and window minutes
            # disagree.
            scale = cooling_min / window_gap
            by_id = {a.id: a for a in live}
            cursor = last
            for draw in in_gap:
                span = max(0, draw.minute - cursor) * scale
                for appliance in live:
                    appliance.temp_c = appliance.tank.step(
                        appliance.temp_c, seconds=span * 60, heating=False
                    )
                target = by_id.get(draw.appliance_id)
                if target is not None:
                    target.temp_c = target.tank.draw(
                        target.temp_c, draw.litres
                    )
                cursor = draw.minute
            tail = max(0, now - cursor) * scale
            for appliance in live:
                appliance.temp_c = appliance.tank.step(
                    appliance.temp_c, seconds=tail * 60, heating=False
                )
        else:
            # A day has turned over, or nothing was recorded. Window
            # minutes carry no information across that boundary, so
            # cool for the real elapsed time and claim nothing else.
            for appliance in live:
                appliance.temp_c = appliance.tank.step(
                    appliance.temp_c, seconds=cooling_min * 60, heating=False
                )

    updated = schedule.copy()
    by_id = {a.id: a for a in live}
    for appliance in updated.appliances:
        appliance.temp_c = by_id[appliance.id].temp_c
    updated.last_updated_min = now
    updated.last_updated_at = stamp
    if simulated_clock:
        updated.demo_now_min = now

    try:
        ledger.commit(updated, if_version=schedule.version)
    except ConcurrencyError:
        # Someone booked while we were integrating. Their write carried
        # the older temperatures forward; the next tick will pick the
        # work up from there. Losing one minute of integration is
        # cheaper and safer than clobbering a booking.
        return {
            "from": clock(last),
            "to": clock(now),
            "minutes": window_gap,
            "persisted": False,
            "reason": "lost race with a booking; will catch up next tick",
        }

    return {
        "from": clock(last),
        "to": clock(now),
        "minutes": window_gap,
        "real_minutes": real_gap,
        "persisted": True,
        "assumed_outage": not trusted,
        "temps_c": {a.id: round(a.temp_c, 1) for a in updated.appliances},
    }
