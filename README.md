# GeyserGrid — winter peak-load manager for a shared hostel circuit

A hostel wing sits on one electrical circuit with a hard watt limit.
Twelve people want hot showers inside the same ninety minutes. Today
everyone flips their own switch, the loads stack, and the breaker
trips — or the last four get cold water.

GeyserGrid books shower slots, computes exactly when each geyser must
switch on to be ready, and sequences them so total draw never crosses
the circuit rating.

```
WITHOUT THE SCHEDULER          WITH IT
  peak 10000 W                   peak 6000 W
  1.4x the cap                   cap respected
  breaker trips 3x               0 deadlines missed
```

## The numbers this rests on

| Quantity | Value | Where it comes from |
|---|---|---|
| Geyser rating | 2000 W | label on a 15 L storage unit |
| Tank volume | 15 L | same |
| Setpoint | 60 °C | thermostat |
| Inlet temperature | 15 °C | Guwahati, December |
| Circuit cap | 7360 W | 230 V × 32 A wing feeder → **3 geysers** |

**Verify the wattage and the breaker rating against your own hardware
before quoting any of this.** The arithmetic is load-bearing: a single
16 A circuit is 3680 W and carries exactly *one* 2000 W geyser, not
two. `tests/test_scheduler.py::test_three_geysers_fit_four_do_not`
asserts this rather than leaving it in prose, because an earlier draft
of this project got it wrong.

## How it works

**Thermal model** (`geysergrid/thermal.py`) — the tank is a first-order
system, `dT/dt = a − k(T − T_ambient)`. Each step uses the exact
exponential solution rather than Euler integration, because the
scheduler interrupts heating to respect the cap, so the element
switches on and off many times before a deadline. There's no closed
form for the whole trajectory, but there is one per step.

**Scheduler** (`geysergrid/scheduler.py`) — time is discretised into
minutes. Each pending job gets a slack value:

```
slack = (deadline − now) − minutes_of_heating_still_needed
```

Sort ascending, admit greedily while capacity remains. Three job
classes are scheduled differently: deadline-bound (a geyser before a
booked shower), deferrable (a washing machine, loose deadline, soaks up
spare capacity), interruptible (a room heater, holds a band, can be
cycled).

**Admission control** (`geysergrid/booking.py`) — before accepting a
booking, simulate the whole wing with it added, **starting from the
current minute**. If a deadline would be missed, refuse and suggest
the nearest slot that works. The system never promises hot water it
cannot deliver; that is the difference between this and a calendar.

Starting from the current minute rather than from the start of the
window matters more than it sounds: a check that always began at 06:30
would cheerfully spend heating time that had already elapsed, and
accept a 07:45 booking at 07:30 that it could not serve.

Bookings are idempotent on their id, so a retry or a double-click
returns the existing booking instead of creating a second heating job
and a second water draw for one shower. Two active bookings cannot
hold the same room at the same minute.

**Concurrency** — the schedule is a versioned document. Every mutation
goes through `commit(proposed, if_version=N)`, which refuses if the
version moved. This is optimistic concurrency control and it maps
one-to-one onto DynamoDB:

```
GetItem (version N) → admission control → UpdateItem
    ConditionExpression: "version = :N"
    ConditionalCheckFailedException → re-read, re-check, retry
```

It guards the *whole schedule*, not a per-slot row, because capacity is
a property of the set of bookings: two people booking two different
slots can still jointly break feasibility.

**Thermostat deadband** — a tank that reaches setpoint holds until it
has lost 2 °C before asking for the element again, which is what a real
thermostat does. Without it a tank that arrived early cycled on and off
every minute until its deadline: physically wrong, and it cost 1.5 kWh
a morning on a twelve-room wing (10.27 kWh down to 8.80). The deadline
check uses the same band, since "hot enough" has to mean one thing to
both.

**Planned draws versus actual draws** — these are different questions
and they get different answers. Planning assumes every booking becomes
a shower, because assuming otherwise would under-reserve capacity.
Advancing *real* state assumes nothing: a draw is applied only where
somebody actually scanned the QR, at the minute they scanned it.
Getting this backwards drains a no-show's tank in the persisted state
and records a shower that never happened — and because the tick
advances state before it expires grace windows, that is exactly what
used to occur.

