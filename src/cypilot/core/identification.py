# SPDX-License-Identifier: Apache-2.0
"""The motor identification of a UNIMOC drive (from UNIMOC v0.5.0): commands, status, review and apply.

UNIMOC measures the electrical data of a PMSM (its
``docs/motor_identification_plan.md`` and ``docs/bring_up_guide.md``, "Motor
Identification") on the commissioning interface of the startup aid
(:mod:`cypilot.core.startup`):

- **Actions:** START_IDENTIFICATION with the measurements (``M1,M2,M5,M4,M3``),
  CONTINUE ``shaft-free`` (once, before M5, M4 and M3 turn the motor) and
  ABORT, as ``uavcan.node.ExecuteCommand``.
- **Progress:** the status message with procedure IDENTIFICATION: step 1 M1,
  2 the d axis and 3 the q axis of M2, 6 M3, 7 M5, 8 M4, 4 DONE, 5 FAULT.
- **Values:** the read-only registers ``unimoc.identify.result.*``, NaN until
  measured.

The measurements:

====  ==========================================================  ===========
M1    stator resistance and dead time (d current at three angles)  standstill
M2    L_d and L_q (a sine on each axis, the current PI frozen)      standstill
M5    Hall offset and order (a slow forced rotation, both ways)     turns
M4    one revolution at the set pole pairs (the operator checks)    turns
M3    flux linkage by a coast-down (I/f spin-up, outputs open)      spins up
====  ==========================================================  ===========

The run writes no setting. The operator reviews the results against the
present settings and applies the ones they approve
(:meth:`MotorIdentification.apply`) with APPLY_IDENTIFICATION, one validated
transaction in the drive (UNIMOC v0.5.1; a v0.5.0 drive gets the settings
registers written instead); Store keeps them.
M4 always passes in the drive (it has no mechanical sensor): the operator
says whether the shaft turned exactly once, and corrects the pole pairs and
repeats M4 when it did not.

Safety as the startup aid: the identification owns the outputs without
readiness, so readiness SLEEP does not stop it; ABORT does (stop all, the
lease, the E-stop in the drive).
"""

from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from cypilot.core.registers import RegisterError, RegisterValue
from cypilot.core.startup import (
    COMMAND_CONTINUE,
    FAULTS,
    MEASURING,
    NEEDS,
    PROCEDURE_IDENTIFICATION,
    STATES,
    STATUS_BAD_COMMAND,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    CommissioningClient,
    StartupState,
)

COMMAND_START = 0x0201
"""START_IDENTIFICATION of ``unimoc.drive.CommissioningStatus.0.1``."""
COMMAND_APPLY = 0x0205
"""APPLY_IDENTIFICATION (UNIMOC v0.5.1): the named results into the settings in one validated transaction."""
APPLY_NAMES = {"hall_offset": "hall", "hall_map": "hall"}
"""The results whose APPLY_IDENTIFICATION name differs: the drive applies the Hall offset and map together."""
SHAFT_FREE = "shaft-free"

MEASUREMENTS = {
    "M1": "Stator resistance and dead time",
    "M2": "Inductances L_d and L_q",
    "M5": "Hall offset and order",
    "M4": "One revolution at the set pole pairs",
    "M3": "Flux linkage by a coast-down",
}
"""The measurements in the order the drive runs them."""
ROTATING = ("M5", "M4", "M3")
"""The measurements that turn the motor: they wait for the free shaft."""
DEFAULT_MEASUREMENTS = ("M1", "M2")

STEPS = {0: "IDLE", 1: "M1", 2: "M2_D", 3: "M2_Q", 4: "DONE", 5: "FAULT", 6: "M3", 7: "M5", 8: "M4"}
"""The steps by number, as UNIMOC's ``identification::Step``."""
IDLE, DONE, FAULT = 0, 4, 5
STEP_OF = {"M1": (1,), "M2": (2, 3), "M3": (6,), "M5": (7,), "M4": (8,)}

