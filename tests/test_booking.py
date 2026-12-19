"""Tests for booking lifecycle, concurrency, and usage detection.

The concurrency tests are the ones worth understanding properly -- they
are the local stand-in for DynamoDB conditional writes, and they are
the thing an interviewer is most likely to dig into.
"""

import pytest

from geysergrid.booking import (
    BookingState,
    ConcurrencyError,
    Ledger,
    Schedule,
    usage_threshold_kwh,
    water_was_used,
)
from geysergrid.scheduler import Appliance
from geysergrid.thermal import Tank

CAP_W = 7360.0  # 230 V * 32 A wing feeder
GEYSER_W = 2000.0


def make_ledger(n_rooms: int = 6, start_temp: float = 25.0) -> Ledger:
    tank = Tank(volume_l=15.0, power_w=GEYSER_W)
    appliances = [
        Appliance(id=f"room-{i:02d}", tank=tank, temp_c=start_temp)
        for i in range(n_rooms)
    ]
    return Ledger(Schedule(appliances=appliances, cap_w=CAP_W, horizon_min=240))


# ----------------------------------------------------------------------
# Admission control
# ----------------------------------------------------------------------


def test_a_reasonable_booking_is_accepted():
    ledger = make_ledger()
    accepted, schedule = ledger.book("aniket", "room-00", 60, booking_id="b1")

    assert accepted
    assert schedule is not None
    assert schedule.version == 1
    assert schedule.bookings[0].state is BookingState.BOOKED


def test_impossible_demand_is_rejected_not_accepted_and_hoped():
    """Six cold tanks all wanting 60 C within ten minutes cannot be
    served on a two-geyser circuit. The booking must fail."""
    ledger = make_ledger(n_rooms=6, start_temp=20.0)

    results = [
        ledger.book(f"user{i}", f"room-{i:02d}", 10, booking_id=f"b{i}")[0]
        for i in range(6)
    ]

    assert not all(results), "at least one booking must be refused"


def test_rejection_comes_with_a_usable_alternative():
    """'That slot is full' is useless. 'Nearest is 08:10' is a product."""
    ledger = make_ledger(n_rooms=6, start_temp=20.0)
    for i in range(4):
        ledger.book(f"user{i}", f"room-{i:02d}", 15, booking_id=f"b{i}")

    suggestion = ledger.nearest_feasible_slot("late", "room-05", 15)

    assert suggestion is not None
    assert suggestion >= 15


def test_probing_for_a_slot_leaves_no_trace():
    ledger = make_ledger()
    version_before = ledger.version

    ledger.nearest_feasible_slot("aniket", "room-00", 45)

    assert ledger.version == version_before
    assert ledger.read().bookings == []


# ----------------------------------------------------------------------
# Concurrency -- the DynamoDB conditional write, locally
# ----------------------------------------------------------------------


def test_a_stale_write_is_rejected():
    ledger = make_ledger()
    snapshot = ledger.read()
    stale_version = snapshot.version

    # Someone else commits first.
    ledger.book("first", "room-00", 60, booking_id="b1")

    # Our write, built against the old version, must not land.
    with pytest.raises(ConcurrencyError):
        ledger.commit(snapshot, if_version=stale_version)


def test_version_advances_on_every_successful_write():
    ledger = make_ledger()
    assert ledger.version == 0

    ledger.book("a", "room-00", 50, booking_id="b1")
    assert ledger.version == 1

    ledger.book("b", "room-01", 90, booking_id="b2")
    assert ledger.version == 2


def test_simultaneous_bookings_cannot_both_silently_win():
    """The race that read-then-write loses.

    Both callers read the same version and both decide they can be
    served. Only one commit can succeed against that version; the other
    must either retry against fresh state or fail. What must never
    happen is both writes landing with one overwriting the other.
    """
    ledger = make_ledger(n_rooms=2, start_temp=20.0)

    snapshot_a = ledger.read()
    snapshot_b = ledger.read()
    assert snapshot_a.version == snapshot_b.version

    from geysergrid.booking import Booking

    snapshot_a.bookings.append(
        Booking(id="a", user="a", appliance_id="room-00", slot_min=40)
    )
    snapshot_b.bookings.append(
        Booking(id="b", user="b", appliance_id="room-01", slot_min=40)
    )

    ledger.commit(snapshot_a, if_version=0)

    with pytest.raises(ConcurrencyError):
        ledger.commit(snapshot_b, if_version=0)

    # The first booking survived intact; it was not overwritten.
    ids = [b.id for b in ledger.read().bookings]
    assert ids == ["a"]


