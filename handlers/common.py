"""Shared helpers for the Lambda handlers.

Handlers are deliberately thin. All the interesting logic -- the
thermal model, the scheduler, admission control, the version guard --
lives in the `geysergrid` package and is tested without AWS. These
functions translate HTTP and EventBridge events into calls on that
package and translate the results back. If a handler starts growing
business logic, it belongs in the package instead.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

# The scheduling window runs from this hour, local time. Minute 0 of
# every Schedule is this wall-clock time today.
WINDOW_START_HOUR = int(os.environ.get("WINDOW_START_HOUR", "6"))
WINDOW_START_MINUTE = int(os.environ.get("WINDOW_START_MINUTE", "30"))

# India Standard Time. Hardcoded rather than taken from the Lambda's
# locale, which is always UTC.
LOCAL_TZ = timezone(timedelta(hours=5, minutes=30))


def now_minute(now: datetime | None = None) -> int:
    """Minutes since the window start, in local time.

    Can be negative before the window opens, which callers should treat
    as "nothing scheduled yet" rather than clamping -- a negative value
    is information, and silently turning it into zero would make a
    02:00 request look like a 06:30 one.

    DEMO_NOW_MINUTE pins the clock. The morning rush happens at 07:30
    and you will not be filming at 07:30, so the demo needs to be able
    to say what time it is. Set it in the Lambda environment while
    recording and unset it afterwards -- a deployment that lies about
    the time is fine for a video and not fine for anything else.
    """
    pinned = os.environ.get("DEMO_NOW_MINUTE")
    if pinned not in (None, ""):
        return int(pinned)

    now = now or datetime.now(LOCAL_TZ)
    local = now.astimezone(LOCAL_TZ)
    start = local.replace(
        hour=WINDOW_START_HOUR,
        minute=WINDOW_START_MINUTE,
        second=0,
        microsecond=0,
    )
    return int((local - start).total_seconds() // 60)


def now_epoch(now: datetime | None = None) -> int:
    """Absolute wall-clock instant, epoch seconds.

    Window minutes repeat every day, so they cannot answer "how long
    has it really been?" across a day boundary. This can.
    """
    return int((now or datetime.now(LOCAL_TZ)).timestamp())


def effective_now(now: int, horizon_min: int) -> int:
    """The minute admission control should plan from.

    Inside the window, that is simply now. Outside it, bookings are
    being made for a window that has not opened yet, so planning starts
    at its beginning. Without this, every booking made in the evening
    would be rejected as "in the past" -- technically defensible, and
    useless.
    """
    return now if 0 <= now < horizon_min else 0


def minutes_until_planning_start(last_updated_at: int | None,
                                 now: datetime | None = None) -> float:
    """How long the tanks cool before the window being planned for opens.

    Booking at 21:00 for tomorrow's 07:00 shower is planned from minute
    zero -- the next window's opening. So the starting temperature for
    that simulation is not tonight's, it is tomorrow's at 06:30, after
    the tanks have sat unheated all night.

    Cooling only to "now" quietly overstates how hot the wing will be
    when the morning starts, which makes an impossible rush look
    servable.
    """
    if last_updated_at is None:
        return 0.0

    local = (now or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    opens = local.replace(
        hour=WINDOW_START_HOUR,
        minute=WINDOW_START_MINUTE,
        second=0,
        microsecond=0,
    )
    if local >= opens:
        opens = opens + timedelta(days=1)

    span = (opens.timestamp() - last_updated_at) / 60.0
    return max(0.0, min(span, 48 * 60))


def clock(minute: int) -> str:
    """Render a window minute as HH:MM for humans."""
    total = WINDOW_START_HOUR * 60 + WINDOW_START_MINUTE + minute
    total %= 24 * 60
    return f"{total // 60:02d}:{total % 60:02d}"


def parse_hhmm(value: str) -> int:
    """'07:45' -> window minute."""
    hh, mm = (int(part) for part in value.split(":"))
    return hh * 60 + mm - (WINDOW_START_HOUR * 60 + WINDOW_START_MINUTE)


def response(status: int, body: Any) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "content-type": "application/json",
            # The board is served from Amplify on a different origin.
            "access-control-allow-origin": "*",
            # Every custom header the board sends must be listed here
            # or the browser blocks the request at preflight, before
            # the Lambda is ever reached. x-admin-token was missing,
            # which broke exactly the two routes that use it.
            "access-control-allow-headers": "content-type, x-admin-token",
            "access-control-allow-methods": "GET,POST,DELETE,OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }


def body_of(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64

        raw = base64.b64decode(raw).decode()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}
