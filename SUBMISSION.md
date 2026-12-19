# GeyserGrid

**Winter peak-load manager for a shared hostel circuit.**

| | |
|---|---|
| Repository | https://github.com/aniketraj1024/geysergrid |
| Live API | https://puvjdnl2yh.execute-api.ap-south-1.amazonaws.com |
| Dashboard | https://geysergrid-board.amplify.app |
| Built by | Aniket Raj, IIT Guwahati — solo |

---

## The problem

A hostel wing runs on one electrical circuit. At 230 V and 32 A that
circuit carries 7,360 W. A storage geyser draws 2,000 W.

**So three can run at once. Not four.**

Twelve people want a hot shower between 07:00 and 08:30. Today the
coordination mechanism is shouting down the corridor, and the outcome
is either a tripped breaker or four people washing in cold water.

Measured from the simulator, with everyone switching on about twenty
minutes before their own slot:

```
07:10   10000 W   over cap by 2640 W  -- breaker trips
07:25   10000 W   over cap by 2640 W  -- breaker trips
07:40    8000 W   over cap by  640 W  -- breaker trips

baseline peak 10000 W — 1.4x the circuit rating
```

With GeyserGrid scheduling the same twelve bookings:

```
peak draw        6000 W of 7360 W cap
cap respected    True
deadlines missed 0
energy used      8.80 kWh
```

---

## What it does

Students book a shower slot. The system works out exactly when each
geyser must switch on to be ready, and sequences them so total draw
never crosses the breaker limit.

The feature that makes it more than a calendar is **admission
control**: before accepting a booking, it simulates the whole wing
with that booking added, starting from the current minute. If a
deadline would be missed it refuses — and says when it *could* be
served.

```
u0 … u3   ACCEPTED
u4        REFUSED — the wing cannot heat that many tanks by then
          requested 07:00  ->  nearest feasible 07:10
```

Only 90 geyser-minutes exist before 07:00 and each cold tank needs
about 20, so four is the honest maximum. The system never promises
hot water it cannot deliver.

---

## How it works

### Thermal model

The tank is a first-order system:

```
element on:   dT/dt = a − k(T − T_ambient)      a = P / (m·c)
element off:  dT/dt =   − k(T − T_ambient)
```

Each step uses the exact exponential solution rather than Euler
integration. That matters because the scheduler *interrupts* heating
to respect the cap, so the element switches on and off many times
before a deadline — there is no closed form for the whole trajectory,
but there is one per step.

15 L at 2 kW heats from 22 °C to 60 °C in about 20 minutes. Standing
loss is roughly 1.5 K/hour.

### Scheduling

Time is discretised into minutes. Each pending job gets a slack value:

```
slack = (deadline − now) − minutes_of_heating_still_needed
```

Sort ascending, admit greedily while capacity remains. Three job
classes are scheduled differently: deadline-bound (a geyser before a
booked shower), deferrable (a washing machine — soaks up spare
capacity), interruptible (a room heater — holds a band, can be cycled).

This is resource-constrained scheduling, NP-hard in general, so this
is a heuristic. Earliest-deadline-first is optimal for a single
preemptive resource; the capacity constraint makes subset selection a
packing problem that greedy slack ordering does not solve optimally.
Constructed cases exist where a different subset saves a deadline this
one misses. Admission control compensates — rather than scheduling
perfectly, the system refuses what it cannot serve.

### Concurrency

Two students hit 07:45 at the same instant. Read-then-write loses one
booking silently, and the wing ends up oversubscribed — the breaker
trip the whole system exists to prevent.

The schedule is a versioned document in DynamoDB:

```
read (version N) → admission control → UpdateItem
    ConditionExpression: "version = :N"
    ConditionalCheckFailedException → re-read, re-check, retry
```

The condition guards the **whole schedule**, not one slot row, because
capacity is a property of the set: two people booking two *different*
slots can still jointly break feasibility.

### Failure handling

**No-shows.** Check-in is a code on the bathroom door, valid only
during the slot window. No check-in within the grace period and the
heating cycle is cancelled, the slot released, the capacity freed.

**Did they actually shower?** A 12 L draw drops the tank to ~24 °C and
costs ~0.63 kWh to recover; an idle hour costs ~0.03 kWh. Twentyfold
separation, so the detector is a threshold — and the threshold is
*derived* from m·c·ΔT, not tuned against examples.

