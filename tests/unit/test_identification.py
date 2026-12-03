# SPDX-License-Identifier: Apache-2.0
"""The motor identification against demo devices: a run with the free-shaft barrier, review, apply."""

from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path
from typing import Any

import pytest
from demo_bus import DEVICE_ID, demo_bus

from cypilot.core import identification
from cypilot.core.identification import (
    IdentificationError,
    IdentificationState,
    MotorIdentification,
    parse_measurements,
    review,
)
from cypilot.core.startup import PROCEDURE_IDENTIFICATION, StartupAid, StartupState, abort_running


def run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def test_measurements_follow_the_order_of_the_drive() -> None:
    assert parse_measurements(None) == ["M1", "M2"]
    assert parse_measurements("m3, M1") == ["M1", "M3"]
    assert parse_measurements(["M3", "M4", "M5", "M2", "M1"]) == ["M1", "M2", "M5", "M4", "M3"]
    with pytest.raises(ValueError, match="M6"):
        parse_measurements("M1,M6")


def test_the_status_fields_follow_the_firmware() -> None:
    waiting = IdentificationState(StartupState(7, 2, needs_code=4, procedure=PROCEDURE_IDENTIFICATION))
    assert waiting.step_name == "M5" and waiting.measurement == "M5"
    assert waiting.needs_shaft_free and "shaft turns freely" in waiting.prompt
    m2 = IdentificationState(StartupState(3, 1, passed_bits=0b110, procedure=PROCEDURE_IDENTIFICATION))
    assert m2.measurement == "M2" and m2.measuring and not m2.passed("M2")
    done = IdentificationState(StartupState(4, 4, passed_bits=0b1110, procedure=PROCEDURE_IDENTIFICATION))
    assert done.json()["passed"] == {"M1": True, "M2": True, "M5": False, "M4": False, "M3": False}
    # The startup aid running: the identification sees it idle, and says why.
    seen = identification.view(StartupState(5, 1, procedure=1))
    assert not seen.running and seen.step_name == "IDLE" and seen.json()["other"] == "startup aid"


def test_review_checks_the_results_like_the_drive() -> None:
    results: dict[str, float | None] = {
        "R": 0.1,
        "R_ac": 0.13,
        "L_d": 3e-4,
        "flux_pm": 0.02,
        "flux_pm_spread": 0.01,
        "hall_offset": 0.5,
        "hall_deviation": math.radians(12),
    }
    rows = {row.spec.name: row for row in review(results, {"unimoc.motor.stator.R": 0.08})}
    assert rows["R"].applicable and rows["R"].change == pytest.approx(0.25)
    assert rows["L_d"].check is False and not rows["L_d"].applicable  # R of M2 30 % off
    assert rows["flux_pm"].check is True and rows["flux_pm"].applicable
    assert rows["hall_offset"].check is False and "10 degrees" in rows["hall_offset"].note
    assert rows["L_q"].value is None and not rows["L_q"].applicable
    assert not rows["R_ac"].applicable  # a check value, no setting


async def wait_state(client: MotorIdentification, predicate: Any, timeout: float = 5.0) -> Any:
    return await client.wait(predicate, timeout=timeout)


