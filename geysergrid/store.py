"""DynamoDB persistence for the wing schedule.

The in-memory `Ledger` in booking.py already does optimistic
concurrency with a version counter. This module swaps the version
check for a real DynamoDB ConditionExpression, and nothing else
changes -- which is the point of having written it that way.

TABLE DESIGN
------------
One item per wing. Partition key `pk = "WING#<wing_id>"`.

    pk          S   "WING#a-block"
    version     N   monotonic, guarded by the condition expression
    cap_w       N
    horizon_min N
    appliances  L   [{id, temp_c, volume_l, power_w, setpoint_c, ...}]
    bookings    L   [{id, user, appliance_id, slot_min, state, grace_min}]
    waitlist    L   [[user, slot_min], ...]

Why one item and not one per booking: capacity is a property of the
whole booking set, so feasibility cannot be decided from a single row.
Two people booking two *different* slots can still jointly break the
schedule. A per-booking item with a per-slot lock would let that
through. The entire schedule is the unit of consistency, so it is the
unit of storage.

The cost of that choice is the 400 KB item limit and write contention
on one key. For a twelve-room wing with a morning's bookings the item
is a couple of kilobytes, and contention is a handful of writes per
minute at peak -- both are fine. At the scale where they stop being
fine (a whole hostel, thousands of bookings) you would shard by wing,
which this key structure already allows, since every wing is an
independent circuit and therefore an independent consistency domain.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import ClientError

from .booking import (
    _TERMINAL,
    cooled_view,
    Booking,
    BookingConflict,
    BookingState,
    ConcurrencyError,
    Schedule,
    check_transition,
    validate_slot,
)
from .scheduler import DEFAULT_CAP_W, Appliance
from .thermal import Tank

DEFAULT_TABLE = os.environ.get("GEYSERGRID_TABLE", "geysergrid")


def _n(value: float) -> Decimal:
    """DynamoDB stores numbers as Decimal and rejects float outright."""
    return Decimal(str(round(float(value), 6)))


def _f(value: Any) -> float:
    return float(value)


class ScheduleStore:
    """Reads and writes the wing schedule, guarding every write."""

    def __init__(
        self,
        wing_id: str = "a-block",
        table_name: str | None = None,
        dynamodb: Any = None,
    ):
        self.wing_id = wing_id
        self.table_name = table_name or DEFAULT_TABLE
        self._ddb = dynamodb or boto3.resource("dynamodb")
        self._table = self._ddb.Table(self.table_name)

    @property
    def pk(self) -> str:
        return f"WING#{self.wing_id}"

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    @staticmethod
    def _appliance_to_item(a: Appliance) -> dict[str, Any]:
        t = a.tank
        return {
            "id": a.id,
            "temp_c": _n(a.temp_c),
            "volume_l": _n(t.volume_l),
            "power_w": _n(t.power_w),
            "setpoint_c": _n(t.setpoint_c),
            "ambient_c": _n(t.ambient_c),
            "inlet_c": _n(t.inlet_c),
            "standing_loss_k_per_hour": _n(t.standing_loss_k_per_hour),
        }

    @staticmethod
    def _item_to_appliance(item: dict[str, Any]) -> Appliance:
        tank = Tank(
            volume_l=_f(item["volume_l"]),
            power_w=_f(item["power_w"]),
            setpoint_c=_f(item["setpoint_c"]),
            ambient_c=_f(item["ambient_c"]),
            inlet_c=_f(item["inlet_c"]),
            standing_loss_k_per_hour=_f(item["standing_loss_k_per_hour"]),
        )
        return Appliance(id=item["id"], tank=tank, temp_c=_f(item["temp_c"]))

    @staticmethod
    def _booking_to_item(b: Booking) -> dict[str, Any]:
        return {
            "id": b.id,
            "user": b.user,
            "appliance_id": b.appliance_id,
            "slot_min": _n(b.slot_min),
            "state": b.state.value,
            "grace_min": _n(b.grace_min),
            "checked_in_min": (
                _n(b.checked_in_min) if b.checked_in_min is not None else None
            ),
        }

    @staticmethod
    def _item_to_booking(item: dict[str, Any]) -> Booking:
        return Booking(
            id=item["id"],
            user=item["user"],
            appliance_id=item["appliance_id"],
            slot_min=int(item["slot_min"]),
            state=BookingState(item["state"]),
            grace_min=int(item["grace_min"]),
            checked_in_min=(
                int(item["checked_in_min"])
                if item.get("checked_in_min") is not None
                else None
            ),
        )

    def _schedule_to_item(self, schedule: Schedule) -> dict[str, Any]:
        return {
            "pk": self.pk,
            "version": _n(schedule.version),
            "cap_w": _n(schedule.cap_w),
            "horizon_min": _n(schedule.horizon_min),
            "shower_litres": _n(schedule.shower_litres),
            "last_updated_min": (
                _n(schedule.last_updated_min)
                if schedule.last_updated_min is not None
                else None
            ),
            "last_updated_at": (
                _n(schedule.last_updated_at)
                if schedule.last_updated_at is not None
                else None
            ),
            "demo_now_min": (
                _n(schedule.demo_now_min)
                if schedule.demo_now_min is not None
                else None
            ),
            "appliances": [
                self._appliance_to_item(a) for a in schedule.appliances
            ],
            "bookings": [self._booking_to_item(b) for b in schedule.bookings],
            "waitlist": [[u, _n(s)] for u, s in schedule.waitlist],
        }

    def _item_to_schedule(self, item: dict[str, Any]) -> Schedule:
        return Schedule(
            appliances=[
                self._item_to_appliance(a) for a in item["appliances"]
            ],
            bookings=[self._item_to_booking(b) for b in item["bookings"]],
            waitlist=[(row[0], int(row[1])) for row in item.get("waitlist", [])],
            version=int(item["version"]),
            cap_w=_f(item["cap_w"]),
            horizon_min=int(item["horizon_min"]),
            shower_litres=_f(item.get("shower_litres", 12)),
            last_updated_min=(
                int(item["last_updated_min"])
                if item.get("last_updated_min") is not None
                else None
            ),
            last_updated_at=(
                int(item["last_updated_at"])
                if item.get("last_updated_at") is not None
                else None
            ),
            demo_now_min=(
                int(item["demo_now_min"])
                if item.get("demo_now_min") is not None
                else None
            ),
        )

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def create_wing(
        self,
        appliances: list[Appliance],
        *,
        cap_w: float = DEFAULT_CAP_W,
        horizon_min: int = 240,
    ) -> Schedule:
        """Create the wing, refusing to clobber an existing one.

        `attribute_not_exists(pk)` is the same mechanism as the version
        guard below: a create is just a write conditional on there being
        nothing there.
        """
        schedule = Schedule(
            appliances=appliances, cap_w=cap_w, horizon_min=horizon_min
        )
        try:
            self._table.put_item(
                Item=self._schedule_to_item(schedule),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise ConcurrencyError(
                    f"wing {self.wing_id} already exists"
                ) from exc
            raise
        return schedule

    def delete_wing(self) -> bool:
        """Remove the wing entirely, so it can be recreated clean.

        Exists for demos and tests. Bookings accumulate across
        experiments and skew later feasibility checks, and there is no
        sane way to film a booking flow against a wing full of
        yesterday's junk.
        """
        response = self._table.delete_item(
            Key={"pk": self.pk}, ReturnValues="ALL_OLD"
        )
        return "Attributes" in response

    def read(self) -> Schedule:
        """GetItem with a consistent read.

        Consistent, not eventually consistent, and deliberately: an
        eventually consistent read can return a stale version, our
        conditional write then fails, and we burn a retry for nothing.
        Paying for the strong read is cheaper than the retry loop.
        """
        response = self._table.get_item(
            Key={"pk": self.pk}, ConsistentRead=True
        )
        if "Item" not in response:
            raise KeyError(f"no wing {self.wing_id}")
        return self._item_to_schedule(response["Item"])

    def commit(self, proposed: Schedule, *, if_version: int) -> Schedule:
        """The conditional write. This one call is the whole concurrency story.

        If another writer has committed since we read, `version` no
        longer equals `if_version`, DynamoDB rejects the write, and we
        raise ConcurrencyError for the caller to retry against fresh
        state. Without this, two Lambdas that both read version N both
        write, the second silently destroys the first, and the wing ends
        up oversubscribed -- the breaker trip the whole system exists to
        prevent.
        """
        proposed.version = if_version + 1
        item = self._schedule_to_item(proposed)
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="version = :expected",
                ExpressionAttributeValues={":expected": _n(if_version)},
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise ConcurrencyError(
                    f"stale write: expected version {if_version}"
                ) from exc
            raise
        return proposed


class DynamoLedger:
    """`Ledger`, but durable.

    Deliberately mirrors the in-memory Ledger's interface so the
    handlers do not care which one they are holding, and so the booking
    logic stays tested without AWS.
    """

    MAX_RETRIES = 5

    def __init__(self, store: ScheduleStore):
        self.store = store

    def read(self) -> Schedule:
        return self.store.read()

    def commit(self, proposed: Schedule, *, if_version: int) -> Schedule:
        return self.store.commit(proposed, if_version=if_version)

    def book(
        self,
        user: str,
        appliance_id: str,
        slot_min: int,
        *,
        booking_id: str,
        now_min: int = 0,
        stale_minutes: float | None = None,
    ) -> tuple[bool, Schedule | None]:
        """Admission control, then a guarded write, with bounded retries.

        The retry is not a formality. When we lose the race, the winner
        may have consumed exactly the capacity our feasibility check was
        counting on -- so we re-read and re-decide from scratch rather
        than replaying our earlier conclusion.
        """
        for _attempt in range(self.MAX_RETRIES):
            snapshot = self.read()
            seen = snapshot.version

            # Idempotent on the whole request, not just the id. A
            # `user-slot` id collides when the same person asks for a
            # different room at the same minute, and the second call
            # would report success while the store held the first room.
            # Terminal bookings count: a cancelled id is not reusable.
            existing = next(
                (b for b in snapshot.bookings if b.id == booking_id), None
            )
            if existing is not None:
                same_request = (
                    existing.user == user
                    and existing.appliance_id == appliance_id
                    and existing.slot_min == slot_min
                )
                if not same_request:
                    raise BookingConflict(
                        f"booking id {booking_id!r} already exists for "
                        f"{existing.user} in {existing.appliance_id} at "
                        f"minute {existing.slot_min}"
                    )
                if existing.state in _TERMINAL:
                    raise BookingConflict(
                        f"booking id {booking_id!r} is already "
                        f"{existing.state.value}"
                    )
                return True, snapshot

            # One room cannot serve two people at the same minute.
            clash = next(
                (
                    b
                    for b in snapshot._active()
                    if b.appliance_id == appliance_id
                    and b.slot_min == slot_min
                ),
                None,
            )
            if clash is not None:
                # Distinct from a capacity refusal, and worth saying
                # so: no amount of free circuit fixes two people
                # wanting one geyser at one minute.
                raise BookingConflict(
                    f"{clash.appliance_id} is already booked at that "
                    f"time by {clash.user}"
                )

            validate_slot(slot_min, snapshot.horizon_min, now_min)

            candidate = snapshot.copy()
            candidate.bookings.append(
                Booking(
                    id=booking_id,
                    user=user,
                    appliance_id=appliance_id,
                    slot_min=slot_min,
                )
            )

            # Judge feasibility on what the tanks are *now*, not on
            # what was last written down. Outside the scheduling window
            # nothing ticks, so persisted temperatures can be hours
            # stale -- and an evening booking would otherwise be
            # assessed against this morning's hot tanks.
            #
            # Only the assessment is cooled. The committed record keeps
            # the persisted temperatures, because advancing them is the
            # tick's job and it holds the concurrency guard.
            stale = (
                self._stale_minutes(snapshot)
                if stale_minutes is None
                else stale_minutes
            )
            assessment = cooled_view(candidate, stale)
            if not assessment.feasible(now_min):
                return False, None

            try:
                return True, self.commit(candidate, if_version=seen)
            except ConcurrencyError:
                continue

        return False, None

    @staticmethod
    def _stale_minutes(schedule: Schedule) -> float:
        """How long since the persisted temperatures were taken.

        Zero while a demo clock is pinned: time is being driven by
        hand, so wall-clock staleness is not a thing that is happening.
        """
        if schedule.last_updated_at is None or schedule.demo_now_min is not None:
            return 0.0
        import time

        elapsed = (int(time.time()) - schedule.last_updated_at) / 60.0
        return max(0.0, min(elapsed, 48 * 60))

    def nearest_feasible_slot(
        self,
        user: str,
        appliance_id: str,
        desired_min: int,
        *,
        step_min: int = 5,
        search_minutes: int = 120,
        now_min: int = 0,
        stale_minutes: float | None = None,
    ) -> int | None:
        snapshot = self.read()
        stale = (
            self._stale_minutes(snapshot)
            if stale_minutes is None
            else stale_minutes
        )
        for offset in range(0, search_minutes + 1, step_min):
            trial = max(desired_min + offset, now_min)
            if trial >= snapshot.horizon_min:
                break
            candidate = snapshot.copy()
            candidate.bookings.append(
                Booking(
                    id="__probe__",
                    user=user,
                    appliance_id=appliance_id,
                    slot_min=trial,
                )
            )
            assessment = cooled_view(candidate, stale)
            if assessment.feasible(now_min):
                return trial
        return None

    def set_state(
        self,
        booking_id: str,
        state: BookingState,
        *,
        checked_in_min: int | None = None,
    ) -> Schedule:
        from dataclasses import replace

        for _attempt in range(self.MAX_RETRIES):
            snapshot = self.read()
            seen = snapshot.version
            found = False
            updated = []
            for b in snapshot.bookings:
                if b.id == booking_id:
                    check_transition(b.state, state)
                    fields = {"state": state}
                    if checked_in_min is not None:
                        fields["checked_in_min"] = checked_in_min
                    updated.append(replace(b, **fields))
                    found = True
                else:
                    updated.append(b)
            if not found:
                raise KeyError(booking_id)
            snapshot.bookings = updated
            try:
                return self.commit(snapshot, if_version=seen)
            except ConcurrencyError:
                continue
        raise ConcurrencyError("could not commit after retries")

    def check_in(self, booking_id: str, now_min: int) -> Schedule:
        snapshot = self.read()
        booking = next(
            (b for b in snapshot.bookings if b.id == booking_id), None
        )
        if booking is None:
            raise KeyError(booking_id)
        window_end = booking.slot_min + booking.grace_min
        if not (booking.slot_min - 2 <= now_min <= window_end):
            raise ValueError(
                f"check-in at {now_min} outside window "
                f"[{booking.slot_min - 2}, {window_end}]"
            )
        return self.set_state(
            booking_id, BookingState.CHECKED_IN, checked_in_min=now_min
        )

    def expire_grace(self, now_min: int) -> list[str]:
        from dataclasses import replace

        snapshot = self.read()
        seen = snapshot.version
        released: list[str] = []
        updated = []
        for b in snapshot.bookings:
            past_grace = now_min > b.slot_min + b.grace_min
            absent = b.state in {BookingState.BOOKED, BookingState.CONFIRMED}
            if past_grace and absent:
                updated.append(replace(b, state=BookingState.RELEASED))
                released.append(b.id)
            else:
                updated.append(b)
        if released:
            snapshot.bookings = updated
            self.commit(snapshot, if_version=seen)
        return released