PROMPTS = {
    "M1": "Measuring the stator resistance and the dead time: a d current at five levels and three angles. "
    "The motor may jerk once while it aligns; the shaft need not be locked.",
    "M2_D": "Measuring L_d: a sine on the d axis with a d bias that holds the rotor.",
    "M2_Q": "Measuring L_q: a sine on the q axis; it averages to zero torque.",
    "M5": "Hall offset: the field turns slowly two revolutions forward, then two backward.",
    "M4": "The field turns exactly the set pole pairs (one shaft revolution if they are right), then holds "
    "the rotor 1 s. Watch the mark on the shaft.",
    "M3": "Flux linkage: the motor spins up (I/f) to a quarter of the DC link, then the outputs open and "
    "it coasts down.",
    "DONE": "Done. Review the results and apply the ones you approve; Store keeps them.",
}
SHAFT_FREE_PROMPT = (
    "The next measurements turn the motor (M5 and M4 slowly, M3 spins it up). Remove the load, keep the "
    "area clear, then confirm that the shaft turns freely."
)

RESULT_PREFIX = "unimoc.identify.result."


@dataclass(frozen=True)
class ResultSpec:
    """One result register, the setting it is for and its check."""

    name: str
    """Under ``unimoc.identify.result.``."""
    label: str
    unit: str
    measurement: str
    setting: str | None = None
    """The settings register the value is applied to; None: a check value only."""
    integer: bool = False


RESULTS = (
    ResultSpec("R", "Stator resistance R_s", "Ohm", "M1", "unimoc.motor.stator.R"),
    ResultSpec("dead_time", "Dead time", "s", "M1", "unimoc.control.dtc.dead_time"),
    ResultSpec("dead_time_voltage", "Dead-time voltage", "V", "M1"),
    ResultSpec("L_d", "Inductance L_d", "H", "M2", "unimoc.motor.pmsm.L_d"),
    ResultSpec("L_q", "Inductance L_q", "H", "M2", "unimoc.motor.pmsm.L_q"),
    ResultSpec("L", "Inductance (mean)", "H", "M2", "unimoc.motor.stator.L"),
    ResultSpec("R_ac", "R from the M2 impedance", "Ohm", "M2"),
    ResultSpec("flux_pm", "PM flux linkage psi_PM", "Wb", "M3", "unimoc.motor.pmsm.flux_pm"),
    ResultSpec("flux_pm_spread", "Spread of psi_PM over the periods", "", "M3"),
    ResultSpec("hall_offset", "Hall offset", "rad", "M5", "unimoc.observer.hall.offset"),
    ResultSpec(
        "hall_map", "Hall order (0 as wired, 1 B and C swapped)", "", "M5", "unimoc.observer.hall.map", True
    ),
    ResultSpec("hall_deviation", "Largest Hall edge deviation", "rad", "M5"),
    ResultSpec("hall_lag", "Load angle behind the field", "rad", "M5"),
    ResultSpec("turn_pole_pairs", "Pole pairs of the M4 turn", "", "M4"),
)
"""The result registers of UNIMOC v0.5.0 with the settings they are for (``bring_up_guide.md``)."""
RESULT_BY_NAME = {spec.name: spec for spec in RESULTS}

POLE_PAIRS = "unimoc.motor.pole_pairs"
HALL_ENABLE = "unimoc.observer.hall.enable"
CURRENT_LIMIT = "unimoc.motor.limits.i_max"

R_AC_TOLERANCE = 0.2
"""M2's resistance must agree with M1's within 20 % (UNIMOC's check)."""
FLUX_SPREAD_LIMIT = 0.03
HALL_DEVIATION_LIMIT = math.radians(10.0)


class IdentificationError(RuntimeError):
    """The node has no identification, or it refused a request (with the drive's reason)."""