**Planned versus actual draws.** Planning assumes every booking becomes
a shower, because assuming otherwise under-reserves capacity. Advancing
real state assumes nothing: a draw is recorded only where somebody
checked in. Getting this backwards drains a no-show's tank in the
persisted state and records a shower that never happened.

**Power cuts.** Temperature is never stored as a believed fact. It is
stored as a reading taken at a known time, and every reader derives
the present from that plus whether power was available in between. An
outage is just a window where the heating input was zero, which the
cooling model already handles — so recovery needs no special case.
Restoration is staggered, which matters because when power returns
every tank is cold and every thermostat closes at once, a bigger spike
than the morning rush that motivated the project.

```
$ python demo.py --outage
  [outage] power out 07:20-07:50
  peak draw        6000 W of 7360 W cap
  cap respected    True
  deadlines missed 4
      room-06 was not ready at 07:45
      room-07 was not ready at 07:45
      room-08 was not ready at 08:00
      room-09 was not ready at 08:00
```

Four deadlines missed and reported honestly, cap held throughout.

---

## AWS architecture

| Service | Doing what | Why it is not decorative |
|---|---|---|
| **DynamoDB** | Versioned schedule, bookings, telemetry | Conditional writes solve a genuine race condition |
| **Lambda** | Admission control, scheduler, state recovery | The solver itself |
| **EventBridge Scheduler** | Minute tick: advance state, expire grace, replan | A scheduler driving a scheduler; every trigger idempotent |
| **API Gateway** | HTTP API | — |
| **Amplify** | Hosts the wing board | — |

Deployed with AWS SAM. `template.yaml` is in the repository.

---

## Testing

**99 tests.** Store and handler tests run against `moto`, so the
DynamoDB conditional-write logic is verified without an AWS account.

The headline one is `test_cap_is_never_breached_under_random_load`:
200 randomised booking patterns, deliberately including impossible
ones. The scheduler may miss deadlines under impossible demand. It is
never permitted to exceed the cap.

```
py -m pip install -r requirements-dev.txt
py -m pytest -q
```

---

## What this is not

Stated plainly, because a prototype that oversells itself is worth
less than one that knows its own edges.

- **It simulates; it does not actuate.** Without a relay the system
  advises rather than controls, and the cap guarantee holds only if
  people comply. One smart plug switching one real appliance closes
  this gap and is the highest-value addition left.
- **Outage detection is inferred, not sensed.** A gap between ticks is
  treated as "no power available," which is conservative but is not
  real power telemetry. A device heartbeat would make it real.
- **Check-in is a button, not a camera.** The QR flow is designed and
  documented; the dashboard simulates it.
- **Perfect mixing** is assumed on draw. Real tanks stratify, so the
  first litres out are hotter than modelled and the last are colder.
- **Interruptible appliances are simulator-only.** The class works
  inside a simulation run, but nothing in the deployed path generates
  interruptible jobs.
- **Greedy scheduling is not optimal**, as described above.

### Threat model

> Assumes cooperative users in a small, known group. Not designed
> against adversarial abuse. Defection is deterred socially, not
> technically.

Check-in proves an account holder was at the door at the right time —
not that it was the right person. That is deliberate: the property the
system guarantees is that total draw stays under the cap and hot water
exists when a slot opens, and neither depends on who walks through the
door.

---

## AI tools used

Required disclosure.

**Claude (Anthropic)** was used throughout, for implementation,
debugging and review. It wrote most of the code in this repository,
including the thermal model, the scheduler, the DynamoDB layer, the
Lambda handlers and the dashboard.

What that leaves as mine: choosing the problem and arguing it down
from three weaker ideas, the circuit and tank figures, every design
decision about scope, the AWS account and deployment, running the
verification passes, and the bugs found by testing the thing rather
than reading it — the stalled clock, the frozen tank temperatures, the
preflight that blocked the admin header.

Several bugs were found by review and fixed in response: the circuit
arithmetic was wrong in the first draft, the minute tick released
every booking once the scheduling window closed, interruptible
hysteresis had no latch, and no-show bookings were draining their
tanks in persisted state.

No other AI coding tools were used.

---

## Where it goes next

The engine is not really about geysers. It is a scheduler for any
shared, power-constrained resource with deadlines: washing machines,
EV chargers, lab equipment. The three job classes and the cap are the
general part; the thermal model is the only geyser-specific piece.
