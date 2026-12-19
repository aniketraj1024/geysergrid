"""Tests for the power-capped scheduler.

The headline test is `test_cap_is_never_breached_under_random_load`.
That is the system's one hard invariant: whatever the booking pattern,
total draw never exceeds the circuit rating. Everything else is a
feature; this is the safety property.
"""

import random

import pytest

from geysergrid.scheduler import (
    Appliance,
    Draw,
    Job,
    JobKind,
    is_feasible,
    simulate,
)
from geysergrid.thermal import Tank

CAP_W = 7360.0  # 230 V * 32 A wing feeder
GEYSER_W = 2000.0


def make_wing(n: int, start_temp: float = 25.0) -> list[Appliance]:
    tank = Tank(volume_l=15.0, power_w=GEYSER_W)
    return [Appliance(id=f"room-{i:02d}", tank=tank, temp_c=start_temp)
            for i in range(n)]


def test_three_geysers_fit_four_do_not():
    """Sanity check on the premise, and the reason this test exists.

    An earlier version of this project claimed a 16 A circuit carried
    two 2000 W geysers. It does not: 230 V * 16 A = 3680 W, which
    carries exactly one. The whole pitch rests on this arithmetic, so
    it gets asserted rather than asserted-in-prose.
    """
    assert 230 * 16 == 3680
    assert 2 * GEYSER_W > 3680, "two geysers do NOT fit on a 16 A circuit"

    assert 3 * GEYSER_W <= CAP_W
    assert 4 * GEYSER_W > CAP_W


def test_cap_is_never_breached_under_random_load():
    """The invariant, over 200 randomised booking patterns.

    Deliberately includes infeasible loads -- twelve people all wanting
    07:30. The scheduler is allowed to miss deadlines under impossible
    demand. It is never allowed to exceed the cap.
    """
    rng = random.Random(20261218)

    for trial in range(200):
        n_rooms = rng.randint(2, 12)
        wing = make_wing(n_rooms, start_temp=rng.uniform(15.0, 35.0))

        jobs, draws = [], []
        for a in wing:
            slot = rng.randint(30, 150)
            jobs.append(
                Job(appliance_id=a.id, deadline_min=slot, target_c=60.0,
                    kind=JobKind.DEADLINE)
            )
            draws.append(Draw(appliance_id=a.id, minute=slot, litres=12.0))

        result = simulate(wing, jobs, draws, cap_w=CAP_W, horizon_min=200)

        assert result.cap_respected(), (
            f"trial {trial}: peak {result.peak_w} W exceeded cap {CAP_W} W"
        )
        assert result.peak_w <= CAP_W


def test_peak_uses_all_available_headroom_when_demand_is_heavy():
    """Under load the scheduler should actually use the headroom it has,
    not sit timidly at one appliance."""
    wing = make_wing(6)
    jobs = [Job(appliance_id=a.id, deadline_min=120, target_c=60.0)
            for a in wing]
    result = simulate(wing, jobs, cap_w=CAP_W, horizon_min=130)

    assert result.peak_w == pytest.approx(3 * GEYSER_W)


def test_staggered_bookings_are_feasible():
    """Six people, twenty minutes apart. Should comfortably work."""
    wing = make_wing(6)
    jobs, draws = [], []
    for i, a in enumerate(wing):
        slot = 40 + i * 20
        jobs.append(Job(appliance_id=a.id, deadline_min=slot, target_c=60.0))
        draws.append(Draw(appliance_id=a.id, minute=slot, litres=12.0))

    assert is_feasible(wing, jobs, draws, cap_w=CAP_W, horizon_min=220)


def test_everyone_at_once_is_infeasible():
    """Twelve people all wanting 07:30 from cold cannot be served.

    This is the case admission control must catch -- and the reason
    booking has to reject rather than accept-and-hope.
    """
    wing = make_wing(12, start_temp=20.0)
    jobs, draws = [], []
    for a in wing:
        jobs.append(Job(appliance_id=a.id, deadline_min=30, target_c=60.0))
        draws.append(Draw(appliance_id=a.id, minute=30, litres=12.0))

    assert not is_feasible(wing, jobs, draws, cap_w=CAP_W, horizon_min=120)