def parse_measurements(measurements: str | Iterable[str] | None) -> list[str]:
    """The measurements in the drive's order; empty: M1 and M2. Unknown names raise ValueError."""
    if measurements is None:
        names: list[str] = []
    elif isinstance(measurements, str):
        names = [part.strip().upper() for part in measurements.split(",") if part.strip()]
    else:
        names = [str(part).strip().upper() for part in measurements if str(part).strip()]
    unknown = sorted(set(names) - set(MEASUREMENTS))
    if unknown:
        raise ValueError(f"unknown measurement(s) {', '.join(unknown)}: expected {', '.join(MEASUREMENTS)}")
    chosen = set(names) or set(DEFAULT_MEASUREMENTS)
    return [name for name in MEASUREMENTS if name in chosen]


@dataclass(frozen=True)
class IdentificationState:
    """One status message of the identification (procedure IDENTIFICATION)."""

    status: StartupState

    @property
    def step(self) -> int:
        return self.status.step

    @property
    def step_name(self) -> str:
        return STEPS.get(self.status.step, f"step {self.status.step}")

    @property
    def measurement(self) -> str | None:
        """``M1`` .. ``M5`` of the present step, or None."""
        for name, steps in STEP_OF.items():
            if self.status.step in steps:
                return name
        return None

    @property
    def running(self) -> bool:
        return self.status.running

    @property
    def measuring(self) -> bool:
        return self.status.state == MEASURING

    @property
    def state_name(self) -> str:
        state = self.status.state
        return STATES[state] if 0 <= state < len(STATES) else f"state {state}"

    @property
    def needs(self) -> str | None:
        code = self.status.needs_code
        return NEEDS[code] if 0 <= code < len(NEEDS) else None

    @property
    def needs_shaft_free(self) -> bool:
        return self.running and self.needs == SHAFT_FREE

    @property
    def fault_name(self) -> str:
        fault = self.status.fault
        return FAULTS[fault] if 0 <= fault < len(FAULTS) else f"fault {fault}"

    @property
    def prompt(self) -> str:
        if self.needs_shaft_free:
            return SHAFT_FREE_PROMPT
        if self.step == FAULT:
            return f"Ended: {self.fault_name or 'fault'}. The outputs are off."
        return PROMPTS.get(self.step_name, PROMPTS.get(self.measurement or "", ""))

    def passed(self, measurement: str) -> bool:
        return all(self.status.passed(step) for step in STEP_OF[measurement])

    def failed(self, measurement: str) -> bool:
        return any(self.status.failed(step) for step in STEP_OF[measurement])

    def json(self) -> dict[str, Any]:
        return {
            "procedure": "identification",
            "running": self.running,
            "measuring": self.measuring,
            "step": self.step,
            "step_name": self.step_name,
            "measurement": self.measurement,
            "state": self.state_name,
            "prompt": self.prompt,
            "needs": self.needs,
            "needs_shaft_free": self.needs_shaft_free,
            "progress": self.status.progress,
            "counter": self.status.counter,
            "passed": {name: self.passed(name) for name in MEASUREMENTS},
            "failed": {name: True for name in MEASUREMENTS if self.failed(name)},
            "fault": self.fault_name,
            "other": "startup aid" if self.status.other_running else None,
        }


def view(status: StartupState) -> IdentificationState:
    """A status message as the identification sees it (idle while the startup aid runs)."""
    return IdentificationState(status.idle_for(PROCEDURE_IDENTIFICATION))


@dataclass(frozen=True)
class ResultRow:
    """A result with the present setting it is for, for the review."""

    spec: ResultSpec
    value: float | None
    """None: not measured (NaN) or not on the node."""
    present: float | None = None
    check: bool | None = None
    """True: the drive's check holds, False: it does not, None: no check."""
    note: str = ""

    @property
    def applicable(self) -> bool:
        return self.spec.setting is not None and self.value is not None and self.check is not False

    @property
    def change(self) -> float | None:
        """Relative change from the present setting, or None."""
        if self.value is None or self.present is None or self.present == 0.0:
            return None
        return (self.value - self.present) / abs(self.present)

    def json(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "label": self.spec.label,
            "unit": self.spec.unit,
            "measurement": self.spec.measurement,
            "setting": self.spec.setting,
            "value": self.value,
            "present": self.present,
            "change": self.change,
            "check": self.check,
            "note": self.note,
            "applicable": self.applicable,
        }