**Usage detection** — a 12 L shower drops the tank to ~24 °C and costs
~0.63 kWh to recover; an idle hour costs ~0.03 kWh. Roughly twentyfold
separation, so the detector is a threshold, and the threshold is
*derived* from `m·c·ΔT` rather than tuned against examples.

**Outage recovery** — tank temperature is never stored as a believed
fact. It is stored as a reading taken at a known time (`temp_c`, plus
`last_updated_min` for the simulation timeline and `last_updated_at`
as an absolute instant), and every reader derives the present from those
two plus whether power was available in between. The minute tick
integrates each tank forward and writes the result back, so the
derivation is real in the deployed system and not only in the
simulator. A gap longer than a few minutes means the tick was not
running, so there is no evidence heating happened: the gap is replayed
as an outage rather than as a plan assumed to have been followed.

The absolute stamp is there because window minutes repeat daily:
Monday 07:30 and Tuesday 07:30 are both minute 60, so a purely
relative gap says no time has passed and the tanks never cool
overnight. An outage is just a window where the heating input was
zero, which the cooling model already handles. Nothing about recovery
is special-cased: the scheduler finds every tank colder than expected
and reschedules from actual state. Restoration is staggered, which
matters because when power returns every tank in the wing is cold and
every thermostat wants to close at once — a bigger spike than the
original problem.

## Running it

```bash
py -m pip install -r requirements-dev.txt
py -m pytest -q              # 96 tests
py demo.py                   # normal morning
python demo.py --noshow      # someone books and never turns up
python demo.py --outage      # power cut 07:20–07:50, staggered restart
```

## The invariant

`test_cap_is_never_breached_under_random_load` runs 200 randomised
booking patterns, including deliberately impossible ones. The scheduler
is permitted to miss deadlines under impossible demand. It is never
permitted to exceed the cap. If that test fails, the project has
failed.

## Threat model

> Assumes cooperative users in a small, known group. Not designed
> against adversarial abuse. Defection is deterred socially, not
> technically.

Check-in is a QR code on the bathroom door, valid only during the slot
window. It proves an account holder was physically at the door at the
right time — not that it was the right person. That is deliberate. The
property the system actually guarantees is that total draw stays under
the cap and hot water exists when a slot opens, and neither depends on
who walks through the door. Identity verification would need hardware
and buys nothing the invariant cares about.

## Known limitations

- **It simulates; it does not actuate.** Without a relay the system
  advises rather than controls, and the cap guarantee holds only if
  people comply. One smart plug switching one real appliance closes
  this gap and is the highest-value addition left.
- **Perfect mixing** is assumed on draw. Real tanks stratify, so the
  first litres out are hotter than modelled and the last are colder.
  Conservative in the direction that matters, and needs no parameter
  we cannot measure.
- **Usage detection is post-hoc** — the reheat only appears after the
  shower ends, so release decisions run off check-in, not power. And if
  the user switches the geyser off afterwards, no reheat happens and
  the draw is undetectable. Some cases simply cannot be read from power
  alone.
- **Interruptible appliances are simulator-only.** The job class and
  its hysteresis latch work inside a single simulation run, but the
  latch is not persisted between Lambda invocations — and nothing in
  the deployed path generates interruptible jobs, since every booking
  produces a deadline-bound one. Treat the three-class scheduler as
  demonstrated in the simulator, not as running in production.
- **No waitlist.** When a no-show frees capacity it simply becomes
  available again; nobody is automatically offered it. The scheduling
  and concurrency story is the interesting part and a half-built queue
  on top of it would not have made it better.
- **Greedy scheduling is not optimal.** EDF is optimal for one
  preemptive resource; the capacity constraint makes subset selection a
  packing problem that slack ordering does not solve optimally.
  Constructed cases exist where a different subset saves a deadline we
  miss. Admission control compensates: we refuse what we cannot serve
  rather than scheduling perfectly.

