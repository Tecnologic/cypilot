# SPDX-License-Identifier: Apache-2.0
"""Motor identification and a loop step test of the UNIMOC simulation over the web API.

The simulated plant takes the motor of the settings, so M1 and M2 must find
the settings again. The shaft is held (imposed speed 0) as in UNIMOC's own
test; M3 to M5 need a free shaft and a magnet and are covered there.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from cypilot.core.hub import BusHub
from cypilot.simulation import SimInstance
from cypilot.web.app import create_app

DRIVE = 10
OPERATOR = {"X-Cypilot-Client": "operator"}
URL = f"/api/nodes/{DRIVE}/identification"


@asynccontextmanager
async def operator(sim: SimInstance) -> AsyncIterator[tuple[BusHub, httpx.AsyncClient]]:
    hub = BusHub(lease_time=1.0)
    transport = httpx.ASGITransport(app=create_app(hub))

    async def renew() -> None:
        while True:
            hub.renew("operator")
            await asyncio.sleep(0.1)

    renewer: asyncio.Task[None] | None = None
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://cypilot", timeout=30) as client:
            connect = await client.post("/api/connect", json={"interfaces": [sim.slcan_interfaces[0]]})
            assert connect.status_code == 200, connect.text
            await hub.require_session().wait_for_node(DRIVE)
            renewer = asyncio.create_task(renew())
            await client.post("/api/control/take", headers=OPERATOR)
            yield hub, client
    finally:
        if renewer is not None:
            renewer.cancel()
        await hub.close()


async def write(client: httpx.AsyncClient, name: str, value: str) -> None:
    url = f"/api/nodes/{DRIVE}/registers/{name}"
    response = await client.put(url, json={"value": value}, headers=OPERATOR)
    assert response.status_code == 200 and response.json()["accepted"], response.text


async def until(client: httpx.AsyncClient, predicate: Any, timeout: float) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        state: dict[str, Any] = (await client.get(URL)).json()
        if predicate(state):
            return state
        assert asyncio.get_running_loop().time() < deadline, state
        await asyncio.sleep(0.2)


def test_m1_and_m2_find_the_simulated_motor_and_stop_all_aborts(sim: SimInstance, dsdl: Path) -> None:
    async def go() -> None:
        async with operator(sim) as (_, client):
            await write(client, "unimoc.sim.shaft_mode", "1")  # held at standstill
            await write(client, "unimoc.sim.imposed_speed", "0")
            try:
                started = await client.post(URL, json={"action": "start"}, headers=OPERATOR)
                assert started.status_code == 200, started.text
                assert started.json()["running"] and started.json()["measurement"] == "M1"
                # About 4 s of drive time.
                state = await until(client, lambda s: not s["running"], timeout=40.0)
                assert state["step_name"] == "DONE", state
                assert state["passed"]["M1"] and state["passed"]["M2"] and not state["failed"]
                rows = {row["name"]: row for row in state["results"]}
                for name in ("R", "L_d", "L_q"):
                    assert rows[name]["value"] == pytest.approx(rows[name]["present"], rel=0.05), rows[name]
                    assert rows[name]["applicable"]
                assert rows["L_d"]["check"] is True  # R of M2 agrees with M1
                apply = {"action": "apply", "names": ["R", "L_d", "L_q", "L"]}
                applied = await client.post(URL, json=apply, headers=OPERATOR)
                assert applied.status_code == 200, applied.text
                assert applied.json()["applied"]["unimoc.motor.stator.R"] == pytest.approx(rows["R"]["value"])

                # Stop all aborts a run (readiness SLEEP would not).
                await client.post(URL, json={"action": "start", "measurements": ["M1"]}, headers=OPERATOR)
                assert DRIVE in (await client.post("/api/stop")).json()["stopped"]
                state = await until(client, lambda s: not s["running"], timeout=5.0)
                assert state["step_name"] == "FAULT" and state["state"] == "aborted"
            finally:
                await client.post(URL, json={"action": "abort"})
                await write(client, "unimoc.sim.shaft_mode", "0")

    asyncio.run(go())


def test_a_current_step_of_the_simulated_drive(sim: SimInstance, dsdl: Path) -> None:
    async def go() -> None:
        async with operator(sim) as (_, client):
            await write(client, "unimoc.sim.shaft_mode", "1")
            await write(client, "unimoc.sim.imposed_speed", "0")
            tuning = f"/api/nodes/{DRIVE}/tuning"
            try:
                state = (await client.get(tuning)).json()
                assert state["bandwidths"]["current"] and state["values"]["unimoc.control.current.kp_d"]
                enabled = await client.post(f"/api/nodes/{DRIVE}/enable", headers=OPERATOR)
                assert enabled.status_code == 200, enabled.text
                step = await client.post(
                    f"{tuning}/step", json={"loop": "current_d", "amplitude": 2.0}, headers=OPERATOR
                )
                assert step.status_code == 200, step.text
                result = step.json()
                metrics = result["metrics"]
                # The factory current loop of the simulation: a first-order answer at its bandwidth.
                assert abs(metrics["error"]) < 0.2 and metrics["overshoot"] < 0.2, metrics
                assert metrics["rise_time"] is not None and metrics["rise_time"] < 5e-3, metrics
                assert max(result["reference"]) == pytest.approx(2.0, abs=0.05)
            finally:
                await client.post(f"/api/nodes/{DRIVE}/disable", json={"ramp": 0.0}, headers=OPERATOR)
                await write(client, "unimoc.sim.shaft_mode", "0")

    asyncio.run(go())