def test_a_run_waits_for_the_free_shaft_and_the_results_are_applied(dsdl: Path) -> None:
    async def body() -> None:
        async with demo_bus() as (session, devices):
            device = devices[0]
            client = MotorIdentification(session.node, DEVICE_ID)
            try:
                assert not (await client.state()).running
                with pytest.raises(IdentificationError, match="does not wait"):
                    await client.confirm_shaft_free()
                state = await client.start(["M3", "M1", "M5"])
                assert state.running and state.measurement == "M1"
                with pytest.raises(IdentificationError, match="runs already"):
                    await client.start()
                # The startup aid is refused while the identification runs, and sees it.
                aid = StartupAid(session.node, DEVICE_ID)
                try:
                    with pytest.raises(Exception, match="identification runs"):
                        await aid.start()
                    assert (await aid.state()).json()["other"] == "identification"
                finally:
                    aid.close()

                # M5 waits for the free shaft before it turns the motor; M3 then does not ask again.
                state = await wait_state(client, lambda s: s.needs_shaft_free)
                assert state.measurement == "M5" and state.passed("M1")
                await client.confirm_shaft_free()
                state = await wait_state(client, lambda s: s.step_name == "DONE")
                assert state.passed("M5") and state.passed("M3") and not state.passed("M2")

                rows = {row.spec.name: row for row in await client.review()}
                assert rows["R"].value == pytest.approx(0.12) and rows["R"].present == pytest.approx(0.15)
                assert rows["L_d"].value is None  # M2 did not run
                assert rows["flux_pm"].applicable and rows["hall_offset"].applicable

                with pytest.raises(IdentificationError, match="not measured"):
                    await client.apply(["L_d"])
                with pytest.raises(ValueError, match="no setting"):
                    await client.apply(["R_ac"])
                written = await client.apply(["R", "flux_pm", "hall_offset", "hall_map"], enable_hall=True)
                assert written["unimoc.motor.stator.R"] == pytest.approx(0.12)
                assert written["unimoc.observer.hall.enable"] == 1
                assert device.motor["unimoc.motor.pmsm.flux_pm"] == pytest.approx(0.0215)
                assert device.motor["unimoc.observer.hall.offset"] == pytest.approx(0.52)

                # M4: the operator corrects the pole pairs; the turn takes them.
                assert await client.set_pole_pairs(7) == 7
                await client.start("M4")
                await wait_state(client, lambda s: s.needs_shaft_free)
                await client.confirm_shaft_free()
                state = await wait_state(client, lambda s: s.step_name == "DONE")
                assert state.status.counter == 7
                assert (await client.results())["turn_pole_pairs"] == 7
            finally:
                client.close()

    run(body())


def test_abort_ends_the_identification_like_the_startup_aid(dsdl: Path) -> None:
    async def body() -> None:
        async with demo_bus(devices=2) as (session, devices):
            client = MotorIdentification(session.node, DEVICE_ID)
            try:
                await client.start("M3")
                await wait_state(client, lambda s: s.needs_shaft_free)
                # The stop path of the hub: ABORT to every drive, whatever procedure runs.
                assert await abort_running(session.node, [DEVICE_ID, DEVICE_ID + 1]) == [10, 11]
                state = await wait_state(client, lambda s: not s.running)
                assert state.step_name == "FAULT" and state.state_name == "aborted"
                assert "aborted" in state.prompt
                devices[0].readiness_deadline = time.monotonic() + 60.0  # as if the readiness came
                devices[0].engaged = True
                with pytest.raises(IdentificationError, match="engaged"):
                    await client.start()
            finally:
                devices[0].engaged = False
                client.close()

    run(body())


def test_apply_takes_the_command_of_the_drive_or_writes_the_registers_on_v0_5_0(dsdl: Path) -> None:
    async def body() -> None:
        async with demo_bus() as (session, devices):
            device = devices[0]
            client = MotorIdentification(session.node, DEVICE_ID)
            try:
                await client.start("M1,M5")
                await wait_state(client, lambda s: s.needs_shaft_free)
                await client.confirm_shaft_free()
                await wait_state(client, lambda s: s.step_name == "DONE")
                # APPLY_IDENTIFICATION: the Hall offset goes with its map, as the drive applies them.
                device.motor.values["unimoc.observer.hall.map"] = 3
                written = await client.apply(["hall_offset"])
                assert written["unimoc.observer.hall.offset"] == pytest.approx(0.52)
                assert written["unimoc.observer.hall.map"] == 0
                assert device.motor["unimoc.observer.hall.map"] == 0
                # A drive of UNIMOC v0.5.0 answers BAD_COMMAND: the registers are written one by one.
                device.identification.apply_command = False
                written = await client.apply(["R", "dead_time"])
                assert written["unimoc.motor.stator.R"] == pytest.approx(0.12)
                assert device.motor["unimoc.control.dtc.dead_time"] == pytest.approx(4e-7)
            finally:
                client.close()

    run(body())
