"""Run a simulated winter morning in a hostel wing.

    python demo.py            normal morning
    python demo.py --noshow   one person books and never turns up
    python demo.py --outage   power cut at 07:20, restoration staggered

Minute 0 is 06:30. Everything prints to the terminal; the web board
comes later, but this is enough to see whether the scheduler works.
"""

from __future__ import annotations

import argparse

from geysergrid.booking import Ledger, Schedule
from geysergrid.scheduler import Appliance, simulate
from geysergrid.thermal import Tank

# --- the two numbers the whole premise rests on -----------------------
# Replace these with what is actually written on the geyser label and
# the wing's distribution board before quoting any of this.
GEYSER_W = 2000.0        # typical 15 L storage geyser
CIRCUIT_CAP_W = 7360.0   # 230 V * 32 A wing feeder -> three geysers at once
# ----------------------------------------------------------------------

START_HOUR, START_MIN = 6, 30
HORIZON = 180  # 06:30 -> 09:30


def clock(minute: int) -> str:
    total = START_HOUR * 60 + START_MIN + minute
    return f"{total // 60:02d}:{total % 60:02d}"


def to_minute(hhmm: str) -> int:
    hh, mm = (int(part) for part in hhmm.split(":"))
    return hh * 60 + mm - (START_HOUR * 60 + START_MIN)


def build_wing(n_rooms: int = 12) -> list[Appliance]:
    tank = Tank(volume_l=15.0, power_w=GEYSER_W, setpoint_c=60.0,
                ambient_c=18.0, inlet_c=15.0)
    return [
        Appliance(id=f"room-{i:02d}", tank=tank, temp_c=22.0)
        for i in range(n_rooms)
    ]


REQUESTS = [
    ("aniket", "07:00"), ("rahul", "07:15"), ("priya", "07:15"),
    ("dev", "07:30"), ("sana", "07:30"), ("karan", "07:30"),
    ("meera", "07:45"), ("arjun", "07:45"), ("nisha", "08:00"),
    ("vikram", "08:00"), ("tara", "08:15"), ("ishaan", "08:30"),
]


def naive_baseline(
    slots: list[int], tank: Tank, start_temp: float, horizon: int
) -> list[float]:
    """What happens today, with no system at all.

    Everyone flips their own switch when they wake up -- roughly the
    time it takes to heat, before the shower they want -- and nothing
    coordinates them. Where slots cluster, the loads stack.

    This is the number the project exists to beat, so it is computed
    rather than asserted.
    """
    heat_min = int(round(tank.minutes_to_reach(start_temp, tank.setpoint_c)))
    trace = [0.0] * horizon
    for slot in slots:
        start = max(0, slot - heat_min)
        for t in range(start, min(slot, horizon)):
            trace[t] += tank.power_w
    return trace


def bar(watts: float, cap: float, width: int = 28) -> str:
    filled = int(round(width * watts / cap)) if cap else 0
    return "#" * filled + "." * (width - filled)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--noshow", action="store_true")
    parser.add_argument("--outage", action="store_true")
    args = parser.parse_args()

    wing = build_wing()
    ledger = Ledger(
        Schedule(appliances=wing, cap_w=CIRCUIT_CAP_W, horizon_min=HORIZON)
    )

    print(f"Wing of {len(wing)} rooms. Geyser {GEYSER_W:.0f} W, "
          f"circuit cap {CIRCUIT_CAP_W:.0f} W "
          f"-> {int(CIRCUIT_CAP_W // GEYSER_W)} at a time.\n")

    print("BOOKING")
    print("-" * 56)
    accepted = []
    for i, (user, wanted) in enumerate(REQUESTS):
        slot = to_minute(wanted)
        room = f"room-{i:02d}"
        ok, _ = ledger.book(user, room, slot, booking_id=f"bk-{user}")
        if ok:
            accepted.append((user, room, slot))
            print(f"  {user:<8} {wanted}  accepted")
        else:
            alt = ledger.nearest_feasible_slot(user, room, slot)
            if alt is None:
                print(f"  {user:<8} {wanted}  refused   (nothing available)")
            else:
                ok2, _ = ledger.book(user, room, alt, booking_id=f"bk-{user}")
                status = "moved to" if ok2 else "suggested"
                if ok2:
                    accepted.append((user, room, alt))
                print(f"  {user:<8} {wanted}  full -> {status} {clock(alt)}")

    schedule = ledger.read()
    jobs, draws = schedule.to_jobs_and_draws()

    if args.noshow:
        # Drive the real lifecycle rather than deleting the job by
        # hand. Everyone except the ghost scans the QR inside their
        # window; the grace period then expires and the booking is
        # released by the same code the deployed system runs.
        ghost = accepted[3]
        for user, room, slot in accepted:
            if room == ghost[1]:
                continue
            try:
                ledger.check_in(f"bk-{user}", slot + 1)
            except (KeyError, ValueError):
                pass

        released = ledger.expire_grace(ghost[2] + 10)
        schedule = ledger.read()
        jobs, draws = schedule.to_jobs_and_draws(actual_only=True)

        print(f"\n  [no-show] {ghost[0]} never checked in")
        print(f"            expire_grace released: {released}")
        print(f"            water draws recorded: {len(draws)} "
              f"of {len(accepted)} bookings")

    outage = (to_minute("07:20"), to_minute("07:50")) if args.outage else None
    if outage:
        print(f"\n  [outage] power out {clock(outage[0])}-{clock(outage[1])}")

    fresh = build_wing()
    result = simulate(
        fresh, jobs, draws,
        cap_w=CIRCUIT_CAP_W, horizon_min=HORIZON, outage=outage,
    )

    print("\nPOWER TRACE")
    print("-" * 56)
    for t in range(0, HORIZON, 5):
        watts = result.power_trace_w[t]
        running = sum(result.heating[a.id][t] for a in fresh)
        print(f"  {clock(t)}  {bar(watts, CIRCUIT_CAP_W)} "
              f"{watts:>5.0f} W  ({running} on)")

    baseline = naive_baseline(
        [slot for _, _, slot in accepted],
        Tank(volume_l=15.0, power_w=GEYSER_W),
        start_temp=22.0,
        horizon=HORIZON,
    )
    baseline_peak = max(baseline)

    print("\nWITHOUT THE SCHEDULER")
    print("-" * 56)
    print("  Everyone switches on about 20 minutes before their own slot.")
    for t in range(0, HORIZON, 5):
        if baseline[t] > CIRCUIT_CAP_W:
            over = baseline[t] - CIRCUIT_CAP_W
            print(f"  {clock(t)}  {baseline[t]:>6.0f} W   "
                  f"OVER CAP by {over:.0f} W  -- breaker trips")
    print(f"\n  baseline peak    {baseline_peak:.0f} W "
          f"({baseline_peak / CIRCUIT_CAP_W:.1f}x the cap)")

    print("\nRESULT")
    print("-" * 56)
    print(f"  peak draw        {result.peak_w:.0f} W "
          f"of {CIRCUIT_CAP_W:.0f} W cap")
    print(f"  cap respected    {result.cap_respected()}")
    print(f"  energy used      {result.energy_kwh:.2f} kWh")
    print(f"  deadlines missed {len(result.missed_deadlines)}")
    for appliance_id, minute in result.missed_deadlines:
        print(f"      {appliance_id} was not ready at {clock(minute)}")


if __name__ == "__main__":
    main()