## Four questions to be able to answer cold

1. Derive the preheat start time from the thermal model.
2. Why EDF-on-slack, and where does it fail?
3. Why a conditional write and not read-then-write?
4. How is state recovered after a partition?

## The board

`web/index.html` is the wing board: one self-contained file, no build step
and no dependencies. Open it, paste your API URL and admin token, press
Connect.

It shows the forecast power draw against the circuit cap, each tank's
temperature, the booking table, and a booking form that surfaces the
refusal-with-alternative. The demo controls drive the wing clock by hand,
because the rush is at 07:30 and nobody records a video at 07:30.

Host it on Amplify:

```bash
cd web && zip -r ../board.zip . && cd ..
```

Then in the Amplify console choose **Deploy without Git**, drag `board.zip`
in, and you have a public URL. Connecting the GitHub repo works too and
redeploys on push, but manual upload is faster when the whole site is one
file.

Locally, `py -m http.server 8000 --directory web` and open
`http://localhost:8000`. The API sends `access-control-allow-origin: *`,
so either origin works.

## Deploying

Needs the AWS SAM CLI and credentials from an **IAM user**, not root.

```bash
sam build
sam deploy --guided          # first time; accept the defaults
```

The guided deploy writes `samconfig.toml`, after which `sam deploy` on
its own is enough. It prints an `ApiUrl`. Then:

```bash
API=https://xxxx.execute-api.ap-south-1.amazonaws.com

curl -X POST $API/wing
curl -X POST $API/bookings \
  -H 'content-type: application/json' \
  -d '{"user":"aniket","room":"room-00","at":"07:30"}'
curl $API/wing
```

### Resetting between demo takes

`DELETE /wing` wipes the wing so `POST /wing` can recreate it clean.
Everything else in this API is read-or-append and survives being poked
at; this one route destroys state, so it needs a shared secret. Deploy
with a token:

```bash
sam deploy --parameter-overrides AdminToken=pick-something-long
```

```bash
curl -X DELETE $API/wing -H "x-admin-token: pick-something-long"
```

With no token configured the route is disabled entirely — a
misconfiguration should fail closed rather than leave a public reset
button on the internet.

Override the circuit rating at deploy time once you've read your own
board:

```bash
sam deploy --parameter-overrides CapW=3680 GeyserW=2000 Rooms=12
```

Everything here is free-tier sized: on-demand DynamoDB, two small
arm64 Lambdas, an HTTP API. The minute tick is ~43,000 invocations a
month; if that bothers you, narrow the schedule expression in
`template.yaml` to the morning window.

### Driving the clock for the demo

The morning rush is at 07:30 and you will not be filming at 07:30.

- `tick` accepts `{"now_minute": 60}` in the event, so you can step a
  whole morning from the console or the CLI.
- `DEMO_NOW_MINUTE` in the Lambda environment pins the clock for the
  API too, so check-in windows line up while recording.

Unset it after filming. A deployment that lies about the time is fine
for a video and not fine for anything else.

## Layout

```
geysergrid/
  thermal.py     tank model, exact integration, usage energetics
  scheduler.py   EDF-on-slack under a power cap, outage injection
  booking.py     lifecycle, admission control, in-memory version guard
  store.py       the same, on DynamoDB, with ConditionExpression
web/
  index.html     the wing board: chart, rooms, booking, demo controls
handlers/
  api.py         HTTP routes
  tick.py        minute tick: state advance, grace expiry, replan
  common.py      time window, response shaping
tests/           96 tests; store and handler tests run on moto, no AWS
requirements.txt      Lambda runtime deps (boto3 only)
requirements-dev.txt  adds pytest and moto for the test suite
template.yaml    SAM: table, two Lambdas, HTTP API, schedule
demo.py          a simulated morning in the terminal
```

The dependency direction is one-way: `handlers` depends on
`geysergrid`, never the reverse, and nothing in `geysergrid/` except
`store.py` imports boto3. That is why the scheduler and the booking
logic are tested without AWS at all, and why swapping DynamoDB for
anything else would touch one file.