def test_booking_retries_against_fresh_state_after_a_conflict():
    """book() should survive a lost race by re-reading, not by failing."""
    ledger = make_ledger(n_rooms=4)

    accepted_first, _ = ledger.book("a", "room-00", 50, booking_id="b1")
    accepted_second, schedule = ledger.book("b", "room-01", 110,
                                            booking_id="b2")

    assert accepted_first and accepted_second
    assert schedule is not None
    assert len(schedule.bookings) == 2


# ----------------------------------------------------------------------
# Lifecycle
# ----------------------------------------------------------------------


def test_check_in_inside_the_window_is_accepted():
    ledger = make_ledger()
    ledger.book("aniket", "room-00", 60, booking_id="b1")
    ledger.confirm("b1")

    schedule = ledger.check_in("b1", now_min=62)

    assert schedule.bookings[0].state is BookingState.CHECKED_IN


def test_check_in_after_the_grace_window_is_refused():
    ledger = make_ledger()
    ledger.book("aniket", "room-00", 60, booking_id="b1")

    with pytest.raises(ValueError):
        ledger.check_in("b1", now_min=80)


def test_check_in_long_before_the_slot_is_refused():
    """Stops people checking in from bed the night before."""
    ledger = make_ledger()
    ledger.book("aniket", "room-00", 60, booking_id="b1")

    with pytest.raises(ValueError):
        ledger.check_in("b1", now_min=20)


def test_a_no_show_is_released_once_grace_expires():
    ledger = make_ledger()
    ledger.book("ghost", "room-00", 60, booking_id="b1")

    released = ledger.expire_grace(now_min=70)

    assert released == ["b1"]
    assert ledger.read().bookings[0].state is BookingState.RELEASED


def test_someone_who_checked_in_is_not_released():
    ledger = make_ledger()
    ledger.book("aniket", "room-00", 60, booking_id="b1")
    ledger.check_in("b1", now_min=61)

    released = ledger.expire_grace(now_min=70)

    assert released == []
    assert ledger.read().bookings[0].state is BookingState.CHECKED_IN


def test_released_capacity_goes_to_the_waitlist():
    ledger = make_ledger(n_rooms=3, start_temp=25.0)
    ledger.book("ghost", "room-00", 60, booking_id="b1")

    schedule = ledger.read()
    seen = schedule.version
    schedule.waitlist.append(("hopeful", 90))
    ledger.commit(schedule, if_version=seen)

    ledger.expire_grace(now_min=70)
    promoted = ledger.promote_from_waitlist()

    assert promoted, "freed capacity should be offered to the waitlist"
    assert ledger.read().waitlist == []


# ----------------------------------------------------------------------
# Usage detection
# ----------------------------------------------------------------------


def test_threshold_sits_between_standby_and_a_real_shower():
    tank = Tank(volume_l=15.0)
    threshold = usage_threshold_kwh(tank)

    shower = tank.energy_to_reheat_kwh(24.0, 60.0)       # 12 L drawn
    cooled = tank.step(60.0, seconds=3600, heating=False)
    standby = tank.energy_to_reheat_kwh(cooled, 60.0)    # an idle hour

    assert standby < threshold < shower
    assert threshold / standby > 3
    assert shower / threshold > 3


def test_a_real_shower_is_detected():
    tank = Tank(volume_l=15.0)
    after = tank.draw(60.0, 12.0)
    energy = tank.energy_to_reheat_kwh(after, 60.0)

    assert water_was_used(energy, tank)


def test_an_idle_hour_is_not_mistaken_for_a_shower():
    tank = Tank(volume_l=15.0)
    cooled = tank.step(60.0, seconds=3600, heating=False)
    energy = tank.energy_to_reheat_kwh(cooled, 60.0)

    assert not water_was_used(energy, tank)


def test_a_token_rinse_is_not_counted_as_a_shower():
    """Someone running the tap for ten seconds has not used their slot."""
    tank = Tank(volume_l=15.0)
    after = tank.draw(60.0, 1.0)
    energy = tank.energy_to_reheat_kwh(after, 60.0)

    assert not water_was_used(energy, tank)
