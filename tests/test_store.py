"""DynamoDB tests, run against moto rather than real AWS.

These matter more than they look. The in-memory concurrency tests prove
the *logic* is right; these prove the ConditionExpression is actually
wired up, which is a different claim and the one that fails silently in
production if you get it wrong.

moto emulates DynamoDB in-process -- no credentials, no network, no
cost, runs in CI.
"""

import boto3
import pytest
from moto import mock_aws

from geysergrid.booking import Booking, BookingState, ConcurrencyError
from geysergrid.scheduler import Appliance
from geysergrid.store import DynamoLedger, ScheduleStore
from geysergrid.thermal import Tank

TABLE = "geysergrid-test"
CAP_W = 7360.0
GEYSER_W = 2000.0


@pytest.fixture
def ddb():
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="ap-south-1")
        resource.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield resource


@pytest.fixture
def store(ddb):
    return ScheduleStore(wing_id="a-block", table_name=TABLE, dynamodb=ddb)


def make_appliances(n: int = 6, temp: float = 25.0) -> list[Appliance]:
    tank = Tank(volume_l=15.0, power_w=GEYSER_W)
    return [
        Appliance(id=f"room-{i:02d}", tank=tank, temp_c=temp) for i in range(n)
    ]


# ----------------------------------------------------------------------
# Round-tripping
# ----------------------------------------------------------------------


def test_wing_survives_a_write_and_read(store):
    store.create_wing(make_appliances(4), cap_w=CAP_W)
    schedule = store.read()

    assert schedule.version == 0
    assert len(schedule.appliances) == 4
    assert schedule.cap_w == CAP_W


def test_tank_parameters_survive_the_round_trip(store):
    """Floats go into DynamoDB as Decimal. If the conversion is lossy
    the thermal model silently changes behaviour in production and
    nowhere else."""
    tank = Tank(volume_l=15.0, power_w=2000.0, setpoint_c=60.0,
                ambient_c=18.0, inlet_c=15.0)
    store.create_wing([Appliance(id="room-00", tank=tank, temp_c=31.4)])

    restored = store.read().appliances[0]

    assert restored.temp_c == pytest.approx(31.4)
    assert restored.tank.volume_l == pytest.approx(15.0)
    assert restored.tank.power_w == pytest.approx(2000.0)
    assert restored.tank.k == pytest.approx(tank.k)
    assert restored.tank.minutes_to_reach(25.0, 60.0) == pytest.approx(
        tank.minutes_to_reach(25.0, 60.0)
    )


def test_bookings_survive_the_round_trip(store):
    store.create_wing(make_appliances(2))
    schedule = store.read()
    schedule.bookings.append(
        Booking(id="b1", user="aniket", appliance_id="room-00", slot_min=45)
    )
    store.commit(schedule, if_version=0)

    restored = store.read().bookings[0]

    assert restored.id == "b1"
    assert restored.slot_min == 45
    assert restored.state is BookingState.BOOKED


def test_creating_the_same_wing_twice_is_refused(store):
    store.create_wing(make_appliances(2))
    with pytest.raises(ConcurrencyError):
        store.create_wing(make_appliances(2))


# ----------------------------------------------------------------------
# The conditional write
# ----------------------------------------------------------------------


def test_version_advances_on_commit(store):
    store.create_wing(make_appliances(2))
    schedule = store.read()
    assert schedule.version == 0

    store.commit(schedule, if_version=0)
    assert store.read().version == 1


def test_stale_write_is_rejected_by_dynamodb(store):
    """The real ConditionExpression, not the in-memory stand-in."""
    store.create_wing(make_appliances(2))
    stale = store.read()

    # Someone else commits first.
    winner = store.read()
    store.commit(winner, if_version=0)

    with pytest.raises(ConcurrencyError):
        store.commit(stale, if_version=0)


def test_two_lambdas_racing_for_one_slot_cannot_both_win(store):
    """The scenario the whole design exists for.

    Two invocations read the same version. Both run admission control
    against a wing that still has room. Both decide yes. Without the
    condition expression both would write and the second would silently
    erase the first, leaving the wing oversubscribed and the breaker
    exposed.
    """
    store.create_wing(make_appliances(2, temp=20.0), cap_w=CAP_W)

    lambda_a = store.read()
    lambda_b = store.read()
    assert lambda_a.version == lambda_b.version == 0

    lambda_a.bookings.append(
        Booking(id="a", user="a", appliance_id="room-00", slot_min=40)
    )
    lambda_b.bookings.append(
        Booking(id="b", user="b", appliance_id="room-01", slot_min=40)
    )

    store.commit(lambda_a, if_version=0)

    with pytest.raises(ConcurrencyError):
        store.commit(lambda_b, if_version=0)

    surviving = [b.id for b in store.read().bookings]
    assert surviving == ["a"], "the first write must not be overwritten"