def review(results: dict[str, float | None], settings: dict[str, float | None]) -> list[ResultRow]:
    """The results with the present settings and UNIMOC's checks."""
    rows: list[ResultRow] = []
    for spec in RESULTS:
        value = results.get(spec.name)
        present = settings.get(spec.setting) if spec.setting else None
        check: bool | None = None
        note = ""
        if value is not None:
            if spec.name in ("L_d", "L_q", "L", "R_ac") and results.get("R_ac") is not None:
                r_dc, r_ac = results.get("R"), results.get("R_ac")
                if r_dc is not None and r_ac is not None and r_dc > 0:
                    check = abs(r_ac - r_dc) <= R_AC_TOLERANCE * r_dc
                    note = "" if check else "R of M2 differs from M1 by more than 20 %"
            elif spec.name in ("flux_pm", "flux_pm_spread"):
                spread = results.get("flux_pm_spread")
                if spread is not None:
                    check = spread <= FLUX_SPREAD_LIMIT
                    note = "" if check else "the periods spread by more than 3 %"
            elif spec.name in ("hall_offset", "hall_map", "hall_deviation"):
                deviation = results.get("hall_deviation")
                if deviation is not None:
                    check = deviation <= HALL_DEVIATION_LIMIT
                    note = "" if check else "a Hall edge is more than 10 degrees off the grid"
            elif spec.name == "turn_pole_pairs":
                note = "the operator checks the mark on the shaft"
        rows.append(ResultRow(spec, value, present, check, note))
    return rows


