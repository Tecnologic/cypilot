# SPDX-License-Identifier: Apache-2.0
"""The demo device on a host too slow for its control cycle (a loaded CI runner)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from demo_bus import DEVICE_ID, demo_bus


def test_the_demo_keeps_answering_when_its_cycle_is_slower_than_real_time(dsdl: Path) -> None:
    async def body() -> None:
        async with demo_bus() as (session, devices):
            tick = devices[0].capture.tick

            def slow() -> None:
                end = time.perf_counter() + 150e-6  # one and a half periods of work per cycle
                while time.perf_counter() < end:
                    pass
                tick()

            devices[0].capture.tick = slow  # type: ignore[method-assign]
            client = session.registers(DEVICE_ID)
            try:
                # Unbounded catch-up grows each batch by half: within seconds a batch blocks the
                # loop for longer than a register read may take.
                for _ in range(5):
                    await asyncio.sleep(1.0)
                    await asyncio.wait_for(client.read("demo.amplitude"), 1.0)
            finally:
                client.close()

    asyncio.run(asyncio.wait_for(body(), 30.0))