def test_ledger_retries_and_both_bookings_land(store):
    """DynamoLedger should absorb a lost race by re-reading, so two
    users booking different slots both succeed."""
    store.create_wing(make_appliances(4), cap_w=CAP_W)
    ledger = DynamoLedger(store)

    ok_a, _ = ledger.book("a", "room-00", 50, booking_id="b1")
    ok_b, schedule = ledger.book("b", "room-01", 110, booking_id="b2")

    assert ok_a and ok_b
    assert schedule is not None
    assert {b.id for b in schedule.bookings} == {"b1", "b2"}
    assert schedule.version == 2


# ----------------------------------------------------------------------
# Admission control through the durable path
# ----------------------------------------------------------------------


def test_impossible_demand_is_refused_before_it_is_written(store):
    store.create_wing(make_appliances(6, temp=20.0), cap_w=CAP_W)
    ledger = DynamoLedger(store)

    outcomes = [
        ledger.book(f"u{i}", f"room-{i:02d}", 10, booking_id=f"b{i}")[0]
        for i in range(6)
    ]

    assert not all(outcomes)
    # A refused booking must leave nothing behind.
    stored = {b.id for b in store.read().bookings}
    assert len(stored) == sum(outcomes)


def test_a_refused_booking_gets_a_concrete_alternative(store):
    store.create_wing(make_appliances(6, temp=20.0), cap_w=CAP_W)
    ledger = DynamoLedger(store)
    for i in range(4):
        ledger.book(f"u{i}", f"room-{i:02d}", 15, booking_id=f"b{i}")

    suggestion = ledger.nearest_feasible_slot("late", "room-05", 15)

    assert suggestion is not None and suggestion >= 15


def test_probing_writes_nothing(store):
    store.create_wing(make_appliances(4))
    ledger = DynamoLedger(store)
    before = store.read().version

    ledger.nearest_feasible_slot("aniket", "room-00", 45)

    assert store.read().version == before
    assert store.read().bookings == []


# ----------------------------------------------------------------------
# Lifecycle through the durable path
# ----------------------------------------------------------------------


def test_check_in_and_no_show_release(store):
    store.create_wing(make_appliances(4), cap_w=CAP_W)
    ledger = DynamoLedger(store)
    ledger.book("present", "room-00", 60, booking_id="here")
    ledger.book("absent", "room-01", 60, booking_id="gone")

    ledger.check_in("here", now_min=61)
    released = ledger.expire_grace(now_min=70)

    assert released == ["gone"]
    states = {b.id: b.state for b in store.read().bookings}
    assert states["here"] is BookingState.CHECKED_IN
    assert states["gone"] is BookingState.RELEASED


def test_check_in_outside_the_window_is_refused(store):
    store.create_wing(make_appliances(2))
    ledger = DynamoLedger(store)
    ledger.book("aniket", "room-00", 60, booking_id="b1")

    with pytest.raises(ValueError):
        ledger.check_in("b1", now_min=95)


def test_admission_control_judges_on_current_not_persisted_temperatures(store):
    """Outside the scheduling window nothing ticks, so the stored
    temperatures go stale. Judging a booking against this morning's hot
    tanks would accept work the wing cannot actually do."""
    import time

    store.create_wing(make_appliances(6, temp=25.0), cap_w=CAP_W)
    ledger = DynamoLedger(store)

    # Pretend the wing was last read twelve hours ago with hot tanks.
    schedule = store.read()
    for appliance in schedule.appliances:
        appliance.temp_c = 60.0
    schedule.last_updated_min = 0
    schedule.last_updated_at = int(time.time()) - 12 * 3600
    store.commit(schedule, if_version=schedule.version)

    assert ledger._stale_minutes(store.read()) > 600

    # With the raw 60 C reading every tank looks ready; cooled to now
    # they are nowhere near, so an impossible rush must be refused.
    outcomes = [
        ledger.book(f"u{i}", f"room-{i:02d}", 12, booking_id=f"b{i}")[0]
        for i in range(6)
    ]
    assert not all(outcomes), (
        "stale hot tanks must not make an impossible booking look feasible"
    )


def test_a_pinned_demo_clock_disables_staleness(store):
    """Time is being driven by hand, so wall-clock drift is not real."""
    import time

    store.create_wing(make_appliances(4), cap_w=CAP_W)
    schedule = store.read()
    schedule.last_updated_at = int(time.time()) - 12 * 3600
    schedule.demo_now_min = 30
    store.commit(schedule, if_version=schedule.version)

    assert DynamoLedger(store)._stale_minutes(store.read()) == 0.0