def test_feasibility_check_does_not_mutate_the_wing():
    """Admission control runs on a shadow copy. If it leaked state, every
    rejected booking would corrupt the real schedule."""
    wing = make_wing(4)
    before = [a.temp_c for a in wing]

    jobs = [Job(appliance_id=a.id, deadline_min=60, target_c=60.0) for a in wing]
    is_feasible(wing, jobs, cap_w=CAP_W, horizon_min=120)

    assert [a.temp_c for a in wing] == before


def test_urgent_job_wins_against_a_relaxed_one():
    """Slack ordering, directly: the 07:10 shower should get the element
    before the 09:00 one."""
    wing = make_wing(2, start_temp=25.0)
    jobs = [
        Job(appliance_id="room-00", deadline_min=100, target_c=60.0),
        Job(appliance_id="room-01", deadline_min=25, target_c=60.0),
    ]
    # Cap allows only one at a time.
    result = simulate(wing, jobs, cap_w=GEYSER_W, horizon_min=120)

    first_ten = sum(result.heating["room-01"][:10])
    assert first_ten == 10, "the urgent tank should hold the element"
    assert sum(result.heating["room-00"][:10]) == 0


def test_deferrable_load_soaks_up_spare_capacity_without_stealing_it():
    """A washing machine should run, but never at the expense of a
    deadline job."""
    tank = Tank(volume_l=15.0, power_w=GEYSER_W)
    wing = [
        Appliance(id="geyser", tank=tank, temp_c=25.0),
        Appliance(id="washer", tank=tank, temp_c=25.0),
    ]
    jobs = [
        Job(appliance_id="geyser", deadline_min=30, target_c=60.0,
            kind=JobKind.DEADLINE),
        Job(appliance_id="washer", deadline_min=200, target_c=60.0,
            kind=JobKind.DEFERRABLE),
    ]
    result = simulate(wing, jobs, cap_w=GEYSER_W, horizon_min=210)

    assert result.cap_respected()
    assert not result.missed_deadlines, "deadline job must still be served"
    assert sum(result.heating["washer"]) > 0, "deferrable job should still run"


def test_no_power_is_drawn_during_an_outage():
    wing = make_wing(4)
    jobs = [Job(appliance_id=a.id, deadline_min=150, target_c=60.0)
            for a in wing]
    result = simulate(wing, jobs, cap_w=CAP_W, horizon_min=180,
                      outage=(40, 70))

    assert all(p == 0.0 for p in result.power_trace_w[40:70])
    assert result.cap_respected()


def test_tanks_cool_through_an_outage_and_recover_after():
    wing = make_wing(2, start_temp=60.0)
    jobs = [Job(appliance_id=a.id, deadline_min=170, target_c=60.0)
            for a in wing]
    result = simulate(wing, jobs, cap_w=CAP_W, horizon_min=180,
                      outage=(10, 100))

    temp_at_outage_start = result.temps["room-00"][10]
    temp_at_outage_end = result.temps["room-00"][99]
    temp_at_end = result.temps["room-00"][-1]

    assert temp_at_outage_end < temp_at_outage_start, "should cool with no power"
    assert temp_at_end > temp_at_outage_end, "should recover once power returns"


def test_restoration_does_not_breach_the_cap():
    """The thundering herd. Every tank in the wing is cold when power
    returns and every thermostat wants to close at once. This is the
    single biggest load event in the system and the cap must still
    hold."""
    wing = make_wing(12, start_temp=60.0)
    jobs = [Job(appliance_id=a.id, deadline_min=200, target_c=60.0)
            for a in wing]
    result = simulate(wing, jobs, cap_w=CAP_W, horizon_min=240,
                      outage=(10, 120))

    restoration_window = result.power_trace_w[120:140]
    assert max(restoration_window) <= CAP_W
    assert result.cap_respected()
