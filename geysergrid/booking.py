"""Booking lifecycle, admission control, waitlist, and usage detection.

This module is deliberately storage-free. The schedule lives in one
object with a `version` counter, and every mutation goes through
`commit`, which refuses to apply if the version has moved underneath
it. That is optimistic concurrency control, and it maps one-to-one onto
the DynamoDB implementation:

    read item (version N)
      -> run admission control with the proposed booking
      -> UpdateItem with ConditionExpression "version = :N"
      -> ConditionalCheckFailedException  ->  re-read, re-check, retry

Keeping it in memory here means the concurrency logic is testable
without AWS, and the Lambda handler becomes a thin translation layer.

WHY A CONDITIONAL WRITE AND NOT READ-THEN-WRITE
-----------------------------------------------
Two students request 07:45 at the same instant. Both Lambdas read the
schedule, both run admission control against a wing that still has
capacity, both conclude "yes", both write. The second write silently
destroys the first, and now the wing is over-subscribed -- the breaker
trips, which is the one failure the whole system exists to prevent.

The condition expression closes that window. It also has to guard the
*whole schedule document*, not an individual slot row: capacity is a
property of the set of bookings, not of any one of them. Two people
booking two different slots can still jointly break feasibility, so a
per-slot lock would not be enough.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum

from .scheduler import DEFAULT_CAP_W, Appliance, Draw, Job, JobKind, is_feasible
from .thermal import Tank


class BookingState(str, Enum):
    BOOKED = "booked"          # accepted, not yet confirmed
    CONFIRMED = "confirmed"    # user answered the pre-slot ping
    CHECKED_IN = "checked_in"  # QR scanned at the door, inside the window
    COMPLETED = "completed"    # slot finished, water was used
    RELEASED = "released"      # no-show: grace window expired
    CANCELLED = "cancelled"    # user cancelled


def cooled_view(schedule: "Schedule", elapsed_min: float) -> "Schedule":
    """A read-only copy of the wing with tanks cooled by `elapsed_min`.

    The tick only runs inside the scheduling window, so outside it the
    persisted temperatures go stale -- and someone booking tomorrow
    morning at 21:00 would otherwise have their request judged against
    temperatures from this morning. Cooling is the right correction
    because outside the window nothing is heating.

    Read-only on purpose: this is what a request should *see*, not a
    new fact to write down. Persisting belongs to the tick, which has
    the concurrency guard around it.
    """
    if elapsed_min <= 0:
        return schedule
    view = schedule.copy()
    for appliance in view.appliances:
        appliance.temp_c = appliance.tank.step(
            appliance.temp_c, seconds=elapsed_min * 60, heating=False
        )
    return view


def validate_slot(
    slot_min: int, horizon_min: int, now_min: int = 0
) -> None:
    """Reject bookings outside the scheduling window.

    Without this, a slot of -5 or 300 against a 240-minute horizon is
    accepted: the simulation loop never reaches that minute, so the
    deadline check never fires, so nothing is ever recorded as missed,
    so feasibility comes back True. The booking is then "accepted" for
    a time the system will never act on -- the worst kind of yes.
    """
    if not isinstance(slot_min, int):
        raise ValueError("slot must be a whole number of minutes")
    if slot_min < 0:
        raise ValueError(
            f"slot {slot_min} is before the window opens"
        )
    if slot_min >= horizon_min:
        raise ValueError(
            f"slot {slot_min} is past the end of the window "
            f"({horizon_min} minutes)"
        )
    if slot_min < now_min:
        raise ValueError(
            f"slot {slot_min} is in the past (it is now minute {now_min})"
        )


# Which state changes make sense. Without this, a cancelled booking
# could be "confirmed" back into existence and a released slot could be
# checked into after its capacity was given away.
ALLOWED_TRANSITIONS: dict[BookingState, set[BookingState]] = {
    BookingState.BOOKED: {
        BookingState.CONFIRMED,
        BookingState.CHECKED_IN,
        BookingState.RELEASED,
        BookingState.CANCELLED,
    },
    BookingState.CONFIRMED: {
        BookingState.CHECKED_IN,
        BookingState.RELEASED,
        BookingState.CANCELLED,
    },
    BookingState.CHECKED_IN: {BookingState.COMPLETED},
    BookingState.COMPLETED: set(),
    BookingState.RELEASED: set(),
    BookingState.CANCELLED: set(),
}


_TERMINAL = {
    BookingState.RELEASED,
    BookingState.CANCELLED,
    BookingState.COMPLETED,
}


class BookingConflict(ValueError):
    """The request cannot be reconciled with a booking that already exists."""


class InvalidTransition(ValueError):
    """Raised when a booking is pushed into a state it cannot reach."""


def check_transition(current: BookingState, target: BookingState) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransition(
            f"cannot move a booking from {current.value} to {target.value}"
        )


class ConcurrencyError(RuntimeError):
    """Raised when a commit is attempted against a stale version.

    The DynamoDB equivalent is ConditionalCheckFailedException. Callers
    re-read and retry; this is normal coordination, not an error state.
    """


@dataclass(frozen=True)
class Booking:
    id: str
    user: str
    appliance_id: str
    slot_min: int
    state: BookingState = BookingState.BOOKED

    # Minutes after slot start before a no-show is called.
    grace_min: int = 5

    # Window minute at which the QR was scanned, or None if nobody has
    # turned up yet. This is what separates a shower that happened from
    # a shower that was merely booked.
    checked_in_min: int | None = None


@dataclass
class Schedule:
    """The versioned document. One per wing."""

    appliances: list[Appliance]
    bookings: list[Booking] = field(default_factory=list)
    waitlist: list[tuple[str, int]] = field(default_factory=list)  # (user, desired slot)
    version: int = 0

    cap_w: float = DEFAULT_CAP_W
    horizon_min: int = 240
    shower_litres: float = 12.0

    # Window minute at which `appliances[*].temp_c` was last advanced.
    # None means "never advanced since the wing was created".
    #
    # Temperature is not a fact we store and trust; it is a value we
    # derive from (last known temperature, elapsed time, whether power
    # was available). This field is the "when" half of that, and
    # without it the derivation is impossible -- which is exactly the
    # hole that made the outage-recovery story true in the simulator
    # and false in the deployed system.
    last_updated_min: int | None = None

    # Wall-clock instant of that same reading, as epoch seconds.
    #
    # The window minute alone is not enough, and the reason is a day
    # boundary: Monday 07:30 and Tuesday 07:30 are both window minute
    # 60, so a purely relative gap computes as zero and the tanks never
    # cool overnight. The absolute stamp is what makes "how long has it
    # really been?" answerable.
    last_updated_at: int | None = None

    # A pinned wing clock, set when the tick is driven by hand.
    #
    # Without it the system has two clocks: the one being stepped
    # through a morning, and the wall clock every other request reads.
    # They disagree by hours, so check-in gets judged against 16:38
    # and refused, and the board reports a load from a minute that is
    # off the end of the forecast. None means real time, which is what
    # production always uses.
    demo_now_min: int | None = None

    def copy(self) -> "Schedule":
        return Schedule(
            appliances=[
                Appliance(id=a.id, tank=a.tank, temp_c=a.temp_c)
                for a in self.appliances
            ],
            bookings=list(self.bookings),
            waitlist=list(self.waitlist),
            version=self.version,
            cap_w=self.cap_w,
            horizon_min=self.horizon_min,
            shower_litres=self.shower_litres,
            last_updated_min=self.last_updated_min,
            last_updated_at=self.last_updated_at,
            demo_now_min=self.demo_now_min,
        )

    # ------------------------------------------------------------------
    # Translating bookings into scheduler input
    # ------------------------------------------------------------------

    def _active(self) -> list[Booking]:
        """Bookings that still want the circuit.

        RELEASED and CANCELLED are gone. COMPLETED is finished -- the
        shower happened, and continuing to hold that tank at setpoint
        burns capacity a pending booking could use.

        BOOKED deliberately counts. Heating has to start before the
        user confirms: the confirmation ping goes out fifteen minutes
        before the slot and the tank needs twenty minutes, so waiting
        for it would guarantee cold water.
        """
        dead = {
            BookingState.RELEASED,
            BookingState.CANCELLED,
            BookingState.COMPLETED,
        }
        return [b for b in self.bookings if b.state not in dead]

    def to_jobs_and_draws(
        self, *, actual_only: bool = False
    ) -> tuple[list[Job], list[Draw]]:
        """Heating jobs, and the water draws that go with them.

        There are two different questions here and they need different
        answers.

        *Planning* -- admission control and the forecast -- must assume
        every booking turns into a shower. If it assumed otherwise it
        would under-reserve capacity and promise water it cannot
        deliver. So `actual_only=False` emits a draw for every active
        booking at its slot.

        *Advancing real state* must assume nothing of the sort. A
        BOOKED student may never arrive, and draining their tank in the
        persisted state because the clock passed their slot records a
        shower that did not happen. So `actual_only=True` emits draws
        only where somebody actually scanned the QR, at the minute they
        scanned it.

        Getting this backwards is subtle: the tick advances state
        before it expires grace windows, so a no-show's tank was being
        emptied moments before the system worked out that nobody came.
        """
        jobs: list[Job] = []
        draws: list[Draw] = []
        for b in self._active():
            appliance = self._appliance(b.appliance_id)
            jobs.append(
                Job(
                    appliance_id=b.appliance_id,
                    deadline_min=b.slot_min,
                    target_c=appliance.tank.setpoint_c,
                    kind=JobKind.DEADLINE,
                    label=b.id,
                )
            )
            if actual_only:
                if b.checked_in_min is not None:
                    draws.append(
                        Draw(
                            appliance_id=b.appliance_id,
                            minute=b.checked_in_min,
                            litres=self.shower_litres,
                        )
                    )
            else:
                draws.append(
                    Draw(
                        appliance_id=b.appliance_id,
                        minute=b.slot_min,
                        litres=self.shower_litres,
                    )
                )
        return jobs, draws

    def _appliance(self, appliance_id: str) -> Appliance:
        for a in self.appliances:
            if a.id == appliance_id:
                return a
        raise KeyError(appliance_id)

    def feasible(self, now_min: int = 0) -> bool:
        """Can every active booking be served, starting from `now_min`?

        Starting from zero regardless of the time was wrong in a way
        that only showed up live: at 07:30 the check would happily
        spend the heating minutes between 06:30 and 07:30 that had
        already gone by, and accept a 07:45 booking it could not
        actually serve.
        """
        jobs, draws = self.to_jobs_and_draws()
        return is_feasible(
            self.appliances,
            jobs,
            draws,
            cap_w=self.cap_w,
            horizon_min=self.horizon_min,
            start_min=now_min,
        )


class Ledger:
    """Holds the authoritative schedule and applies guarded mutations."""

    def __init__(self, schedule: Schedule):
        self._schedule = schedule

    @property
    def version(self) -> int:
        return self._schedule.version

    def read(self) -> Schedule:
        """Hand out a detached copy, as a DynamoDB GetItem would."""
        return self._schedule.copy()

    def commit(self, proposed: Schedule, *, if_version: int) -> Schedule:
        """Apply `proposed` only if nobody else has written since.

        This is the ConditionExpression. Everything else in this module
        is ordinary logic; this one check is what makes concurrent
        booking correct.
        """
        if if_version != self._schedule.version:
            raise ConcurrencyError(
                f"stale write: had version {if_version}, "
                f"current is {self._schedule.version}"
            )
        proposed.version = self._schedule.version + 1
        self._schedule = proposed
        return self._schedule.copy()

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def book(
        self,
        user: str,
        appliance_id: str,
        slot_min: int,
        *,
        booking_id: str,
        now_min: int = 0,
    ) -> tuple[bool, Schedule | None]:
        """Attempt a booking. Returns (accepted, new_schedule).

        Admission control runs *before* the write: we only accept
        bookings the scheduler can actually serve. The system never
        promises hot water it cannot deliver, which is the difference
        between this and a calendar.

        Two guards sit in front of that. The request is idempotent on
        `booking_id` -- a retried or double-clicked request returns the
        existing booking rather than creating a second one, which
        previously produced two heating jobs and two water draws for
        one shower. And a room cannot hold two active bookings for the
        same slot, which is a conflict no amount of capacity can
        resolve.
        """
        for attempt in range(5):
            snapshot = self.read()
            seen_version = snapshot.version

            # Idempotency is on the whole request, not just the id.
            # `user-slot` ids collide when the same person asks for a
            # different room at the same time: the second call found
            # the first booking, reported success, and returned a room
            # the database did not hold. Terminal bookings count too --
            # a cancelled id must not be quietly reused.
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

            if not candidate.feasible(now_min):
                return False, None

            try:
                return True, self.commit(candidate, if_version=seen_version)
            except ConcurrencyError:
                # Someone else wrote first. Their booking may have used
                # the capacity we were counting on, so we re-check from
                # scratch rather than retrying blindly.
                continue

        return False, None

    def nearest_feasible_slot(
        self,
        user: str,
        appliance_id: str,
        desired_min: int,
        *,
        step_min: int = 5,
        search_minutes: int = 120,
        now_min: int = 0,
    ) -> int | None:
        """The answer to 'that slot is full, when can I shower?'

        Walks forward from the desired time testing feasibility. This is
        what turns a rejection into something useful.
        """
        snapshot = self.read()
        for offset in range(0, search_minutes + 1, step_min):
            trial_slot = max(desired_min + offset, now_min)
            if trial_slot >= snapshot.horizon_min:
                break
            candidate = snapshot.copy()
            candidate.bookings.append(
                Booking(
                    id="__probe__",
                    user=user,
                    appliance_id=appliance_id,
                    slot_min=trial_slot,
                )
            )
            if candidate.feasible(now_min):
                return trial_slot
        return None

    def _set_state(
        self,
        booking_id: str,
        state: BookingState,
        *,
        checked_in_min: int | None = None,
    ) -> Schedule:
        for attempt in range(5):
            snapshot = self.read()
            seen = snapshot.version
            found = False
            new_bookings = []
            for b in snapshot.bookings:
                if b.id == booking_id:
                    check_transition(b.state, state)
                    fields = {"state": state}
                    if checked_in_min is not None:
                        fields["checked_in_min"] = checked_in_min
                    new_bookings.append(replace(b, **fields))
                    found = True
                else:
                    new_bookings.append(b)
            if not found:
                raise KeyError(booking_id)
            snapshot.bookings = new_bookings
            try:
                return self.commit(snapshot, if_version=seen)
            except ConcurrencyError:
                continue
        raise ConcurrencyError("could not commit state change after retries")

    def confirm(self, booking_id: str) -> Schedule:
        return self._set_state(booking_id, BookingState.CONFIRMED)

    def check_in(self, booking_id: str, now_min: int) -> Schedule:
        """QR scanned at the bathroom door.

        Only valid inside the slot window. The scan proves an account
        holder was physically at the door at the right time -- not that
        it was the right person, which the system deliberately does not
        try to establish. See the threat model in the README.
        """
        snapshot = self.read()
        booking = next((b for b in snapshot.bookings if b.id == booking_id), None)
        if booking is None:
            raise KeyError(booking_id)
        window_end = booking.slot_min + booking.grace_min
        if not (booking.slot_min - 2 <= now_min <= window_end):
            raise ValueError(
                f"check-in at {now_min} outside window "
                f"[{booking.slot_min - 2}, {window_end}]"
            )
        return self._set_state(
            booking_id, BookingState.CHECKED_IN, checked_in_min=now_min
        )

    def expire_grace(self, now_min: int) -> list[str]:
        """Release every booking whose grace window has passed un-checked-in.

        Returns the ids released. The freed capacity is immediately
        available, so the caller promotes from the waitlist.
        """
        released: list[str] = []
        snapshot = self.read()
        seen = snapshot.version
        new_bookings = []
        for b in snapshot.bookings:
            past_grace = now_min > b.slot_min + b.grace_min
            not_present = b.state in {BookingState.BOOKED, BookingState.CONFIRMED}
            if past_grace and not_present:
                new_bookings.append(replace(b, state=BookingState.RELEASED))
                released.append(b.id)
            else:
                new_bookings.append(b)
        if released:
            snapshot.bookings = new_bookings
            self.commit(snapshot, if_version=seen)
        return released

    def promote_from_waitlist(self, *, id_prefix: str = "promoted") -> list[str]:
        """Offer freed capacity to whoever is waiting.

        Same race condition as booking, so it goes through the same
        guarded path.
        """
        promoted: list[str] = []
        snapshot = self.read()
        for index, (user, desired) in enumerate(list(snapshot.waitlist)):
            appliance_id = self._free_appliance_for(user)
            if appliance_id is None:
                continue
            booking_id = f"{id_prefix}-{user}-{desired}"
            accepted, _ = self.book(
                user, appliance_id, desired, booking_id=booking_id
            )
            if accepted:
                promoted.append(booking_id)
                current = self.read()
                seen = current.version
                current.waitlist = [
                    row for row in current.waitlist if row != (user, desired)
                ]
                try:
                    self.commit(current, if_version=seen)
                except ConcurrencyError:
                    pass
        return promoted

    def _free_appliance_for(self, user: str) -> str | None:
        snapshot = self.read()
        taken = {
            b.appliance_id
            for b in snapshot.bookings
            if b.state
            not in {BookingState.RELEASED, BookingState.CANCELLED,
                    BookingState.COMPLETED}
        }
        for a in snapshot.appliances:
            if a.id not in taken:
                return a.id
        return None


# ----------------------------------------------------------------------
# Usage detection
# ----------------------------------------------------------------------


def usage_threshold_kwh(
    tank: Tank, *, min_shower_litres: float = 6.0, margin: float = 0.5
) -> float:
    """Energy threshold above which we conclude water was actually drawn.

    Derived, not tuned. The smallest draw we are willing to call a
    shower is `min_shower_litres`. Mixing that much cold water into the
    tank drops it by a known amount, and reheating costs a known
    m*c*dT. Half that figure is the threshold, which sits well above
    standing-loss top-up and well below a real shower.

    For a 15 L / 2 kW tank at 60 C with 15 C inlet:
        6 L drawn       -> tank falls to ~42 C -> ~0.31 kWh to recover
        threshold        ~0.16 kWh
        standing loss     ~0.03 kWh per hour
        a 12 L shower     ~0.63 kWh

    Roughly twentyfold separation between the two cases, which is why
    this needs a threshold and not a classifier.
    """
    after_draw = tank.draw(tank.setpoint_c, min_shower_litres)
    return tank.energy_to_reheat_kwh(after_draw, tank.setpoint_c) * margin


def water_was_used(
    energy_kwh_in_window: float, tank: Tank, *, min_shower_litres: float = 6.0
) -> bool:
    """Post-hoc audit of whether a slot was really used.

    This is NOT the real-time signal -- the reheat only shows up after
    the shower is over, so release decisions run off QR check-in. What
    this corrects is the no-show counter, and it catches the case
    check-in cannot: someone who scans the QR and then walks away.

    Known blind spot: if the user switches the geyser off after
    showering, no reheat happens and this returns False. Some cases are
    simply undetectable from power alone, and claiming otherwise would
    be worse than saying so.
    """
    return energy_kwh_in_window >= usage_threshold_kwh(
        tank, min_shower_litres=min_shower_litres
    )