class MotorIdentification(CommissioningClient):
    """The motor identification of one drive, on a running pycyphal node."""

    procedure = PROCEDURE_IDENTIFICATION
    error = IdentificationError

    async def state(self, timeout: float = STATUS_TIMEOUT) -> IdentificationState:
        """The latest status (idle while the startup aid runs); waits for the first one."""
        return view(await self.status(timeout))

    async def wait(
        self,
        predicate: Callable[[IdentificationState], bool],
        timeout: float = STATUS_TIMEOUT,
        since: float | None = None,
    ) -> IdentificationState:
        """The first status that holds ``predicate``."""
        return view(await self._wait_raw(lambda status: predicate(view(status)), timeout, since))

    async def start(self, measurements: str | Iterable[str] | None = None) -> IdentificationState:
        """START_IDENTIFICATION; the drive releases its outputs (refused while engaged)."""
        names = parse_measurements(measurements)
        await self.subscribe()
        since = time.monotonic()
        await self._command(COMMAND_START, ",".join(names), refused="refused to start the identification")
        return await self.wait(lambda state: state.running, since=since)

    async def confirm_shaft_free(self) -> IdentificationState:
        """CONTINUE ``shaft-free``: the motor may turn now (M5, M4, M3)."""
        state = await self.state()
        if not state.needs_shaft_free:
            raise IdentificationError(
                f"the identification of node {self.node_id} does not wait for the shaft"
            )
        since = time.monotonic()
        await self._command(COMMAND_CONTINUE, SHAFT_FREE, refused="did not continue")
        with contextlib.suppress(IdentificationError):  # the status follows within a spin of the drive
            return await self.wait(lambda new: not new.needs_shaft_free, timeout=1.0, since=since)
        return await self.state()

    async def results(self) -> dict[str, float | None]:
        """The result registers present on the node; None for a value not measured (NaN)."""
        names = [RESULT_PREFIX + spec.name for spec in RESULTS]
        found = await self._registers.scan(names)
        values: dict[str, float | None] = {}
        for register in found:
            value = register.value.number()
            values[register.name.removeprefix(RESULT_PREFIX)] = value
        return values

    async def settings(self, names: Sequence[str] = ()) -> dict[str, float | None]:
        """The present values of the settings the results are for (and ``names``)."""
        wanted = [spec.setting for spec in RESULTS if spec.setting] + [POLE_PAIRS, CURRENT_LIMIT, *names]
        found = await self._registers.scan(list(dict.fromkeys(wanted)))
        return {register.name: register.value.number() for register in found}

    async def review(self) -> list[ResultRow]:
        """The results next to the present settings, with UNIMOC's checks."""
        return review(await self.results(), await self.settings())

    async def apply(self, names: Iterable[str], *, enable_hall: bool = False) -> dict[str, float]:
        """Applies the approved results to their settings; the values the settings hold then.

        APPLY_IDENTIFICATION does it in one validated transaction (the Hall
        offset and map go together); a drive of UNIMOC v0.5.0 answers
        BAD_COMMAND and gets the registers written one by one instead.
        Refused while a procedure runs, and for a result that has not passed,
        with the drive's reason. ``enable_hall`` switches the Hall fusion on
        with the Hall offset.
        """
        if (await self.status()).running:
            raise IdentificationError(f"node {self.node_id}: a commissioning procedure runs; apply after it")
        rows = {row.spec.name: row for row in await self.review()}
        chosen = list(dict.fromkeys(names))
        if any(name in chosen for name in APPLY_NAMES):  # the drive applies offset and map together
            chosen += [name for name in APPLY_NAMES if name not in chosen]
        unknown = [name for name in chosen if name not in rows or rows[name].spec.setting is None]
        if unknown:
            raise ValueError(f"no setting for the result(s) {', '.join(unknown)}")
        missing = [name for name in chosen if rows[name].value is None]
        if missing:
            raise IdentificationError(f"not measured: {', '.join(missing)}")
        if enable_hall and "hall_offset" not in chosen:
            raise ValueError("switch the Hall fusion on together with the Hall offset")
        parameter = ",".join(dict.fromkeys(APPLY_NAMES.get(name, name) for name in chosen))
        status, output = await self._execute(COMMAND_APPLY, parameter)
        written: dict[str, float] = {}
        if status == STATUS_BAD_COMMAND:  # UNIMOC v0.5.0: no APPLY_IDENTIFICATION yet
            for name in chosen:
                row = rows[name]
                assert row.spec.setting is not None and row.value is not None
                setting = row.spec.setting
                written[setting] = await self._write(setting, row.value, integer=row.spec.integer)
        elif status != STATUS_SUCCESS:
            raise IdentificationError(f"node {self.node_id} did not apply {parameter}: {output or status}")
        else:
            settings = await self.settings()
            for name in chosen:
                target = rows[name].spec.setting
                value = settings.get(target) if target else None
                if target and value is not None:
                    written[target] = value
        if enable_hall:
            written[HALL_ENABLE] = await self._write(HALL_ENABLE, 1, integer=True)
        return written

    async def set_pole_pairs(self, pole_pairs: int) -> int:
        """Corrects ``unimoc.motor.pole_pairs`` after an M4 turn that was not one revolution."""
        if not 1 <= pole_pairs <= 255:
            raise ValueError("pole pairs from 1 to 255")
        if (await self.status()).running:
            raise IdentificationError(f"node {self.node_id}: a commissioning procedure runs")
        return int(await self._write(POLE_PAIRS, pole_pairs, integer=True))

    async def _write(self, name: str, value: float, *, integer: bool) -> float:
        try:
            present = await self._registers.read(name)
        except RegisterError as error:
            raise IdentificationError(f"node {self.node_id}: {name}: {error}") from error
        kind = present.value.kind
        if kind == "empty":
            raise IdentificationError(f"node {self.node_id} has no register {name}")
        wanted: float | int = round(value) if integer or kind.startswith(("natural", "integer")) else value
        try:
            result = await self._registers.write(name, RegisterValue(kind, [wanted]))
        except RegisterError as error:
            raise IdentificationError(f"node {self.node_id}: {name}: {error}") from error
        taken = result.register.value.number()
        if not result.accepted or taken is None:
            raise IdentificationError(
                f"node {self.node_id} did not take {name} = {wanted:g} (it kept {taken})"
            )
        return taken
