# SPDX-License-Identifier: Apache-2.0
"""Simulated device node for trying cypilot without hardware and for the tests (from the cymon tool).

It behaves like a small drive with cymon-lib:

- registers ``demo.*`` (amplitude, frequency, read-only counters) and the
  cymon service port registers ``uavcan.srv.cymon_*.{id,type}``;
- the five cymon services, with the capture logic of cymon-lib
  (decimation, pre-trigger, edge/hysteresis/immediate trigger) on a virtual
  tick of ``tick_period_us``;
- ``uavcan.primitive.array.Real32.1.0`` telemetry [0.5 Hz sine, cosine, i_q]
  on subject 1000 at 20 Hz;
- a readiness subscription (``reg.udral.service.common.Readiness.0.1`` on
  subject 106) that engages only while refreshed within 0.5 s, like UNIMOC;
- for cypilot's control it passes as a UNIMOC drive: the probe register
  ``unimoc.settings.pending`` and the vendor status bits of the heartbeat
  (power stage enabled and engaged while engaged, E-stop latched);
- ExecuteCommand (restart, store, emergency stop, RESET_TIMING) and diagnostic records;
- UNIMOC's homing: START_HOMING while engaged (the demo has no setpoint
  modes; it takes an engaged drive as in position control), the run
  searches for ``homing_time`` and is done; the state on
  ``uavcan.pub.homing_state`` (subject 204);
- UNIMOC's startup aid: the commissioning commands, the status message
  ``unimoc.drive.CommissioningStatus.0.1`` on subject 215 and the result
  registers (:class:`DemoStartup`);
- UNIMOC's motor identification on the same interface, with the result
  registers ``unimoc.identify.result.*`` (:class:`DemoIdentification`);
- a motor: the settings registers of the motor and of the control loops, and
  a PMSM model behind a current and a speed setpoint (subjects 107 and 101)
  with the trace variables ``i_d_ref`` .. ``electrical_speed``, so a step
  test of the loops answers with the gains written (:class:`DemoMotor`).

Import only after :func:`cypilot.dsdl.ensure_dsdl`.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
from typing import Any, ClassVar

import cymon as cymon_dsdl
import pycyphal.application
import pycyphal.dsdl
import pycyphal.transport
import reg.udral.service.common
import uavcan.diagnostic
import uavcan.node
import uavcan.primitive.array
import uavcan.primitive.scalar
import uavcan.si.unit.angular_velocity
from pycyphal.application.register import Bit, Natural8, Natural16, Real32, String, Value

from cypilot import __version__

SERVICE_IDS = {
    "cymon_variables": 120,
    "cymon_buffer_info": 121,
    "cymon_setup": 122,
    "cymon_arm": 123,
    "cymon_read": 124,
}
TELEMETRY_SUBJECT = 1000
READINESS_SUBJECT = 106
CURRENT_SETPOINT_SUBJECT = 107
SPEED_SETPOINT_SUBJECT = 101
COMMISSIONING_SUBJECT = 215
HOMING_SUBJECT = 204
RESET_TIMING, START_HOMING = 0x0300, 0x0400
HOMING_IDLE, HOMING_SEARCHING, HOMING_DONE, HOMING_FAULT = 0, 1, 3, 4
ENGAGED = 3
MAX_BATCH = 0.05
"""Seconds of control cycles the demo runs at most in one batch; it drops what it falls behind beyond."""

IDLE, CONFIGURED, ARMED, TRIGGERED, COMPLETE = range(5)
RISING, FALLING, HYSTERESIS, IMMEDIATE = range(4)


class CaptureEngine:
    """Python port of cymon::Device (capture part), driven by Tick()."""

    def __init__(
        self,
        variables: list[tuple[str, str]],
        read: Any,
        tick_period_us: float,
        buffer_floats: int = 1024,
        max_channels: int = 8,
    ) -> None:
        self.variables = variables
        self.read = read
        self.tick_period_us = tick_period_us
        self.buffer_floats = buffer_floats
        self.max_channels = max_channels
        self.state = IDLE
        self.channels: list[int] = []
        self.num_samples = 0
        self.pretrigger = 0
        self.decimation = 1
        self.period_us = 0.0
        self.counter = 0
        self.pre: list[list[float]] = []
        self.post: list[list[float]] = []
        self.mode = RISING
        self.source = 0
        self.level = 0.0
        self.band = 0.0
        self.prev = 0.0
        self.awaiting_low = False
        self.trigger_requested = False
        self.trigger_event: tuple[int, int, float] | None = None
        """Source, mode and value of the last trigger, until published as ``cymon.TriggerEvent``."""

    def setup(
        self, channels: list[int], period_us: float, num_samples: int, pretrigger: int
    ) -> tuple[int, float]:
        if self.state in (ARMED, TRIGGERED):
            return 5, 0.0
        if not channels or len(channels) > self.max_channels or num_samples == 0 or pretrigger >= num_samples:
            return 9, 0.0
        if any(c >= len(self.variables) for c in channels):
            return 1, 0.0
        if num_samples > self.buffer_floats // len(channels):
            return 2, 0.0
        self.channels, self.num_samples, self.pretrigger = list(channels), num_samples, pretrigger
        self.decimation = (
            max(1, min(65535, int(period_us / self.tick_period_us + 0.5)))
            if period_us > self.tick_period_us
            else 1
        )
        self.period_us = self.decimation * self.tick_period_us
        self.state = CONFIGURED
        return 0, self.period_us

    def arm(self, arm: bool, source: int, mode: int, level: float, band: float) -> int:
        if self.state == IDLE:
            return 3 if arm else 0
        self.state = CONFIGURED
        if not arm:
            return 0
        if mode > IMMEDIATE:
            return 9
        if mode != IMMEDIATE and source >= len(self.variables):
            return 1
        self.mode, self.source, self.level, self.band = mode, source, level, band
        self.prev = self.read(source) if source < len(self.variables) else 0.0
        self.awaiting_low = mode == HYSTERESIS and self.prev >= level
        self.pre, self.post, self.counter, self.trigger_requested = [], [], 0, False
        self.trigger_event = None
        self.state = ARMED
        return 0

    def _fires(self, value: float) -> bool:
        if self.mode == IMMEDIATE:
            return True
        if self.mode == RISING:
            return self.prev < self.level <= value
        if self.mode == FALLING:
            return self.prev > self.level >= value
        if self.awaiting_low:
            if value < self.level - self.band:
                self.awaiting_low = False
            return False
        return self.prev < self.level <= value

    def tick(self) -> None:
        if self.state not in (ARMED, TRIGGERED):
            return
        self.counter += 1
        if self.counter < self.decimation:
            return
        self.counter = 0
        if self.state == ARMED:
            value = self.read(self.source) if self.source < len(self.variables) else 0.0
            filled = len(self.pre) >= self.pretrigger
            if filled and (self._fires(value) or self.trigger_requested):
                self.state = TRIGGERED
                self.trigger_event = (self.source, self.mode, value)
            self.prev = value
        frame = [self.read(c) for c in self.channels]
        if self.state == ARMED:
            self.pre.append(frame)
            if len(self.pre) > self.pretrigger:
                self.pre.pop(0)
        else:
            self.post.append(frame)
            if len(self.post) >= self.num_samples - self.pretrigger:
                self.state = COMPLETE

    def frames(self) -> list[list[float]]:
        missing = self.pretrigger - len(self.pre)
        return [[0.0] * len(self.channels)] * missing + self.pre + self.post


class DemoStartup:
    """UNIMOC's startup aid as the bus sees it, without measurements.

    The commissioning commands and the status message behave like the
    firmware: a run starts only while not engaged and without a latched
    E-stop, each step "measures" for :attr:`measure_time`, a continue is
    refused while the step measures or waits for its reading
    (DC_LINK_VOLTAGE_CHECK, CURRENT_SENSE_CALIBRATION) and needs
    ``motor-connected`` at CONNECT_MOTOR, DONE writes the calibration
    registers, an abort in a run goes to FAULT.
    """

    STEPS = 14
    DC_LINK, CONNECT_MOTOR, CURRENT_SENSE, DONE, FAULT = 7, 9, 11, 12, 13
    IDLE_STATE, MEASURING, WAITING, NEEDS_READING, DONE_STATE, FAILED, ABORTED = range(7)
    NEEDS_NONE, NEEDS_VDC, NEEDS_CURRENT, NEEDS_MOTOR = range(4)
    FAULT_ABORTED, FAULT_ESTOP = 1, 2
    START, CONTINUE, SET_READING, ABORT = 0x0200, 0x0202, 0x0203, 0x0204
    measure_time = 0.1

    def __init__(self, registers: Any, engaged: Any, estopped: Any) -> None:
        self._engaged = engaged
        self._estopped = estopped
        self.running = False
        self.started = False
        self.step = 0
        self.passed = 0
        self.fault = 0
        self.ext_current = 0.0
        self.ext_vdc = 0.0
        self.since = 0.0
        self.calibration = {
            "adc_offset_a": 0.0,
            "adc_offset_b": 0.0,
            "adc_offset_c": 0.0,
            "gain_a": 1.0,
            "gain_b": 1.0,
            "gain_c": 1.0,
            "gain_vdc": 1.0,
        }
        prefix = "unimoc.startup."
        registers[prefix + "results"] = lambda: Value(
            natural8=Natural8([self.passed >> step & 1 for step in range(self.STEPS)])
        )
        for name in self.calibration:
            registers[prefix + name] = lambda name=name: Value(real32=Real32([self.calibration[name]]))

    def handles(self, command: int) -> bool:
        return 0x0200 <= command <= 0x0205

    def command(self, command: int, parameter: str) -> tuple[int, str]:
        """An ExecuteCommand of the commissioning interface: the status and the output text."""
        Status = uavcan.node.ExecuteCommand_1.Response
        if command == self.START:
            if self._engaged():
                return Status.STATUS_BAD_STATE, "engaged: disengage first"
            if self._estopped():
                return Status.STATUS_BAD_STATE, "emergency stop latched: restart first"
            if self.running:
                return Status.STATUS_BAD_STATE, "the startup aid runs already"
            self.running, self.started, self.passed, self.fault = True, True, 0, 0
            self.ext_current = self.ext_vdc = 0.0
            self._enter(1)
            return Status.STATUS_SUCCESS, "started: phase 1 without the motor"
        if command == self.CONTINUE:
            return self._continue(parameter)
        if command == self.SET_READING:
            if not self.running:
                return Status.STATUS_BAD_STATE, "the startup aid is not running"
            name, _, text = parameter.partition("=")
            try:
                value = float(text)
            except ValueError:
                value = math.nan
            if not (math.isfinite(value) and 0.0 < value <= 1000.0):
                return Status.STATUS_BAD_PARAMETER, "not a positive number"
            if name == "vdc":
                self.ext_vdc = value
            elif name == "current":
                self.ext_current = value
            else:
                return Status.STATUS_BAD_PARAMETER, "expected vdc=<V> or current=<A>"
            return Status.STATUS_SUCCESS, ""
        if command == self.ABORT:
            self.abort()
            return Status.STATUS_SUCCESS, ""
        return Status.STATUS_BAD_COMMAND, "not implemented"

    def _continue(self, parameter: str) -> tuple[int, str]:
        Status = uavcan.node.ExecuteCommand_1.Response
        if parameter not in ("", "motor-connected"):
            return Status.STATUS_BAD_PARAMETER, "unknown confirmation"
        if not self.running:
            return Status.STATUS_BAD_STATE, "the startup aid is not running"
        if not self.measured():
            return Status.STATUS_BAD_STATE, "the step is still measuring"
        if self.needs() in (self.NEEDS_VDC, self.NEEDS_CURRENT):
            return Status.STATUS_BAD_STATE, "the step needs its meter reading"
        if self.step == self.CONNECT_MOTOR and parameter != "motor-connected":
            return Status.STATUS_BAD_PARAMETER, "confirm motor-connected"
        if self.step != self.CONNECT_MOTOR and parameter:
            return Status.STATUS_BAD_PARAMETER, "this step takes no confirmation"
        self.passed |= 1 << self.step
        if self.step + 1 >= self.DONE:
            self.calibration.update(adc_offset_a=0.01, adc_offset_b=-0.01, gain_a=1.02, gain_b=0.98)
            self.running, self.step = False, self.DONE
        else:
            self._enter(self.step + 1)
        return Status.STATUS_SUCCESS, ""

    def abort(self, fault: int = FAULT_ABORTED) -> None:
        if self.running:
            self.running, self.step, self.fault = False, self.FAULT, fault

    def _enter(self, step: int) -> None:
        self.step, self.since = step, time.monotonic()

    def measured(self) -> bool:
        return self.step == self.CONNECT_MOTOR or time.monotonic() - self.since >= self.measure_time

    def needs(self) -> int:
        if not self.running or not self.measured():
            return self.NEEDS_NONE
        if self.step == self.DC_LINK and self.ext_vdc < 1.0:
            return self.NEEDS_VDC
        if self.step == self.CURRENT_SENSE and self.ext_current < 1e-3:
            return self.NEEDS_CURRENT
        return self.NEEDS_MOTOR if self.step == self.CONNECT_MOTOR else self.NEEDS_NONE

    def status(self) -> Any:
        """The status message ``unimoc.drive.CommissioningStatus.0.1``."""
        import unimoc.drive

        if self.running:
            needs = self.needs()
            if needs in (self.NEEDS_VDC, self.NEEDS_CURRENT):
                state = self.NEEDS_READING
            else:
                state = self.WAITING if self.measured() else self.MEASURING
        elif self.step == self.DONE:
            state = self.DONE_STATE
        elif self.step == self.FAULT:
            state = self.ABORTED if self.fault in (self.FAULT_ABORTED, self.FAULT_ESTOP) else self.FAILED
        else:
            state = self.IDLE_STATE
        progress = 100 if self.measured() else int(100 * (time.monotonic() - self.since) / self.measure_time)
        return unimoc.drive.CommissioningStatus_0_1(
            procedure=1 if self.started else 0,
            step=self.step,
            state=state,
            needs=self.needs(),
            progress=progress if self.running else 0,
            passed=self.passed,
            failed=0,
            fault=self.fault,
            counter=0,
        )


class DemoMotor:
    """The motor and control settings of a UNIMOC drive as registers, and a PMSM model behind them.

    The true motor (:attr:`TRUE`) differs from the factory settings, so an
    identification finds other values than the settings hold, and the loops
    answer a step with the gains the registers hold: the current PI on
    ``L di/dt = u - R i`` (the voltage limited), the speed PI
    ``T = kp (e + ki int e)`` on ``J dw/dt = T - B w``.
    """

    TRUE: ClassVar[dict[str, float]] = {
        "R": 0.12,
        "L_d": 3.1e-4,
        "L_q": 3.6e-4,
        "flux_pm": 0.0215,
        "J": 0.004,
        "pole_pairs": 15,
    }
    FRICTION = 1e-3
    """Viscous friction [N m s/rad]."""
    V_MAX = 24.0

    SETTINGS: ClassVar[dict[str, tuple[str, float]]] = {
        "unimoc.motor.pole_pairs": ("natural8", 15),
        "unimoc.motor.stator.R": ("real32", 0.15),
        "unimoc.motor.stator.L": ("real32", 3.5e-4),
        "unimoc.motor.pmsm.L_d": ("real32", 3.5e-4),
        "unimoc.motor.pmsm.L_q": ("real32", 3.5e-4),
        "unimoc.motor.pmsm.flux_pm": ("real32", 0.023),
        "unimoc.motor.mechanics.J": ("real32", 0.025),
        "unimoc.motor.limits.i_max": ("real32", 15.0),
        "unimoc.control.dtc.dead_time": ("real32", 0.0),
        "unimoc.observer.hall.enable": ("natural8", 0),
        "unimoc.observer.hall.offset": ("real32", 0.0),
        "unimoc.observer.hall.map": ("natural8", 0),
        "unimoc.control.current.kp_d": ("real32", 0.7),
        "unimoc.control.current.ki_d": ("real32", 300.0),
        "unimoc.control.current.kp_q": ("real32", 0.7),
        "unimoc.control.current.ki_q": ("real32", 300.0),
        "unimoc.control.speed.kp": ("real32", 0.3),
        "unimoc.control.speed.ki": ("real32", 5.0),
        "unimoc.control.pos.kp": ("real32", 10.0),
    }
    LIMITS: ClassVar[dict[str, tuple[float, float]]] = {
        "unimoc.motor.pole_pairs": (1, 255),
        "unimoc.observer.hall.enable": (0, 1),
        "unimoc.observer.hall.map": (0, 5),
    }
    SIGNED = ("unimoc.observer.hall.offset",)

    VARIABLES: ClassVar[list[tuple[str, str]]] = [
        ("i_d_ref", "A"),
        ("i_q_ref", "A"),
        ("i_d", "A"),
        ("i_q", "A"),
        ("electrical_speed", "rad/s"),
    ]

    def __init__(self, registers: Any) -> None:
        self.values = {name: value for name, (_, value) in self.SETTINGS.items()}
        for name, (kind, _) in self.SETTINGS.items():
            registers[name] = (
                (lambda name=name, kind=kind: self._get(name, kind)),
                (lambda value, name=name, kind=kind: self._set(name, kind, value)),
            )
        self.mode = "current"
        self.setpoint_d = self.setpoint_q = self.setpoint_speed = 0.0
        self.i_d_ref = self.i_q_ref = self.i_d = self.i_q = self.omega = 0.0
        self._int_d = self._int_q = self._int_speed = 0.0
        self._applied: dict[str, float] = {}
        self._pending: list[tuple[float, str, tuple[float, ...]]] = []

    def _get(self, name: str, kind: str) -> Value:
        if kind == "natural8":
            return Value(natural8=Natural8([int(self.values[name])]))
        return Value(real32=Real32([self.values[name]]))

    def _set(self, name: str, kind: str, value: Value) -> None:
        number: float | None = None
        for field in ("real32", "real64", "natural8", "natural16", "natural32", "integer8", "integer16"):
            array = getattr(value, field, None)
            if array is not None and len(array.value):
                number = float(array.value[0])
                break
        if number is None or not math.isfinite(number):
            return
        low, high = self.LIMITS.get(name, (-math.inf if name in self.SIGNED else 0.0, math.inf))
        if kind == "natural8":
            number = float(round(number))
        if low <= number <= high:
            self.values[name] = number

    def __getitem__(self, name: str) -> float:
        return self.values[name]

    def variable(self, index: int) -> float:
        return [self.i_d_ref, self.i_q_ref, self.i_d, self.i_q, self.TRUE["pole_pairs"] * self.omega][index]

    def tick(self, dt: float, engaged: bool) -> None:
        """One control cycle of the drive and the motor."""
        true = self.TRUE
        i_max = self.values["unimoc.motor.limits.i_max"]
        if not engaged and not (self.i_d or self.i_q or self.i_d_ref or self.i_q_ref or self._applied):
            if self.omega:  # coasting
                self.omega *= math.exp(-self.FRICTION / true["J"] * dt)
                if abs(self.omega) < 1e-3:
                    self.omega = 0.0
            return
        if not engaged:
            self.i_d_ref = self.i_q_ref = 0.0
            self._int_d = self._int_q = self._int_speed = 0.0
        elif self.mode == "speed":
            error = self.setpoint_speed - self.omega
            self._int_speed += self.values["unimoc.control.speed.ki"] * error * dt
            torque = self.values["unimoc.control.speed.kp"] * (error + self._int_speed)
            k_t = 1.5 * true["pole_pairs"] * true["flux_pm"]
            self.i_d_ref, self.i_q_ref = 0.0, max(-i_max, min(i_max, torque / k_t))
        else:
            self.i_d_ref = max(-i_max, min(i_max, self.setpoint_d))
            self.i_q_ref = max(-i_max, min(i_max, self.setpoint_q))
        for axis in ("d", "q"):
            reference = self.i_d_ref if axis == "d" else self.i_q_ref
            current = self.i_d if axis == "d" else self.i_q
            error = reference - current if engaged else 0.0
            integral = (self._int_d if axis == "d" else self._int_q) + self.values[
                f"unimoc.control.current.ki_{axis}"
            ] * error * dt
            voltage = max(
                -self.V_MAX,
                min(self.V_MAX, self.values[f"unimoc.control.current.kp_{axis}"] * error + integral),
            )
            inductance = true["L_d"] if axis == "d" else true["L_q"]
            # The PWM applies the voltage one cycle later, like a drive: a high gain rings.
            applied = self._applied.pop(axis, 0.0)
            if engaged and voltage:
                self._applied[axis] = voltage
            # Exact step of L di/dt = u - R i over the cycle.
            decay = math.exp(-true["R"] * dt / inductance)
            current = current * decay + (applied / true["R"]) * (1.0 - decay) if engaged else 0.0
            if axis == "d":
                self.i_d, self._int_d = current, integral
            else:
                self.i_q, self._int_q = current, integral
        torque = 1.5 * true["pole_pairs"] * true["flux_pm"] * self.i_q
        self.omega += (torque - self.FRICTION * self.omega) / true["J"] * dt

    def on_current(self, i_d: float, i_q: float, at: float = 0.0) -> None:
        """A current setpoint received at the monotonic time ``at``: it acts from the cycle of that time."""
        self._pending.append((at, "current", (i_d, i_q)))

    def on_speed(self, speed: float, at: float = 0.0) -> None:
        self._pending.append((at, "speed", (speed,)))

    def receive(self, until: float) -> None:
        """Takes the setpoints received up to ``until``: the cycles run in batches, setpoints act in time."""
        while self._pending and self._pending[0][0] <= until:
            _, mode, values = self._pending.pop(0)
            if mode == "current":
                self.mode, (self.setpoint_d, self.setpoint_q) = "current", values
            else:
                if self.mode != "speed":
                    self._int_speed = 0.0
                self.mode, self.setpoint_speed = "speed", values[0]


class DemoIdentification:
    """UNIMOC's motor identification as the bus sees it: each step "measures" for :attr:`measure_time`.

    START_IDENTIFICATION with ``M1`` .. ``M5`` (or a list; empty: M1,M2) while
    neither engaged nor E-stopped nor the startup aid runs; the steps run in
    the drive's order (M1, M2 d, M2 q, M5, M4, M3), the turning ones only
    after CONTINUE ``shaft-free`` (WAITING, needs SHAFT_FREE, once); then
    DONE with the results of :attr:`DemoMotor.TRUE` in ``unimoc.identify.result.*``.
    M4 turns the set pole pairs and always passes, as in the firmware.
    APPLY_IDENTIFICATION (UNIMOC v0.5.1) writes passed results into the
    settings; :attr:`apply_command` False answers BAD_COMMAND as v0.5.0 did.
    """

    APPLY: ClassVar[dict[str, tuple[int, tuple[tuple[str, str], ...]]]] = {
        "R": (1, (("R", "unimoc.motor.stator.R"),)),
        "dead_time": (1, (("dead_time", "unimoc.control.dtc.dead_time"),)),
        "L_d": (3, (("L_d", "unimoc.motor.pmsm.L_d"),)),
        "L_q": (3, (("L_q", "unimoc.motor.pmsm.L_q"),)),
        "L": (3, (("L", "unimoc.motor.stator.L"),)),
        "flux_pm": (6, (("flux_pm", "unimoc.motor.pmsm.flux_pm"),)),
        "hall": (
            7,
            (("hall_offset", "unimoc.observer.hall.offset"), ("hall_map", "unimoc.observer.hall.map")),
        ),
    }
    """APPLY_IDENTIFICATION names: the step that must have passed, the results and their settings."""
    apply_command = True

    ORDER = (("M1", (1,)), ("M2", (2, 3)), ("M5", (7,)), ("M4", (8,)), ("M3", (6,)))
    ROTATING_STEPS = (6, 7, 8)
    DONE, FAULT = 4, 5
    measure_time = 0.1

    def __init__(self, registers: Any, motor: DemoMotor, engaged: Any, estopped: Any, startup: Any) -> None:
        self._motor = motor
        self._engaged = engaged
        self._estopped = estopped
        self._startup = startup
        self.running = False
        self.started = False
        self.step = 0
        self.queue: list[int] = []
        self.passed = self.failed = self.fault = self.counter = 0
        self.waiting_shaft = False
        self.since = 0.0
        self.results: dict[str, float] = {}
        names = [
            "R",
            "dead_time",
            "dead_time_voltage",
            "L_d",
            "L_q",
            "L",
            "R_ac",
            "flux_pm",
            "flux_pm_spread",
            "hall_offset",
            "hall_deviation",
            "hall_lag",
            "hall_map",
            "turn_pole_pairs",
        ]
        for name in names:
            registers["unimoc.identify.result." + name] = lambda name=name: Value(
                real32=Real32([self.results.get(name, math.nan)])
            )

    def command(self, command: int, parameter: str) -> tuple[int, str]:
        Status = uavcan.node.ExecuteCommand_1.Response
        if command == 0x0201:
            names = [part.strip().upper() for part in parameter.split(",") if part.strip()] or ["M1", "M2"]
            if any(name not in dict(self.ORDER) for name in names):
                return Status.STATUS_BAD_PARAMETER, "expected M1 to M5 or a list like M1,M2"
            if self._engaged():
                return Status.STATUS_BAD_STATE, "engaged: disengage first"
            if self._estopped():
                return Status.STATUS_BAD_STATE, "emergency stop latched: restart first"
            if self.running:
                return Status.STATUS_BAD_STATE, "the identification runs already"
            if self._startup.running:
                return Status.STATUS_BAD_STATE, "the startup aid runs"
            self.queue = [step for name, steps in self.ORDER if name in names for step in steps]
            self.running, self.started, self.passed, self.failed, self.fault = True, True, 0, 0, 0
            self.results = {}
            self._enter(self.queue.pop(0))
            return Status.STATUS_SUCCESS, "started"
        if command == 0x0202:
            if not self.running or not self.waiting_shaft:
                return Status.STATUS_BAD_STATE, "the identification does not wait"
            if parameter != "shaft-free":
                return Status.STATUS_BAD_PARAMETER, "confirm shaft-free"
            self.waiting_shaft = False
            self.since = time.monotonic()
            return Status.STATUS_SUCCESS, ""
        if command == 0x0205 and self.apply_command:
            return self._apply(parameter)
        return Status.STATUS_BAD_COMMAND, "not implemented"

    def _apply(self, parameter: str) -> tuple[int, str]:
        Status = uavcan.node.ExecuteCommand_1.Response
        names = [part.strip() for part in parameter.split(",") if part.strip()]
        if any(name not in self.APPLY for name in names):
            return Status.STATUS_BAD_PARAMETER, "expected R,dead_time,L_d,L_q,L,flux_pm,hall"
        if self.running:
            return Status.STATUS_BAD_STATE, "a procedure runs"
        passed = [name for name, (step, _) in self.APPLY.items() if self.passed >> step & 1]
        names = names or passed
        if not names:
            return Status.STATUS_BAD_STATE, "no passed result to apply"
        for name in names:
            if name not in passed:
                return Status.STATUS_BAD_STATE, f"{name}: not passed"
        for name in names:
            for result, setting in self.APPLY[name][1]:
                self._motor.values[setting] = float(self.results[result])
        return Status.STATUS_SUCCESS, "applied: STORE keeps them"

    def abort(self, fault: int = DemoStartup.FAULT_ABORTED) -> None:
        if self.running:
            self.running, self.step, self.fault, self.waiting_shaft = False, self.FAULT, fault, False

    def _enter(self, step: int) -> None:
        self.step, self.since, self.counter = step, time.monotonic(), 0
        if step in self.ROTATING_STEPS and not (self.passed & sum(1 << s for s in self.ROTATING_STEPS)):
            self.waiting_shaft = True

    def update(self) -> None:
        """Ends a step once it has measured and enters the next one."""
        if not self.running or self.waiting_shaft or time.monotonic() - self.since < self.measure_time:
            return
        true = DemoMotor.TRUE
        step = self.step
        if step == 1:
            self.results.update(R=true["R"], dead_time=4.0e-7, dead_time_voltage=0.35)
        elif step == 3:
            mean = (true["L_d"] + true["L_q"]) / 2
            self.results.update(L_d=true["L_d"], L_q=true["L_q"], L=mean, R_ac=true["R"] * 1.04)
        elif step == 7:
            self.results.update(hall_offset=0.52, hall_map=0.0, hall_deviation=0.03, hall_lag=0.05)
            self.counter = 24
        elif step == 8:
            self.results["turn_pole_pairs"] = self._motor["unimoc.motor.pole_pairs"]
            self.counter = int(self._motor["unimoc.motor.pole_pairs"])
        elif step == 6:
            self.results.update(flux_pm=true["flux_pm"], flux_pm_spread=0.004)
        self.passed |= 1 << step
        if self.queue:
            self._enter(self.queue.pop(0))
        else:
            self.running, self.step = False, self.DONE

    def status(self) -> Any:
        import unimoc.drive

        Message = unimoc.drive.CommissioningStatus_0_1
        if self.running:
            measured = time.monotonic() - self.since >= self.measure_time
            state = Message.STATE_WAITING if self.waiting_shaft else Message.STATE_MEASURING
            progress = (
                0
                if self.waiting_shaft
                else min(99, int(100 * (time.monotonic() - self.since) / self.measure_time))
            )
            if measured and not self.waiting_shaft:
                progress = 99
        elif self.step == self.DONE:
            state, progress = Message.STATE_DONE, 0
        elif self.step == self.FAULT:
            aborted = self.fault in (DemoStartup.FAULT_ABORTED, DemoStartup.FAULT_ESTOP)
            state, progress = (Message.STATE_ABORTED if aborted else Message.STATE_FAILED), 0
        else:
            state, progress = Message.STATE_IDLE, 0
        return Message(
            procedure=Message.PROCEDURE_IDENTIFICATION,
            step=self.step,
            state=state,
            needs=Message.NEEDS_SHAFT_FREE if self.running and self.waiting_shaft else Message.NEEDS_NONE,
            progress=progress,
            passed=self.passed,
            failed=self.failed,
            fault=self.fault,
            counter=self.counter,
        )


class DemoDevice:
    def __init__(
        self,
        transport: pycyphal.transport.Transport,
        name: str = "org.tecnologic.cypilot.demo",
        tick_period_us: float = 100.0,
        trigger_subject: int = 65535,
    ) -> None:
        """``trigger_subject``: the ports of ``cymon.TriggerEvent`` (65535: disabled, as on UNIMOC)."""
        env = {f"UAVCAN__SRV__{k.upper()}__ID": str(v) for k, v in SERVICE_IDS.items()}
        env["UAVCAN__PUB__TELEMETRY__ID"] = str(TELEMETRY_SUBJECT)
        env["UAVCAN__SUB__READINESS__ID"] = str(READINESS_SUBJECT)
        env["UAVCAN__SUB__CURRENT_SETPOINT__ID"] = str(CURRENT_SETPOINT_SUBJECT)
        env["UAVCAN__SUB__SPEED_SETPOINT__ID"] = str(SPEED_SETPOINT_SUBJECT)
        env["UAVCAN__PUB__COMMISSIONING__ID"] = str(COMMISSIONING_SUBJECT)
        env["UAVCAN__PUB__HOMING_STATE__ID"] = str(HOMING_SUBJECT)
        registry = pycyphal.application.make_registry(None, env)
        info = uavcan.node.GetInfo_1.Response(
            protocol_version=uavcan.node.Version_1(1, 0),
            software_version=uavcan.node.Version_1(*(int(part) for part in __version__.split(".")[:2])),
            hardware_version=uavcan.node.Version_1(1, 0),
            unique_id=hashlib.md5(name.encode()).digest(),
            name=name,
        )
        self.node = pycyphal.application.make_node(info, registry, transport=transport)
        self.node.heartbeat_publisher.mode = uavcan.node.Mode_1.OPERATIONAL
        self.amplitude = 1.0
        self.frequency = 50.0
        self.engaged = False
        self.estopped = False
        self.readiness_deadline = 0.0
        self.store_count = 0
        self.timing_resets = 0
        self.homing = HOMING_IDLE
        self.homing_time = 0.3
        self._homing_done_at = 0.0
        self.t = 0.0
        registers = self.node.registry
        registers["demo.amplitude"] = lambda: Value(real32=Real32([self.amplitude])), self._set_amplitude
        registers["demo.frequency"] = lambda: Value(real32=Real32([self.frequency])), self._set_frequency
        registers["demo.engaged"] = lambda: Value(natural16=Natural16([int(self.engaged)]))
        registers["demo.store_count"] = lambda: Value(natural16=Natural16([self.store_count]))
        registers["unimoc.settings.pending"] = lambda: Value(bit=Bit([False]))
        self.startup = DemoStartup(registers, lambda: self.engaged, lambda: self.estopped)
        self.motor = DemoMotor(registers)
        self.identification = DemoIdentification(
            registers, self.motor, lambda: self.engaged, lambda: self.estopped, self.startup
        )
        self._identification_last = False
        for name in ("uavcan.pub.cymon_trigger", "uavcan.sub.cymon_trigger"):
            registers[f"{name}.id"] = Value(natural16=Natural16([trigger_subject]))
            registers[f"{name}.type"] = Value(string=String("cymon.TriggerEvent.0.1"))
        self._trigger_pub: Any = None
        self._trigger_sub: Any = None

        variables = [("sine", "A"), ("cosine", "A"), ("ramp", ""), ("engaged", ""), *DemoMotor.VARIABLES]
        self.capture = CaptureEngine(variables, self._read_variable, tick_period_us)
        self._tick_period_s = tick_period_us * 1e-6
        self._tasks: list[asyncio.Task[None]] = []

        get = self.node.get_server
        get(cymon_dsdl.GetVariableList_0_1, "cymon_variables").serve_in_background(self._on_variables)
        get(cymon_dsdl.GetBufferInfo_0_1, "cymon_buffer_info").serve_in_background(self._on_buffer_info)
        get(cymon_dsdl.SetupCapture_0_1, "cymon_setup").serve_in_background(self._on_setup)
        get(cymon_dsdl.ArmTrigger_0_1, "cymon_arm").serve_in_background(self._on_arm)
        get(cymon_dsdl.ReadSamples_0_1, "cymon_read").serve_in_background(self._on_read)
        get(uavcan.node.ExecuteCommand_1).serve_in_background(self._on_command)
        self._telemetry = self.node.make_publisher(uavcan.primitive.array.Real32_1_0, "telemetry")
        self._readiness = self.node.make_subscriber(reg.udral.service.common.Readiness_0_1, "readiness")
        self._readiness.receive_in_background(self._on_readiness)
        import unimoc.drive

        current = self.node.make_subscriber(unimoc.drive.CurrentSetpoint_0_1, "current_setpoint")
        current.receive_in_background(self._on_current_setpoint)
        speed = self.node.make_subscriber(uavcan.si.unit.angular_velocity.Scalar_1_0, "speed_setpoint")
        speed.receive_in_background(self._on_speed_setpoint)
        self._log = self.node.make_publisher(uavcan.diagnostic.Record_1)
        self._commissioning = self.node.make_publisher(unimoc.drive.CommissioningStatus_0_1, "commissioning")
        self._commissioning_last: Any = None
        self._commissioning_due = 0.0
        homing_type = uavcan.primitive.scalar.Natural8_1_0
        self._homing_publisher = self.node.make_publisher(homing_type, "homing_state")
        self._homing_last = -1
        self._homing_due = 0.0

    def _set_amplitude(self, value: Value) -> None:
        self.amplitude = float(value.real32.value[0])

    def _set_frequency(self, value: Value) -> None:
        self.frequency = float(value.real32.value[0])

    def _read_variable(self, index: int) -> float:
        if index >= 4:
            return self.motor.variable(index - 4)
        w = 2 * math.pi * self.frequency * self.t
        return [
            self.amplitude * math.sin(w),
            self.amplitude * math.cos(w),
            (self.t * 10.0) % 1.0,
            float(self.engaged),
        ][index]

    def _apply_trigger_ports(self) -> None:
        """(Re)creates the trigger ports from their registers, as UNIMOC does at start."""
        for port in (self._trigger_pub, self._trigger_sub):
            if port is not None:
                port.close()
        self._trigger_pub = self._trigger_sub = None
        registry = self.node.registry
        pub = int(registry["uavcan.pub.cymon_trigger.id"])
        sub = int(registry["uavcan.sub.cymon_trigger.id"])
        if pub <= 8191:
            self._trigger_pub = self.node.presentation.make_publisher(cymon_dsdl.TriggerEvent_0_1, pub)
        if sub <= 8191:
            self._trigger_sub = self.node.presentation.make_subscriber(cymon_dsdl.TriggerEvent_0_1, sub)
            self._trigger_sub.receive_in_background(self._on_trigger_event)

    async def _on_trigger_event(self, _: Any, transfer: Any) -> None:
        if transfer.source_node_id != self.node.id and self.capture.state == ARMED:
            self.capture.trigger_requested = True

    async def _publish_trigger(self) -> None:
        event, self.capture.trigger_event = self.capture.trigger_event, None
        if event is not None and self._trigger_pub is not None:
            source, mode, value = event
            await self._trigger_pub.publish(
                cymon_dsdl.TriggerEvent_0_1(
                    source_variable_id=source, mode=cymon_dsdl.TriggerMode_0_1(mode), trigger_value=value
                )
            )

    def start(self) -> None:
        self.node.start()
        self._apply_trigger_ports()
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._sampling()), loop.create_task(self._publishing())]

    def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        self.node.close()

    async def _sampling(self) -> None:
        """Advances the virtual tick in real time (in batches, like an interrupt that catches up).

        A batch catches up at most :data:`MAX_BATCH` seconds: on a host too slow for the cycle
        (a loaded CI runner) the demo drops the rest instead of falling ever further behind,
        which would starve the event loop and with it every service of the bus.
        """
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.005)
            now = time.monotonic()
            last = max(last, now - MAX_BATCH)
            ticks = int((now - last) / self._tick_period_s)
            for index in range(ticks):
                self.t += self._tick_period_s
                self.motor.receive(last + (index + 1) * self._tick_period_s)
                self.motor.tick(self._tick_period_s, self.engaged)
                self.capture.tick()
            last += ticks * self._tick_period_s
            if self.capture.trigger_event is not None:
                await self._publish_trigger()

    async def _publishing(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if self.engaged and time.monotonic() > self.readiness_deadline:
                await self._set_engaged(False, "readiness timeout")
            self._update_status()
            await self._publish_commissioning()
            await self._publish_homing()
            # Slow signals: the 20 Hz telemetry would alias the 50 Hz scope signal.
            w = 2 * math.pi * 0.5 * self.t
            values = [self.amplitude * math.sin(w), self.amplitude * math.cos(w), 5.0 * float(self.engaged)]
            await self._telemetry.publish(uavcan.primitive.array.Real32_1_0(values))

    async def _publish_commissioning(self) -> None:
        """On every change, at 2 Hz in a run and at 0.5 Hz otherwise, like UNIMOC: the last procedure."""
        self.identification.update()
        status = self.identification.status() if self._identification_last else self.startup.status()
        running = self.identification.running or self.startup.running
        fields = pycyphal.dsdl.to_builtin(status)
        now = time.monotonic()
        if fields == self._commissioning_last and now < self._commissioning_due:
            return
        self._commissioning_last = fields
        self._commissioning_due = now + (0.5 if running else 2.0)
        await self._commissioning.publish(status)

    async def _publish_homing(self) -> None:
        """The homing run and its state: on every change, at 2 Hz searching and 0.5 Hz otherwise."""
        now = time.monotonic()
        if self.homing == HOMING_SEARCHING:
            if not self.engaged:
                self.homing = HOMING_FAULT
            elif now >= self._homing_done_at:
                self.homing = HOMING_DONE
        if self.homing == self._homing_last and now < self._homing_due:
            return
        self._homing_last = self.homing
        self._homing_due = now + (0.5 if self.homing == HOMING_SEARCHING else 2.0)
        await self._homing_publisher.publish(uavcan.primitive.scalar.Natural8_1_0(self.homing))

    def _update_status(self) -> None:
        """The UNIMOC vendor status bits: power stage (0..2), engaged (3), E-stop latched (5)."""
        procedure = self.startup.running or self.identification.running
        code = (0x01 | 0x08) if self.engaged else (0x01 if procedure else 0x00)
        if self.estopped:
            code |= 0x20
        self.node.heartbeat_publisher.vendor_specific_status_code = code

    async def _set_engaged(self, engaged: bool, why: str) -> None:
        if engaged != self.engaged:
            self.engaged = engaged
            self._update_status()
            text = f"{'engaged' if engaged else 'disengaged'}: {why}"
            await self._log.publish(
                uavcan.diagnostic.Record_1(
                    severity=uavcan.diagnostic.Severity_1(4 if not engaged else 2), text=text
                )
            )

    async def _on_readiness(self, msg: Any, _: pycyphal.transport.TransferFrom) -> None:
        procedure = self.startup.running or self.identification.running
        if msg.value == ENGAGED and not self.estopped and not procedure:
            self.readiness_deadline = time.monotonic() + 0.5
            await self._set_engaged(True, "readiness ENGAGED")
        else:
            await self._set_engaged(False, "readiness not ENGAGED")

    async def _on_command(self, request: Any, _: Any) -> Any:
        Status = uavcan.node.ExecuteCommand_1.Response
        if request.command == 65531:
            self.estopped = True
            self.startup.abort(DemoStartup.FAULT_ESTOP)
            self.identification.abort(DemoStartup.FAULT_ESTOP)
            self._update_status()
            await self._set_engaged(False, "emergency stop")
            return Status(status=Status.STATUS_SUCCESS)
        if request.command == 65530:
            if self.engaged:
                return Status(status=Status.STATUS_BAD_STATE)
            self.store_count += 1
            return Status(status=Status.STATUS_SUCCESS)
        if request.command == 65535:
            self.estopped = False
            self._update_status()
            self._apply_trigger_ports()
            return Status(status=Status.STATUS_SUCCESS)
        if request.command == RESET_TIMING:
            self.timing_resets += 1
            return Status(status=Status.STATUS_SUCCESS)
        if request.command == START_HOMING:
            if not self.engaged:
                return Status(status=Status.STATUS_BAD_STATE, output="engage in position control first")
            if self.homing == HOMING_SEARCHING:
                return Status(status=Status.STATUS_BAD_STATE, output="homing runs already")
            self.homing = HOMING_SEARCHING
            self._homing_done_at = time.monotonic() + self.homing_time
            return Status(status=Status.STATUS_SUCCESS)
        if self.startup.handles(request.command):
            command = int(request.command)
            parameter = request.parameter.tobytes().decode(errors="replace")
            if command == DemoStartup.ABORT:
                self.identification.abort()
                status, output = self.startup.command(command, parameter)
            elif command in (0x0201, 0x0205) or (
                command == DemoStartup.CONTINUE and self.identification.running
            ):
                status, output = self.identification.command(command, parameter)
                if command == 0x0201 and status == Status.STATUS_SUCCESS:
                    self._identification_last = True
            elif command == DemoStartup.START and self.identification.running:
                status, output = Status.STATUS_BAD_STATE, "the identification runs"
            else:
                status, output = self.startup.command(command, parameter)
                if command == DemoStartup.START and status == Status.STATUS_SUCCESS:
                    self._identification_last = False
            return Status(status=status, output=output)
        return Status(status=Status.STATUS_BAD_COMMAND)

    async def _on_current_setpoint(self, msg: Any, _: Any) -> None:
        self.motor.on_current(float(msg.i_d), float(msg.i_q), time.monotonic())

    async def _on_speed_setpoint(self, msg: Any, _: Any) -> None:
        self.motor.on_speed(float(msg.radian_per_second), time.monotonic())

    async def _on_variables(self, request: Any, _: Any) -> Any:
        if request.index < len(self.capture.variables):
            name, unit = self.capture.variables[request.index]
            return cymon_dsdl.GetVariableList_0_1.Response(name=name, unit=unit)
        return cymon_dsdl.GetVariableList_0_1.Response()

    async def _on_buffer_info(self, _: Any, __: Any) -> Any:
        c = self.capture
        return cymon_dsdl.GetBufferInfo_0_1.Response(
            buffer_bytes=4 * c.buffer_floats,
            max_channels=c.max_channels,
            max_frames=c.buffer_floats,
            max_read_samples=64,
            tick_period_us=c.tick_period_us,
        )

    async def _on_setup(self, request: Any, _: Any) -> Any:
        code, period = self.capture.setup(
            [int(c) for c in request.channel_ids],
            float(request.sample_period_us),
            int(request.num_samples),
            int(request.pretrigger_samples),
        )
        return cymon_dsdl.SetupCapture_0_1.Response(
            result=cymon_dsdl.Error_0_1(code), actual_sample_period_us=period
        )

    async def _on_arm(self, request: Any, _: Any) -> Any:
        code = self.capture.arm(
            bool(request.arm),
            int(request.source_variable_id),
            int(request.mode.value),
            float(request.level),
            float(request.hysteresis_band),
        )
        return cymon_dsdl.ArmTrigger_0_1.Response(result=cymon_dsdl.Error_0_1(code))

    async def _on_read(self, request: Any, _: Any) -> Any:
        c = self.capture
        resp = cymon_dsdl.ReadSamples_0_1.Response(state=cymon_dsdl.CaptureState_0_1(c.state))
        if c.state == IDLE:
            return resp
        resp.num_channels, resp.num_samples, resp.pretrigger_samples, resp.sample_period_us = (
            len(c.channels),
            c.num_samples,
            c.pretrigger,
            c.period_us,
        )
        if c.state != COMPLETE:
            return resp
        per_response = 64 // len(c.channels)
        count = min(int(request.max_frames), per_response)
        frames = c.frames()[request.frame_offset : request.frame_offset + count]
        resp.samples = [v for f in frames for v in f]
        resp.end_of_data = request.frame_offset + len(frames) >= c.num_samples
        return resp
