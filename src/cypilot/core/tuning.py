# SPDX-License-Identifier: Apache-2.0
"""Controller commissioning of a UNIMOC drive: loop gains from the motor data, and step tests.

The gains of the current, speed and position loops are registers that take
effect at once, also while engaged (UNIMOC's live tuning). This module
designs them from the motor data (as UNIMOC's factory defaults do from the
hoverboard motor) and measures how a loop answers a step:

- **Current loop** (``unimoc.control.current.kp_d`` .. ``ki_q``): a PI with
  pole-zero cancellation, ``kp = L w_c`` and ``ki = R w_c`` per axis with the
  current bandwidth ``w_c`` [rad/s]; the closed loop is then a first-order lag
  with ``1/w_c``.
- **Speed loop** (``unimoc.control.speed.kp`` [N m s/rad], ``.ki`` = 1/T_i
  [1/s], ``T = kp (e + ki int e)``): the crossover ``w_s = kp / J`` and the PI
  zero a quarter below it, ``ki = w_s / 4``.
- **Position loop** (``unimoc.control.pos.kp`` [1/s]): the bandwidth itself.

Each outer loop should stay well below the inner one (a speed bandwidth at
most a tenth of the current bandwidth, a position bandwidth at most a quarter
of the speed bandwidth); :func:`design` warns otherwise.

A step test (:func:`step_test`) runs on a drive the operator has enabled (it
never engages one itself): it holds the setpoint before the step, arms a cymon
capture of the loop's trace variables, sends the step through the
controller's setpoint publication, reads the capture and returns to the
setpoint before. The current step goes on the d axis by default: on a PMSM a d
current makes no torque, so the shaft only aligns. A q step and a speed step
turn the motor.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from cypilot.core.control import ControlError, Controller, DriveTarget, SetpointMode
from cypilot.core.registers import RegisterClient, RegisterError, RegisterValue
from cypilot.core.scope import CaptureRequest, ScopeClient, ScopeError

CURRENT_GAINS = (
    "unimoc.control.current.kp_d",
    "unimoc.control.current.ki_d",
    "unimoc.control.current.kp_q",
    "unimoc.control.current.ki_q",
)
SPEED_GAINS = ("unimoc.control.speed.kp", "unimoc.control.speed.ki")
POSITION_GAINS = ("unimoc.control.pos.kp",)
GAINS = (*CURRENT_GAINS, *SPEED_GAINS, *POSITION_GAINS)
"""The gains this module designs; all take effect at once, also while engaged."""
MOTOR = {
    "R": "unimoc.motor.stator.R",
    "L_d": "unimoc.motor.pmsm.L_d",
    "L_q": "unimoc.motor.pmsm.L_q",
    "J": "unimoc.motor.mechanics.J",
    "pole_pairs": "unimoc.motor.pole_pairs",
    "flux_pm": "unimoc.motor.pmsm.flux_pm",
    "i_max": "unimoc.motor.limits.i_max",
    "omega_max": "unimoc.motor.limits.omega_max",
}
"""The motor data the design needs (the identification measures R, L_d, L_q and psi_PM)."""

CURRENT_BANDWIDTH_LIMIT = 2 * math.pi * 16000.0 / 20
"""A current bandwidth above a twentieth of the 16 kHz control rate loses phase to the cycle delay."""
SPEED_RATIO = 10.0
POSITION_RATIO = 4.0

LOOPS = ("current_d", "current_q", "speed")
"""The loops a step test measures."""
CURRENT_SAMPLES = 200
SPEED_SAMPLES = 250
SETTLE = 0.3
"""Seconds the setpoint before the step holds before the capture is armed."""
SETTLE_TIMEOUT = 3.0
"""Seconds a current reference may take to reach the setpoint before the step (a late or lost transfer)."""
SPEED_DURATION = 1.0
SETTLING_BAND = 0.02


class TuningError(RuntimeError):
    """The design lacks motor data, or a step test cannot run (with the reason)."""


@dataclass(frozen=True)
class Design:
    """Gains designed from the motor data and the bandwidths [rad/s]."""

    gains: dict[str, float]
    bandwidths: dict[str, float]
    warnings: list[str] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {"gains": self.gains, "bandwidths": self.bandwidths, "warnings": self.warnings}


def present_bandwidths(values: dict[str, float | None]) -> dict[str, float | None]:
    """The bandwidths [rad/s] the present gains give with the present motor data."""

    def ratio(gain: str, data: str) -> float | None:
        numerator, denominator = values.get(gain), values.get(MOTOR[data])
        if numerator is None or not denominator:
            return None
        return numerator / denominator

    return {
        "current": ratio("unimoc.control.current.kp_q", "L_q") or ratio("unimoc.control.current.kp_d", "L_d"),
        "speed": ratio("unimoc.control.speed.kp", "J"),
        "position": values.get("unimoc.control.pos.kp"),
    }


def design(
    values: dict[str, float | None],
    *,
    current: float | None = None,
    speed: float | None = None,
    position: float | None = None,
) -> Design:
    """The gains of the loops whose bandwidth [rad/s] is given, from the motor data in ``values``."""
    gains: dict[str, float] = {}
    warnings: list[str] = []

    def need(*names: str) -> list[float]:
        found = [values.get(MOTOR[name]) for name in names]
        missing = [MOTOR[name] for name, value in zip(names, found, strict=True) if not value or value <= 0]
        if missing:
            raise TuningError(f"the design needs {', '.join(missing)} (measure or enter them first)")
        return [float(value) for value in found if value is not None]

    for name, bandwidth in (("current", current), ("speed", speed), ("position", position)):
        if bandwidth is not None and not (math.isfinite(bandwidth) and bandwidth > 0):
            raise ValueError(f"the {name} bandwidth must be positive")
    if current is not None:
        r, l_d, l_q = need("R", "L_d", "L_q")
        gains.update(
            {
                "unimoc.control.current.kp_d": l_d * current,
                "unimoc.control.current.ki_d": r * current,
                "unimoc.control.current.kp_q": l_q * current,
                "unimoc.control.current.ki_q": r * current,
            }
        )
        if current > CURRENT_BANDWIDTH_LIMIT:
            warnings.append(
                f"a current bandwidth above {CURRENT_BANDWIDTH_LIMIT:.0f} rad/s loses phase margin to the "
                "control cycle"
            )
    if speed is not None:
        (j,) = need("J")
        gains.update({"unimoc.control.speed.kp": j * speed, "unimoc.control.speed.ki": speed / 4.0})
    if position is not None:
        gains["unimoc.control.pos.kp"] = position

    present = present_bandwidths(values)
    inner_current = current or present["current"]
    inner_speed = speed or present["speed"]
    if speed is not None and inner_current and speed > inner_current / SPEED_RATIO:
        warnings.append(
            f"keep the speed bandwidth below a tenth of the current bandwidth ({inner_current:.0f} rad/s)"
        )
    if position is not None and inner_speed and position > inner_speed / POSITION_RATIO:
        warnings.append(
            f"keep the position bandwidth below a quarter of the speed bandwidth ({inner_speed:.1f} rad/s)"
        )
    bandwidths = {
        name: value
        for name, value in (("current", current), ("speed", speed), ("position", position))
        if value is not None
    }
    return Design(gains, bandwidths, warnings)


async def read_values(registers: RegisterClient, extra: Sequence[str] = ()) -> dict[str, float | None]:
    """The gains and the motor data of a node; None for a register it lacks."""
    names = list(dict.fromkeys([*GAINS, *MOTOR.values(), *extra]))
    found = {register.name: register for register in await registers.scan(names)}
    return {name: found[name].value.number() if name in found else None for name in names}


async def write_gains(registers: RegisterClient, gains: dict[str, float]) -> dict[str, float]:
    """Writes gains (only the ones of :data:`GAINS`); the values the node took. A refused one raises."""
    unknown = [name for name in gains if name not in GAINS]
    if unknown:
        raise ValueError(f"not a loop gain: {', '.join(unknown)}")
    taken: dict[str, float] = {}
    for name, value in gains.items():
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name}: a gain is a finite value >= 0")
        try:
            present = await registers.read(name)
            if present.value.kind == "empty":
                raise TuningError(f"the node has no register {name}")
            result = await registers.write(name, RegisterValue(present.value.kind, [float(value)]))
        except RegisterError as error:
            raise TuningError(f"{name}: {error}") from error
        number = result.register.value.number()
        if not result.accepted or number is None:
            raise TuningError(f"the node did not take {name} = {value:g} (kept {number})")
        taken[name] = number
    return taken


@dataclass(frozen=True)
class StepMetrics:
    """How a loop answered a step (times [s] from the step)."""

    start: float
    target: float
    final: float
    rise_time: float | None
    """10 % to 90 % of the step; None: the response did not get there."""
    overshoot: float
    """Above the target, as a share of the step (0.1: 10 %)."""
    settling_time: float | None
    """Until the response stays within 2 % of the step; None: not within the capture."""

    @property
    def error(self) -> float:
        return self.target - self.final

    def json(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "target": self.target,
            "final": self.final,
            "error": self.error,
            "rise_time": self.rise_time,
            "overshoot": self.overshoot,
            "settling_time": self.settling_time,
        }


def step_metrics(t: Sequence[float], y: Sequence[float], start: float, target: float) -> StepMetrics:
    """Rise time, overshoot and settling time of ``y`` over ``t`` (the step at t = 0)."""
    if len(t) != len(y) or not t:
        raise ValueError("t and y need the same, non-zero length")
    span = target - start
    if span == 0:
        raise ValueError("the step has no height")
    after = [(time, (value - start) / span) for time, value in zip(t, y, strict=True) if time >= 0]
    if not after:
        raise ValueError("no sample after the step")

    def first(level: float) -> float | None:
        return next((time for time, z in after if z >= level), None)

    low, high = first(0.1), first(0.9)
    rise = high - low if low is not None and high is not None else None
    overshoot = max(0.0, max(z for _, z in after) - 1.0)
    outside = [index for index, (_, z) in enumerate(after) if abs(z - 1.0) > SETTLING_BAND]
    if not outside:
        settling: float | None = 0.0
    elif outside[-1] == len(after) - 1:
        settling = None
    else:
        settling = after[outside[-1] + 1][0]
    tail = [value for time, value in zip(t, y, strict=True) if time >= 0][-max(1, len(after) // 10) :]
    return StepMetrics(start, target, sum(tail) / len(tail), rise, overshoot, settling)


@dataclass(frozen=True)
class StepResult:
    """A measured step: the reference and the response over the time from the step."""

    node_id: int
    loop: str
    unit: str
    t: list[float]
    reference: list[float]
    response: list[float]
    metrics: StepMetrics
    extra: dict[str, list[float]] = field(default_factory=dict)
    """Further captured signals (the current demand of a speed step)."""
    note: str = ""

    def json(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "loop": self.loop,
            "unit": self.unit,
            "t": self.t,
            "reference": self.reference,
            "response": self.response,
            "extra": self.extra,
            "metrics": self.metrics.json(),
            "note": self.note,
        }


async def step_test(
    controller: Controller,
    scope: ScopeClient,
    target: DriveTarget,
    loop: str,
    amplitude: float,
    *,
    offset: float = 0.0,
    pole_pairs: int = 1,
    duration: float | None = None,
) -> StepResult:
    """A step of ``amplitude`` from ``offset`` on an enabled drive; back to ``offset`` afterwards.

    ``loop``: ``current_d``, ``current_q`` [A] or ``speed`` [rad/s,
    mechanical]. ``pole_pairs`` turns the electrical speed of the trace into
    the mechanical one.
    """
    if loop not in LOOPS:
        raise ValueError(f"unknown loop {loop!r}: expected {', '.join(LOOPS)}")
    if not (math.isfinite(amplitude) and amplitude != 0 and math.isfinite(offset)):
        raise ValueError("the step needs a finite, non-zero amplitude")
    node_id = target.node_id
    if node_id not in controller.engaged:
        raise TuningError(f"node {node_id} is not enabled: enable it first (a step test never engages)")
    mode = SetpointMode.SPEED if loop == "speed" else SetpointMode.CURRENT
    if mode not in target.setpoints:
        raise TuningError(f"node {node_id} subscribes no {mode.name.lower()} setpoint")
    try:
        info = await scope.info(node_id)
    except ScopeError as error:
        raise TuningError(f"a step test needs the cymon trace of node {node_id}: {error}") from error
    ids = {variable["name"]: int(variable["id"]) for variable in info["variables"]}
    buffer = info["buffer"]
    tick = float(buffer["tick_period_us"]) or 62.5

    def setpoint(value: float) -> tuple[float, ...]:
        if loop == "current_d":
            return (value, 0.0)
        if loop == "current_q":
            return (0.0, value)
        return (value,)

    def channel(name: str) -> int:
        if name not in ids:
            raise TuningError(f"node {node_id} has no trace variable {name}")
        return ids[name]

    if loop == "speed":
        speed = channel("electrical_speed")
        demand = ids.get("i_q_ref")
        channels = [speed] if demand is None else [speed, demand]
        samples = _samples(buffer, len(channels), SPEED_SAMPLES)
        span_us = (duration or SPEED_DURATION) * 1e6
        period = max(1, math.ceil(span_us / samples / tick)) * tick
        request = CaptureRequest(channels, period, samples, 0, "immediate", timeout_s=span_us * 1e-6 + 5.0)
    else:
        axis = loop[-1]
        reference_id, response_id = channel(f"i_{axis}_ref"), channel(f"i_{axis}")
        channels = [reference_id, response_id]
        samples = _samples(buffer, 2, CURRENT_SAMPLES)
        period = tick if duration is None else max(1, round(duration * 1e6 / samples / tick)) * tick
        request = CaptureRequest(
            channels,
            period,
            samples,
            samples // 8,
            "rising" if amplitude > 0 else "falling",
            reference_id,
            offset + amplitude / 2,
            timeout_s=3.0,
        )

    controller.drop_other_setpoints(target, mode)  # the drive follows the setpoint it received last
    controller.set_setpoint(target, mode, setpoint(offset))
    await asyncio.sleep(SETTLE)
    if loop != "speed":
        # The trigger needs the edge: a reference still at the last step (a setpoint transfer that
        # came late or got lost) would never cross the level. Check it before arming.
        await _reference_at(
            scope,
            node_id,
            request.trigger_source,
            offset,
            request.sample_period_us,
            tolerance=abs(amplitude) / 20,
        )
    try:
        period_us = await scope.start_capture(node_id, request)
        # cymon triggers only once its pre-trigger samples are recorded: a step before that is missed.
        await asyncio.sleep(max(0.02, 2 * request.pretrigger_samples * period_us * 1e-6))
        controller.set_setpoint(target, mode, setpoint(offset + amplitude))
        try:
            capture = await scope.finish_capture(node_id, request.timeout_s)
        except ScopeError as error:
            raise TuningError(f"the step was not captured: {error}") from error
    finally:
        with contextlib.suppress(ControlError):
            controller.set_setpoint(target, mode, setpoint(offset))

    if loop == "speed":
        scale = 1.0 / max(1, pole_pairs)
        response = [value * scale for value in capture.channels[0]]
        extra = {"i_q_ref": capture.channels[1]} if len(capture.channels) > 1 else {}
        t0 = _step_time(capture.t, capture.channels[1] if extra else response)
        t = [time - t0 for time in capture.t]
        reference = [offset if time < 0 else offset + amplitude for time in t]
        start = sum(response[:3]) / min(3, len(response))
        note = "The drive ramps the speed reference by unimoc.control.speed.accel_limit."
        metrics = step_metrics(t, response, start, offset + amplitude)
        return StepResult(node_id, loop, "rad/s", t, reference, response, metrics, extra, note)
    reference, response = capture.channels[0], capture.channels[1]
    before = response[: max(1, capture.pretrigger_samples)]
    metrics = step_metrics(capture.t, response, sum(before) / len(before), offset + amplitude)
    return StepResult(node_id, loop, "A", capture.t, reference, response, metrics)


async def _reference_at(
    scope: ScopeClient, node_id: int, variable: int, value: float, period_us: float, *, tolerance: float
) -> None:
    """Waits until a short capture shows ``variable`` at ``value`` (the drive took the setpoint)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_TIMEOUT
    request = CaptureRequest([variable], period_us, 16, 0, "immediate", timeout_s=2.0)
    last: float | None = None
    while True:
        try:
            capture = await scope.capture(node_id, request)
        except ScopeError as error:
            raise TuningError(f"the reference before the step could not be read: {error}") from error
        last = capture.channels[0][-1]
        if abs(last - value) <= tolerance:
            return
        if loop.time() > deadline:
            raise TuningError(
                f"node {node_id} did not take the setpoint before the step within {SETTLE_TIMEOUT:g} s "
                f"(reference {last:g}, setpoint {value:g})"
            )
        await asyncio.sleep(0.05)


def _samples(buffer: dict[str, Any], channels: int, wanted: int) -> int:
    """``wanted`` samples, or as many as the buffer holds of ``channels`` channels."""
    frames = int(buffer.get("max_frames") or wanted * channels)
    return max(16, min(wanted, frames // max(1, channels)))


def _step_time(t: Sequence[float], signal: Sequence[float]) -> float:
    """The time of the step: the sample before the signal first moves by a tenth of its swing."""
    first = signal[0]
    swing = max(abs(value - first) for value in signal)
    if swing == 0:
        return t[0]
    for index, value in enumerate(signal):
        if abs(value - first) > 0.1 * swing:
            return t[max(0, index - 1)]
    return t[0]
