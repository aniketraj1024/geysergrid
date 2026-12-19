"""Tests for the tank model.

These check the physics against hand calculations. If you change the
tank parameters after reading the real label, these numbers move --
update the expected values, do not loosen the tolerances.
"""

import math

import pytest

from geysergrid.thermal import C_WATER, Tank


def test_heating_time_matches_hand_calculation():
    """15 L, 2 kW, 25 C -> 60 C should take about 18.5 minutes.

    Hand check, ignoring standing loss:
        energy = m*c*dT = 15 * 4186 * 35 = 2,197,650 J
        time   = energy / power = 2,197,650 / 2000 = 1098.8 s = 18.3 min

    The model should be a touch slower, because it also pays for heat
    leaking out while you heat.
    """
    tank = Tank(volume_l=15.0, power_w=2000.0)
    minutes = tank.minutes_to_reach(25.0, 60.0)

    assert 18.0 < minutes < 19.0
    # Strictly slower than the lossless figure.
    assert minutes > (15 * C_WATER * 35 / 2000) / 60


def test_standing_loss_matches_spec():
    """A tank 40 K above ambient should lose ~1.5 K in an hour."""
    tank = Tank(ambient_c=18.0, standing_loss_k_per_hour=1.5,
                standing_loss_reference_delta=40.0)
    start = 58.0  # exactly 40 K above ambient
    after_an_hour = tank.step(start, seconds=3600, heating=False)

    assert start - after_an_hour == pytest.approx(1.5, abs=0.05)


def test_cooling_is_asymptotic_not_linear():
    """Over a long window the tank approaches ambient, never crosses it."""
    tank = Tank(ambient_c=18.0)
    temp = 60.0
    for _ in range(500):  # 500 hours
        temp = tank.step(temp, seconds=3600, heating=False)
    assert 18.0 < temp < 18.5


def test_thermostat_clamps_at_setpoint():
    tank = Tank(setpoint_c=60.0)
    temp = tank.step(59.9, seconds=600, heating=True)
    assert temp == pytest.approx(60.0)


def test_draw_mixes_cold_water_in():
    """12 L drawn from a 15 L tank at 60 C with 15 C inlet.

        T = 60 * (3/15) + 15 * (12/15) = 12 + 12 = 24 C
    """
    tank = Tank(volume_l=15.0, inlet_c=15.0)
    assert tank.draw(60.0, 12.0) == pytest.approx(24.0)


def test_draw_larger_than_tank_gives_inlet_temperature():
    tank = Tank(volume_l=15.0, inlet_c=15.0)
    assert tank.draw(60.0, 40.0) == pytest.approx(15.0)


def test_draw_of_nothing_changes_nothing():
    tank = Tank()
    assert tank.draw(47.3, 0.0) == pytest.approx(47.3)


def test_already_at_target_needs_no_time():
    tank = Tank()
    assert tank.seconds_to_reach(60.0, 60.0) == 0.0
    assert tank.seconds_to_reach(65.0, 60.0) == 0.0


def test_unreachable_target_is_infinite_not_a_lie():
    """Asking for a temperature the element cannot sustain must not
    silently return a finite answer."""
    tank = Tank()
    unreachable = tank.steady_state_c(heating=True) + 10.0
    assert tank.seconds_to_reach(20.0, unreachable) == math.inf


def test_reheat_energy_matches_hand_calculation():
    """24 C -> 60 C on a 15 L tank.

        15 * 4186 * 36 = 2,260,440 J = 0.6279 kWh
    """
    tank = Tank(volume_l=15.0)
    assert tank.energy_to_reheat_kwh(24.0, 60.0) == pytest.approx(0.628, abs=0.002)


def test_standby_energy_is_an_order_of_magnitude_smaller():
    """This gap is what makes the usage detector a threshold and not a
    classifier."""
    tank = Tank(volume_l=15.0)
    shower = tank.energy_to_reheat_kwh(24.0, 60.0)

    # One hour of standing loss, then topping back up.
    cooled = tank.step(60.0, seconds=3600, heating=False)
    standby = tank.energy_to_reheat_kwh(cooled, 60.0)

    assert shower / standby > 15
