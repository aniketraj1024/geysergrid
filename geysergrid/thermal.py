"""Thermal model for a storage water heater (geyser).

The tank is a first-order linear system. Over any interval where the
heating element state does not change:

    element on:   dT/dt = a - k*(T - T_ambient)        a = P / (m*c)
    element off:  dT/dt =   - k*(T - T_ambient)

Both have the same closed form, and we use it instead of Euler
integration. It is exact, unconditionally stable, and lets us take
one-minute steps without accumulating error:

    T(t) = T_ss + (T0 - T_ss) * exp(-k*t)

    element on:   T_ss = T_ambient + a/k
    element off:  T_ss = T_ambient

Why this matters for the scheduler: the scheduler *interrupts* heating
to respect the power cap, so the element switches on and off many times
before a deadline. There is no single closed form for the whole
trajectory, but there is one per step -- so we step, and stay exact.

A note you should be able to defend: a/k comes out around 3000 C for a
real geyser, which is physically absurd as an equilibrium but correct
as a model artifact. It says the element overwhelms standing heat loss
by roughly three orders of magnitude, which is why heating looks almost
perfectly linear over the working range. What actually stops the tank
at setpoint is the thermostat, not thermal equilibrium.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Specific heat capacity of water, J/(kg*K).
C_WATER = 4186.0

# 1 litre of water ~ 1 kg. Good to better than 0.5% over our temperature
# range, and far inside the error of every other number here.
KG_PER_LITRE = 1.0


@dataclass(frozen=True)
class Tank:
    """Physical parameters of one storage geyser.

    Defaults are a common Indian hostel unit. Replace `volume_l` and
    `power_w` with the numbers off the actual label before you quote
    any of this in the writeup -- the whole premise rests on them.
    """

    volume_l: float = 15.0
    power_w: float = 2000.0
    setpoint_c: float = 60.0
    ambient_c: float = 18.0
    inlet_c: float = 15.0

    # Standing loss, expressed the way a spec sheet does: degrees lost
    # per hour at a 40 K gap between tank and room. Converted to the
    # rate constant k in __post_init__ territory below.
    standing_loss_k_per_hour: float = 1.5
    standing_loss_reference_delta: float = 40.0

    @property
    def mass_kg(self) -> float:
        return self.volume_l * KG_PER_LITRE

    @property
    def k(self) -> float:
        """Newton cooling rate constant, 1/s.

        dT/dt = -k*(T - T_amb), so at the reference gap:
            loss_per_second = k * reference_delta
        """
        loss_per_second = self.standing_loss_k_per_hour / 3600.0
        return loss_per_second / self.standing_loss_reference_delta

    @property
    def a(self) -> float:
        """Temperature rise rate from the element alone, K/s."""
        return self.power_w / (self.mass_kg * C_WATER)

    def steady_state_c(self, heating: bool) -> float:
        if heating:
            return self.ambient_c + self.a / self.k
        return self.ambient_c

    def step(self, temp_c: float, seconds: float, heating: bool) -> float:
        """Advance the tank temperature by `seconds`.

        Exact solution of the linear ODE over the step. The thermostat
        is modelled as a hard clamp at setpoint: a real one cycles
        around a deadband, which changes nothing the scheduler cares
        about and would add a parameter we cannot measure.
        """
        t_ss = self.steady_state_c(heating)
        decay = math.exp(-self.k * seconds)
        new_temp = t_ss + (temp_c - t_ss) * decay
        if heating:
            return min(new_temp, self.setpoint_c)
        return new_temp

    def seconds_to_reach(self, temp_c: float, target_c: float) -> float:
        """Continuous element-on time needed to get from temp_c to target_c.

        Inverting T(t) = T_ss + (T0 - T_ss)*exp(-k*t):

            t = -(1/k) * ln( (target - T_ss) / (T0 - T_ss) )

        Returns 0.0 if already at or above target. Returns math.inf if
        the target is above what the element can sustain, which cannot
        happen with a sane setpoint but is worth not silently lying
        about.
        """
        if temp_c >= target_c:
            return 0.0

        t_ss = self.steady_state_c(heating=True)
        if target_c >= t_ss:
            return math.inf

        return -(1.0 / self.k) * math.log((target_c - t_ss) / (temp_c - t_ss))

    def minutes_to_reach(self, temp_c: float, target_c: float) -> float:
        secs = self.seconds_to_reach(temp_c, target_c)
        return secs / 60.0 if secs != math.inf else math.inf

    def draw(self, temp_c: float, litres: float) -> float:
        """Temperature after drawing `litres` of hot water.

        Cold inlet water replaces what leaves, and we assume the tank
        mixes perfectly. Real tanks stratify, which means the first
        litres out are hotter than this predicts and the last are
        colder. Perfect mixing is the conservative, defensible
        simplification: it understates how good the early shower is and
        overstates how good the late one is, and it needs no parameter
        we cannot measure.
        """
        if litres <= 0:
            return temp_c
        fraction_replaced = min(litres / self.volume_l, 1.0)
        return temp_c * (1.0 - fraction_replaced) + self.inlet_c * fraction_replaced

    def energy_to_reheat_kwh(self, from_c: float, to_c: float) -> float:
        """Energy needed to lift the whole tank from one temperature to another.

        This is what separates "someone showered" from "nobody did" in
        the usage detector: the threshold is derived from m*c*dT, not
        tuned against examples.
        """
        if to_c <= from_c:
            return 0.0
        joules = self.mass_kg * C_WATER * (to_c - from_c)
        return joules / 3_600_000.0
