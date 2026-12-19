"""Power-capped scheduler for a wing of electrical appliances.

THE PROBLEM
-----------
A hostel wing sits on one circuit. The circuit carries a fixed number of
watts. Several appliances each want to draw power, some of them against
a hard deadline ("this tank must be at 60 C by 07:45"). We must decide,
every minute, which subset runs -- never exceeding the cap, and missing
as few deadlines as possible.

This is resource-constrained scheduling. In the general case it is
NP-hard: with unit-time jobs and a capacity constraint it contains bin
packing. So we do not search for an optimum, we use a heuristic, and we
are explicit about which one and why.

THE HEURISTIC: earliest deadline first, ordered by slack
--------------------------------------------------------
For each pending job, at the current minute t:

    remaining = minutes of element-on time still needed to hit target
    slack     = (deadline - t) - remaining

Slack is how long this job can afford to sit idle and still make it.
Zero slack means it must run every remaining minute. Negative slack
means it is already too late. We sort ascending by slack and admit
greedily while capacity remains.

Why this is a defensible choice, and where it breaks:

  * For a single resource with preemption, earliest-deadline-first is
    optimal -- if a feasible schedule exists, EDF finds one. Slack
    ordering is EDF adjusted for the fact that our jobs need differing
    amounts of remaining work.

  * The capacity constraint is what breaks optimality. EDF assumes one
    job runs at a time; here k jobs run at once, and choosing which k
    is a packing decision that greedy slack ordering does not solve
    optimally. Constructed cases exist where a different subset would
    have saved a deadline that we miss.

  * We accept that, and compensate with admission control (see
    `is_feasible`): rather than scheduling optimally, we refuse to
    accept bookings the greedy scheduler cannot serve. The system never
    promises what it then fails to deliver, which is the property users
    actually care about.

A useful consequence of the slack formula: once a tank reaches its
target, `remaining` drops to zero, slack becomes large, and the job
naturally falls to the back of the queue -- only drawing power again
when standing loss pulls it below target. Top-up behaviour falls out of
the ordering instead of needing a special case.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum

from .thermal import Tank

SECONDS_PER_MINUTE = 60.0

# Default circuit capacity: a 32 A single-phase wing feeder.
#
#     230 V * 32 A = 7360 W  ->  three 2000 W geysers, not four.
#
# Check this against your own distribution board before quoting it. The
# arithmetic matters: a single 16 A circuit is 3680 W, which carries
# exactly ONE 2000 W geyser, and a wing on 63 A carries seven. The
# interesting scheduling regime is "a few at a time out of twelve", so
# if your wing turns out to be 16 A per room rather than one feeder for
# the wing, the shared constraint is further upstream and that is the
# number you want here.
DEFAULT_CAP_W = 7360.0


# A real thermostat does not switch on the instant the tank drops a
# hundredth of a degree below setpoint; it waits for a deadband. Ours
# did not, so a tank that reached temperature early cycled on and off
# every single minute until its deadline -- physically wrong, wasteful,
# and it turned the power trace into noise.
THERMOSTAT_DEADBAND_C = 2.0

# "Hot enough" has to mean the same thing to the thermostat and to the
# deadline check. A tank cycling normally sits anywhere inside the
# deadband, so scoring a miss at a tighter tolerance than the band
# marks every correctly-served shower as a failure.
ARRIVAL_TOLERANCE_C = THERMOSTAT_DEADBAND_C + 0.5


class JobKind(str, Enum):
    """Why an appliance wants power. The three classes are scheduled
    differently, and handling them differently is the point of the
    project -- a geyser before a booked shower and a washing machine at
    2 AM are not the same problem.
    """

    # Must reach target by a hard deadline. A geyser before a shower.
    DEADLINE = "deadline"

    # Must finish eventually, nobody cares when. A washing machine.
    # Modelled as a deadline job with a very loose deadline, which puts
    # it last in slack order and lets it soak up spare capacity.
    DEFERRABLE = "deferrable"

    # Hold a band, can be cycled. A room heater. Only requests power
    # when it falls below the bottom of the band.
    INTERRUPTIBLE = "interruptible"


@dataclass
class Appliance:
    """One physical unit on the circuit, plus its current state."""

    id: str
    tank: Tank = field(default_factory=Tank)
    temp_c: float = 25.0

    @property
    def power_w(self) -> float:
        return self.tank.power_w


@dataclass
class Job:
    """A request for an appliance to reach a temperature by a time.

    Minutes are absolute, counted from the start of the simulation
    window, so minute 0 is whatever wall-clock time the caller decided
    the window begins at.
    """

    appliance_id: str
    deadline_min: int
    target_c: float
    kind: JobKind = JobKind.DEADLINE
    # For INTERRUPTIBLE only: resume heating below this, stop at target.
    band_low_c: float | None = None
    label: str = ""


@dataclass
class Draw:
    """Hot water leaving a tank -- somebody is showering."""

    appliance_id: str
    minute: int
    litres: float


@dataclass
class SimResult:
    cap_w: float
    horizon_min: int
    power_trace_w: list[float]
    temps: dict[str, list[float]]
    heating: dict[str, list[bool]]
    missed_deadlines: list[tuple[str, int]]
    energy_kwh: float

    @property
    def feasible(self) -> bool:
        return not self.missed_deadlines

    @property
    def peak_w(self) -> float:
        return max(self.power_trace_w) if self.power_trace_w else 0.0

    def cap_respected(self) -> bool:
        """The invariant. If this is ever False the project has failed."""
        # Tolerance for float noise only; we never intend to approach it.
        return all(p <= self.cap_w + 1e-9 for p in self.power_trace_w)


def _remaining_minutes(appliance: Appliance, job: Job) -> float:
    return appliance.tank.minutes_to_reach(appliance.temp_c, job.target_c)


def _wants_power(
    appliance: Appliance, job: Job, latched: set[str] | None = None
) -> bool:
    """Is this job asking for the element this minute?

    Interruptible loads need real hysteresis, and real hysteresis needs
    memory. An earlier version tried to express it as a pure function of
    the current temperature:

        return temp < target if temp < low else False

    which is not hysteresis at all. Starting at 49 C with a band low of
    50 and a target of 60, it heated for exactly one minute, crossed the
    band edge to 50.9, and then stopped forever -- ten degrees short,
    because once above `low` the condition is unconditionally False.

    The fix is a latch. Dropping below the band starts a heating cycle;
    the cycle ends when the target is reached, not when the band edge is
    crossed. That is the distinction between a threshold and a cycle,
    and it cannot be expressed without carrying state between minutes.
    """
    latched = latched if latched is not None else set()

    if job.kind is not JobKind.INTERRUPTIBLE:
        # Deadline and deferrable jobs heat to target, then hold with a
        # deadband. `latched` here means "still climbing"; a tank that
        # has arrived waits until it has lost THERMOSTAT_DEADBAND_C
        # before asking for the element again.
        key = f"{appliance.id}|{job.deadline_min}"
        if appliance.temp_c >= job.target_c:
            latched.discard(key)
            return False
        if appliance.temp_c < job.target_c - THERMOSTAT_DEADBAND_C:
            latched.add(key)
        return key in latched

    low = job.band_low_c if job.band_low_c is not None else job.target_c - 3.0

    if appliance.temp_c >= job.target_c:
        latched.discard(appliance.id)      # cycle complete
        return False
    if appliance.temp_c < low:
        latched.add(appliance.id)          # cycle starts
    return appliance.id in latched


def simulate(
    appliances: list[Appliance],
    jobs: list[Job],
    draws: list[Draw] | None = None,
    *,
    cap_w: float = DEFAULT_CAP_W,
    horizon_min: int = 240,
    outage: tuple[int, int] | None = None,
    start_min: int = 0,
) -> SimResult:
    """Run the wing forward minute by minute.

    `outage` is an inclusive-exclusive window [start, end) during which
    no appliance can draw power regardless of what the scheduler wants.
    Tanks still cool through it. This is how the power-cut scenario is
    injected, and the recovery behaviour afterwards is not special-cased
    anywhere: the scheduler simply finds every tank colder than it
    expected and reschedules from actual state. That is the whole point
    of deriving temperature rather than storing it as a believed fact.

    `start_min` makes the timeline absolute. With the default of 0 the
    run covers [0, horizon_min) exactly as before. Passing a later
    start lets the tick advance the wing from its last persisted state
    up to now, reusing this same scheduling rule instead of a second,
    subtly different copy of it living in the handler.
    """
    draws = draws or []
    by_id = {a.id: a for a in appliances}
    draws_by_minute: dict[int, list[Draw]] = {}
    for d in draws:
        draws_by_minute.setdefault(d.minute, []).append(d)

    power_trace: list[float] = []
    temps: dict[str, list[float]] = {a.id: [] for a in appliances}
    heating_log: dict[str, list[bool]] = {a.id: [] for a in appliances}
    missed: list[tuple[str, int]] = []
    reported_missed: set[str] = set()
    energy_j = 0.0

    # Appliances mid-heating-cycle on an interruptible job. Carried
    # between minutes because hysteresis is a cycle, not a threshold.
    latched: set[str] = set()

    for t in range(start_min, horizon_min):
        # 0. Deadline check, BEFORE any water leaves the tank.
        #
        #    Ordering matters here and it caused a real bug: the draw
        #    for a 07:45 slot happens at minute 07:45, and if we check
        #    the deadline after applying it, every single booking looks
        #    like a miss -- the tank is empty precisely because the
        #    person is using it. The question we are asking is "was the
        #    water hot when they walked in", so it must be answered
        #    against the temperature at the start of the minute.
        for job in jobs:
            if job.kind is not JobKind.DEADLINE or t != job.deadline_min:
                continue
            a = by_id[job.appliance_id]
            key = f"{job.appliance_id}@{job.deadline_min}"
            if (
                a.temp_c < job.target_c - ARRIVAL_TOLERANCE_C
                and key not in reported_missed
            ):
                missed.append((job.appliance_id, job.deadline_min))
                reported_missed.add(key)

        # 1. Water leaves the tank. Someone showering at 07:45 changes
        #    what the 07:50 decision must be.
        for d in draws_by_minute.get(t, []):
            a = by_id[d.appliance_id]
            a.temp_c = a.tank.draw(a.temp_c, d.litres)

        in_outage = outage is not None and outage[0] <= t < outage[1]

        # 2. Rank everything that wants power by slack.
        candidates: list[tuple[float, Job, Appliance]] = []
        for job in jobs:
            a = by_id[job.appliance_id]
            if t > job.deadline_min and job.kind is JobKind.DEADLINE:
                continue
            if not _wants_power(a, job, latched):
                continue
            remaining = _remaining_minutes(a, job)
            if remaining == math.inf:
                slack = -math.inf
            else:
                slack = (job.deadline_min - t) - remaining
            candidates.append((slack, job, a))

        candidates.sort(key=lambda row: row[0])

        # 3. Admit greedily under the cap.
        running: set[str] = set()
        load_w = 0.0
        if not in_outage:
            for _slack, _job, a in candidates:
                if a.id in running:
                    continue
                if load_w + a.power_w <= cap_w + 1e-9:
                    running.add(a.id)
                    load_w += a.power_w

        # 4. Advance physics for everyone.
        for a in appliances:
            is_on = a.id in running
            a.temp_c = a.tank.step(a.temp_c, SECONDS_PER_MINUTE, heating=is_on)
            temps[a.id].append(a.temp_c)
            heating_log[a.id].append(is_on)

        power_trace.append(load_w)
        energy_j += load_w * SECONDS_PER_MINUTE

    return SimResult(
        cap_w=cap_w,
        horizon_min=horizon_min,
        power_trace_w=power_trace,
        temps=temps,
        heating=heating_log,
        missed_deadlines=missed,
        energy_kwh=energy_j / 3_600_000.0,
    )


def is_feasible(
    appliances: list[Appliance],
    jobs: list[Job],
    draws: list[Draw] | None = None,
    *,
    cap_w: float = DEFAULT_CAP_W,
    horizon_min: int = 240,
    start_min: int = 0,
) -> bool:
    """Admission control.

    Can this exact set of bookings be served without missing a deadline?
    We answer by running the scheduler forward on a copy of the wing. It
    is a simulation-based check rather than an analytical one, which is
    honest: the question "can my greedy scheduler serve this?" is
    exactly what we simulate, so the check and the runtime behaviour can
    never disagree.

    Cost is O(horizon * jobs log jobs), microseconds at this scale, so
    it runs inside the booking request.
    """
    shadow = [Appliance(id=a.id, tank=a.tank, temp_c=a.temp_c) for a in appliances]
    result = simulate(
        shadow,
        jobs,
        draws,
        cap_w=cap_w,
        horizon_min=horizon_min,
        start_min=start_min,
    )
    return result.feasible and result.cap_respected()
