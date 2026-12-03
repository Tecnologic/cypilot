# SPDX-License-Identifier: Apache-2.0
"""Controller commissioning: gains from the motor data, step metrics, and step tests on a demo drive."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

import pytest
from demo_bus import DEVICE_ID, demo_bus

from cypilot.core.control import Controller, SetpointMode, find_target
from cypilot.core.scope import ScopeClient
from cypilot.core.tuning import (
    TuningError,
    design,
    present_bandwidths,
    read_values,
    step_metrics,
    step_test,
    write_gains,
)

HOVERBOARD = {
    "unimoc.motor.stator.R": 0.15,
    "unimoc.motor.pmsm.L_d": 3.5e-4,
    "unimoc.motor.pmsm.L_q": 3.5e-4,
    "unimoc.motor.mechanics.J": 0.025,
    "unimoc.control.current.kp_q": 0.7,
    "unimoc.control.speed.kp": 0.3,
    "unimoc.control.pos.kp": 10.0,
}


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


async def feed(controller: Controller) -> None:
    """The operator's lease: the watchdog puts the drive to sleep without it."""
    while True:
        controller.feed()
        await asyncio.sleep(0.05)


def test_the_design_gives_the_factory_gains_of_the_hoverboard_motor() -> None:
    found = design(HOVERBOARD, current=2000.0, speed=12.0)
    assert found.gains["unimoc.control.current.kp_d"] == pytest.approx(0.7)
    assert found.gains["unimoc.control.current.ki_q"] == pytest.approx(300.0)
    assert found.gains["unimoc.control.speed.kp"] == pytest.approx(0.3)
    assert found.gains["unimoc.control.speed.ki"] == pytest.approx(3.0)
    assert not found.warnings
    expected = {"current": 2000.0, "speed": 12.0, "position": 10.0}
    assert present_bandwidths(HOVERBOARD) == pytest.approx(expected)


def test_the_design_warns_about_loops_too_close_and_lacks_data() -> None:
    warned = design(HOVERBOARD, current=8000.0, speed=1000.0, position=500.0)
    text = " ".join(warned.warnings)
    assert "control cycle" in text and "tenth" in text and "quarter" in text
    with pytest.raises(TuningError, match=r"unimoc\.motor\.mechanics\.J"):
        design({}, speed=10.0)
    with pytest.raises(ValueError, match="positive"):
        design(HOVERBOARD, current=-1.0)


def test_step_metrics_of_a_first_order_and_an_overshooting_response() -> None:
    t = [i * 1e-4 for i in range(-10, 200)]
    first = [0.0 if time < 0 else 2.0 * (1 - math.exp(-time / 1e-3)) for time in t]
    metrics = step_metrics(t, first, 0.0, 2.0)
    assert metrics.rise_time == pytest.approx(2.197e-3, rel=0.05)  # ln 9 tau
    assert metrics.overshoot == 0.0
    assert metrics.settling_time == pytest.approx(3.9e-3, rel=0.05)  # ln 50 tau
    damped = [0.0 if time < 0 else 1 - math.exp(-time / 2e-3) * math.cos(time / 1e-3) for time in t]
    swing = step_metrics(t, damped, 0.0, 1.0)
    assert swing.overshoot > 0.1 and swing.settling_time is not None
    slow = step_metrics(t, [0.0 if time < 0 else time for time in t], 0.0, 1.0)
    assert slow.rise_time is None and slow.settling_time is None and slow.error > 0.9


def test_gains_are_written_and_a_step_answers_with_them(dsdl: Path) -> None:
    async def body() -> None:
        async with demo_bus() as (session, devices):
            device = devices[0]
            registers = session.registers(DEVICE_ID)
            controller = Controller(session)
            controller.start()
            feeding = asyncio.get_running_loop().create_task(feed(controller))
            scope = ScopeClient(session)
            try:
                values = await read_values(registers)
                assert values["unimoc.control.current.kp_d"] == pytest.approx(0.7)
                with pytest.raises(ValueError, match="not a loop gain"):
                    await write_gains(registers, {"unimoc.motor.stator.R": 1.0})
                target = await find_target(session, DEVICE_ID)
                with pytest.raises(TuningError, match="not enabled"):
                    await step_test(controller, scope, target, "current_d", 2.0)

                # The design from the true motor of the demo: a first-order answer at the bandwidth.
                true = device.motor.TRUE
                motor = {"unimoc.motor.stator.R": true["R"], "unimoc.motor.pmsm.L_d": true["L_d"]}
                motor["unimoc.motor.pmsm.L_q"] = true["L_q"]
                gains = design(motor, current=2000.0).gains
                written = await write_gains(registers, gains)
                assert written["unimoc.control.current.kp_d"] == pytest.approx(0.62)

                await controller.engage(target)
                await controller.wait_engaged(DEVICE_ID)
                result = await step_test(controller, scope, target, "current_d", 2.0)
                metrics = result.metrics
                assert metrics.target == 2.0 and abs(metrics.error) < 0.05
                assert metrics.overshoot < 0.05
                # ln 9 / w_c = 1.1 ms in theory; the 100 us cycle of the demo and its delay are coarse.
                assert metrics.rise_time is not None and 0.4e-3 <= metrics.rise_time <= 1.6e-3
                assert max(result.reference) == pytest.approx(2.0)

                # A much larger kp overshoots and rings on the sampled loop of the demo.
                await write_gains(registers, {"unimoc.control.current.kp_d": 2.5})
                ringing = await step_test(controller, scope, target, "current_d", 2.0)
                assert ringing.metrics.overshoot > 0.3

                speed = await step_test(controller, scope, target, "speed", 20.0, pole_pairs=15)
                assert speed.unit == "rad/s" and "i_q_ref" in speed.extra
                assert speed.response[-1] > 10.0
                # Only the mode of the last step is published: the drive follows the last setpoint.
                assert controller.setpoint_of(SetpointMode.SPEED, 101) == (0.0,)
                assert controller.setpoint_of(SetpointMode.CURRENT, 107) is None
            finally:
                feeding.cancel()
                await controller.close()
                scope.close()
                registers.close()

    run(body())
