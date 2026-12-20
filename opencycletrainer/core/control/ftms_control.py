from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import logging
import struct
import threading
from typing import Protocol

_logger = logging.getLogger(__name__)

from opencycletrainer.core.bike_physics import (
    ROLLING_RESISTANCE_COEFFICIENT,
    WIND_RESISTANCE_KG_PER_M,
)
from opencycletrainer.core.control.opentrueup import OpenTrueUpController, OpenTrueUpStatus
from opencycletrainer.core.workout_engine import EngineState, WorkoutEngineSnapshot
from opencycletrainer.core.workout_model import Workout, WorkoutInterval
from opencycletrainer.devices.decoders.ftms import ResistanceLevelRange
from opencycletrainer.devices.types import FTMS_CONTROL_POINT_CHARACTERISTIC_UUID
from opencycletrainer.storage.settings import DEFAULT_JOG_PERSISTENCE_MODE, JogPersistenceMode

_OPCODE_REQUEST_CONTROL = 0x00
_OPCODE_SET_TARGET_RESISTANCE = 0x04
_OPCODE_SET_TARGET_POWER = 0x05
_OPCODE_SET_INDOOR_BIKE_SIMULATION = 0x11
_OPCODE_SPIN_DOWN_CONTROL = 0x13
_OPCODE_RESPONSE_CODE = 0x80

_SPIN_DOWN_START = 0x01
_SPIN_DOWN_IGNORE = 0x02

_RESULT_SUCCESS = 0x01
_RESULT_OP_CODE_NOT_SUPPORTED = 0x02

_OPCODE_LABELS = {
    _OPCODE_REQUEST_CONTROL: "request_control",
    _OPCODE_SET_TARGET_RESISTANCE: "set_target_resistance",
    _OPCODE_SET_TARGET_POWER: "set_target_power",
    _OPCODE_SET_INDOOR_BIKE_SIMULATION: "set_indoor_bike_simulation",
    _OPCODE_SPIN_DOWN_CONTROL: "spin_down_control",
}

WORK_INTERVAL_MIN_PERCENT_FTP = 60.0
"""Minimum interval intensity (% FTP) treated as a 'work' interval for jog persistence."""

_RIDING_STATES = frozenset({EngineState.RUNNING, EngineState.RAMP_IN})
"""Engine states in which the trainer should be held at the interval setpoint."""

# Indoor Bike Simulation Parameters (FTMS 4.16.2.18): units per count of each field.
_SIMULATION_WIND_SPEED_RESOLUTION_MPS = 0.001
_SIMULATION_GRADE_RESOLUTION_PERCENT = 0.01
_SIMULATION_CRR_RESOLUTION = 0.0001
_SIMULATION_CW_RESOLUTION_KG_PER_M = 0.01
_SINT16_MIN = -32768
_SINT16_MAX = 32767
_UINT8_MAX = 255

MAX_SIMULATION_GRADE_PERCENT = 25.0
"""Steepest grade, up or down, the bridge will ask a trainer to simulate."""

SIMULATION_GRADE_STEP_PERCENT = 0.1
"""Grade is sent to the trainer in steps of this size, so tiny changes are not re-sent."""

SIMULATION_GRADE_SEND_INTERVAL_SECONDS = 1.0
"""Least ride time between grade changes sent mid-ride, so a slow trainer is not swamped."""

_FLAT_GRADE_PERCENT = 0.0

_RESULT_LABELS = {
    0x01: "success",
    0x02: "op_code_not_supported",
    0x03: "invalid_parameter",
    0x04: "operation_failed",
    0x05: "control_not_permitted",
}


class ControlMode(str, Enum):
    ERG = "erg"
    RESISTANCE = "resistance"
    SIMULATION = "simulation"


class FTMSControlError(RuntimeError):
    """Base error for FTMS trainer control failures."""


class FTMSControlAckTimeoutError(FTMSControlError):
    """Raised when a control-point ack does not arrive in time."""


class FTMSControlAckError(FTMSControlError):
    """Raised when a control-point ack returns a non-success result."""

    def __init__(self, message: str, *, result_code: int | None = None) -> None:
        super().__init__(message)
        self.result_code = result_code


@dataclass(frozen=True)
class SpinDownTargetSpeeds:
    """Target coast-down speed band returned by a Spin Down Control request (km/h)."""

    low_kmh: float
    high_kmh: float


@dataclass(frozen=True)
class FTMSControlAck:
    request_opcode: int
    result_code: int
    parameters: bytes = b""

    @property
    def request_label(self) -> str:
        return _OPCODE_LABELS.get(self.request_opcode, f"opcode_{self.request_opcode}")

    @property
    def result_label(self) -> str:
        return _RESULT_LABELS.get(self.result_code, f"result_{self.result_code}")


class FTMSControlTransport(Protocol):
    """Transport abstraction for FTMS control-point writes and indications."""

    def write_control_point(self, payload: bytes) -> Future[None]:
        """Send a write to the FTMS control point characteristic."""

    def set_indication_handler(self, handler: Callable[[bytes], None]) -> None:
        """Register a callback for FTMS control-point indications."""

    def read_resistance_level_range(self) -> ResistanceLevelRange | None:
        """Return trainer's supported resistance range, or None if unavailable."""

    def subscribe_status(self, handler: Callable[[bytes], None]) -> None:
        """Register a callback for Fitness Machine Status (0x2ADA) notifications."""


@dataclass
class _PendingAck:
    expected_opcode: int
    event: threading.Event
    result_code: int | None = None
    result_parameters: bytes = b""


class FTMSControl:
    def __init__(
        self,
        transport: FTMSControlTransport,
        *,
        ack_timeout_seconds: float = 2.0,
        write_timeout_seconds: float = 2.0,
    ) -> None:
        self._transport = transport
        self._ack_timeout_seconds = ack_timeout_seconds
        self._write_timeout_seconds = write_timeout_seconds
        self._mode = ControlMode.ERG
        self._command_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_ack: _PendingAck | None = None
        self._has_control = False
        self._resistance_range: ResistanceLevelRange | None = None
        self._resistance_range_loaded: bool = False

        self._transport.set_indication_handler(self.handle_control_point_indication)

    @property
    def mode(self) -> ControlMode:
        return self._mode

    def set_mode_erg(self) -> None:
        self._mode = ControlMode.ERG

    def set_mode_resistance(self) -> None:
        self._mode = ControlMode.RESISTANCE

    def set_mode_simulation(self) -> None:
        self._mode = ControlMode.SIMULATION

    def set_simulation_parameters(
        self,
        grade_percent: float,
        *,
        wind_speed_mps: float = 0.0,
        rolling_resistance: float = ROLLING_RESISTANCE_COEFFICIENT,
        wind_resistance_kg_per_m: float = WIND_RESISTANCE_KG_PER_M,
    ) -> FTMSControlAck:
        """Set the simulated road the trainer resists against (opcode 0x11).

        Encoded per FTMS as wind speed SINT16 (0.001 m/s), grade SINT16 (0.01 %),
        Crr UINT8 (0.0001) and Cw UINT8 (0.01 kg/m), least significant octet first.
        """
        wind_raw = int(round(float(wind_speed_mps) / _SIMULATION_WIND_SPEED_RESOLUTION_MPS))
        grade_raw = int(round(float(grade_percent) / _SIMULATION_GRADE_RESOLUTION_PERCENT))
        crr_raw = int(round(float(rolling_resistance) / _SIMULATION_CRR_RESOLUTION))
        cw_raw = int(round(float(wind_resistance_kg_per_m) / _SIMULATION_CW_RESOLUTION_KG_PER_M))
        if not _SINT16_MIN <= wind_raw <= _SINT16_MAX:
            raise ValueError("Simulation wind speed is outside the encodable range.")
        if not _SINT16_MIN <= grade_raw <= _SINT16_MAX:
            raise ValueError("Simulation grade is outside the encodable range.")
        if not 0 <= crr_raw <= _UINT8_MAX:
            raise ValueError("Rolling resistance coefficient is outside the encodable range.")
        if not 0 <= cw_raw <= _UINT8_MAX:
            raise ValueError("Wind resistance coefficient is outside the encodable range.")
        payload = struct.pack(
            "<BhhBB", _OPCODE_SET_INDOOR_BIKE_SIMULATION, wind_raw, grade_raw, crr_raw, cw_raw
        )
        return self._send_command_with_ack(
            request_opcode=_OPCODE_SET_INDOOR_BIKE_SIMULATION,
            payload=payload,
        )

    def set_erg_target_watts(self, watts: int) -> FTMSControlAck:
        watts_int = int(watts)
        if watts_int < 0 or watts_int > 32767:
            raise ValueError("ERG target watts must be between 0 and 32767.")
        payload = bytes([_OPCODE_SET_TARGET_POWER]) + watts_int.to_bytes(2, "little", signed=True)
        return self._send_command_with_ack(
            request_opcode=_OPCODE_SET_TARGET_POWER,
            payload=payload,
        )

    def set_resistance_level(self, level: float) -> FTMSControlAck:
        """Set resistance level (0–100%), normalized to the trainer's supported range.

        Maps 0–100 linearly onto [range.minimum, range.maximum] from the trainer's
        Supported Resistance Level Range characteristic (0x2AD6). Falls back to
        raw 0–100 if the range is unavailable. Encoded as SINT16 per FTMS spec (opcode 0x04).
        """
        level_f = float(level)
        if level_f < 0 or level_f > 100:
            raise ValueError("Resistance level must be between 0 and 100.")
        raw = _normalize_resistance(level_f, self._ensure_resistance_range())
        payload = struct.pack("<Bh", _OPCODE_SET_TARGET_RESISTANCE, raw)
        return self._send_command_with_ack(
            request_opcode=_OPCODE_SET_TARGET_RESISTANCE,
            payload=payload,
        )

    def _ensure_resistance_range(self) -> ResistanceLevelRange | None:
        if self._resistance_range_loaded:
            return self._resistance_range
        try:
            self._resistance_range = self._transport.read_resistance_level_range()
        except Exception as exc:
            _logger.warning("Could not read resistance level range: %s. Using raw 0–100.", exc)
            self._resistance_range = None
        self._resistance_range_loaded = True
        return self._resistance_range

    def start_spin_down(self) -> SpinDownTargetSpeeds:
        """Request a spin-down calibration (opcode 0x13, Start) and return the trainer's
        target coast-down speed band parsed from the response parameters."""
        payload = bytes([_OPCODE_SPIN_DOWN_CONTROL, _SPIN_DOWN_START])
        ack = self._send_command_with_ack(
            request_opcode=_OPCODE_SPIN_DOWN_CONTROL,
            payload=payload,
        )
        return _parse_spin_down_target_speeds(ack.parameters)

    def ignore_spin_down(self) -> FTMSControlAck:
        """Decline a spin-down calibration (opcode 0x13, Ignore)."""
        payload = bytes([_OPCODE_SPIN_DOWN_CONTROL, _SPIN_DOWN_IGNORE])
        return self._send_command_with_ack(
            request_opcode=_OPCODE_SPIN_DOWN_CONTROL,
            payload=payload,
        )

    def handle_control_point_indication(self, payload: bytes) -> None:
        if len(payload) < 3:
            return
        if payload[0] != _OPCODE_RESPONSE_CODE:
            return

        request_opcode = int(payload[1])
        result_code = int(payload[2])

        with self._pending_lock:
            pending = self._pending_ack
        if pending is None:
            return
        if pending.expected_opcode != request_opcode:
            return

        pending.result_code = result_code
        pending.result_parameters = bytes(payload[3:])
        pending.event.set()

    def _send_command_with_ack(self, *, request_opcode: int, payload: bytes) -> FTMSControlAck:
        with self._command_lock:
            if request_opcode != _OPCODE_REQUEST_CONTROL and not self._has_control:
                try:
                    control_ack = self._send_command_locked(
                        request_opcode=_OPCODE_REQUEST_CONTROL,
                        payload=bytes([_OPCODE_REQUEST_CONTROL]),
                    )
                except FTMSControlError:
                    self._has_control = False
                    raise
                self._has_control = control_ack.result_code == _RESULT_SUCCESS
            try:
                ack = self._send_command_locked(request_opcode=request_opcode, payload=payload)
            except FTMSControlError:
                self._has_control = False
                raise
            if request_opcode == _OPCODE_REQUEST_CONTROL and ack.result_code == _RESULT_SUCCESS:
                self._has_control = True
            return ack

    def _send_command_locked(self, *, request_opcode: int, payload: bytes) -> FTMSControlAck:
        pending = _PendingAck(
            expected_opcode=request_opcode,
            event=threading.Event(),
        )
        with self._pending_lock:
            self._pending_ack = pending

        try:
            write_future = self._transport.write_control_point(payload)
            try:
                write_future.result(timeout=self._write_timeout_seconds)
            except FutureTimeoutError as exc:
                msg = f"Timed out writing FTMS command '{_opcode_label(request_opcode)}'."
                _logger.warning(msg)
                raise FTMSControlAckTimeoutError(msg) from exc
            except Exception as exc:
                msg = f"FTMS write failed for '{_opcode_label(request_opcode)}': {exc}"
                _logger.error(msg)
                raise FTMSControlError(msg) from exc

            if not pending.event.wait(timeout=self._ack_timeout_seconds):
                msg = f"Timed out waiting for FTMS ack for '{_opcode_label(request_opcode)}'."
                _logger.warning(msg)
                raise FTMSControlAckTimeoutError(msg)

            result_code = pending.result_code
            if result_code is None:
                msg = f"FTMS ack missing result code for '{_opcode_label(request_opcode)}'."
                _logger.warning(msg)
                raise FTMSControlAckTimeoutError(msg)
            if result_code != _RESULT_SUCCESS:
                msg = (
                    f"FTMS command '{_opcode_label(request_opcode)}' failed with "
                    f"'{_result_label(result_code)}'."
                )
                _logger.error(msg)
                raise FTMSControlAckError(msg, result_code=result_code)
            return FTMSControlAck(
                request_opcode=request_opcode,
                result_code=result_code,
                parameters=pending.result_parameters,
            )
        finally:
            with self._pending_lock:
                if self._pending_ack is pending:
                    self._pending_ack = None


class WorkoutEngineFTMSBridge:
    """Applies FTMS trainer commands in response to workout engine snapshots."""

    def __init__(
        self,
        control: FTMSControl,
        *,
        mode: ControlMode = ControlMode.ERG,
        alert_callback: Callable[[str], None] | None = None,
        opentrueup: OpenTrueUpController | None = None,
        opentrueup_status_callback: Callable[[OpenTrueUpStatus], None] | None = None,
        lead_time_seconds: int = 0,
        lead_time_increasing_only: bool = False,
        kj_mode: bool = False,
        erg_jog_persistence_mode: JogPersistenceMode = DEFAULT_JOG_PERSISTENCE_MODE,
    ) -> None:
        self._control = control
        self._alert_callback = alert_callback
        self._opentrueup = opentrueup
        self._opentrueup_status_callback = opentrueup_status_callback
        self._lead_time_seconds = lead_time_seconds
        self._lead_time_increasing_only = lead_time_increasing_only
        self._kj_mode = kj_mode
        self._erg_jog_persistence_mode = erg_jog_persistence_mode
        self._last_state: EngineState | None = None
        self._last_interval_index: int | None = None
        self._lead_time_sent_for_interval: int | None = None
        self._current_erg_target_base_watts: int | None = None
        self._last_sent_erg_target_watts: int | None = None
        self._last_sent_resistance_level: float | None = None
        self._last_sent_simulation_grade: float | None = None
        self._last_sent_rolling_resistance: float | None = None
        self._last_simulation_send_elapsed: float | None = None
        self._simulation_unsupported: bool = False
        self._erg_jog_offset_watts: float = 0.0
        if mode is ControlMode.ERG:
            self._control.set_mode_erg()
        elif mode is ControlMode.SIMULATION:
            self._control.set_mode_simulation()
        else:
            self._control.set_mode_resistance()

    @property
    def mode(self) -> ControlMode:
        return self._control.mode

    def set_mode_erg(self) -> None:
        if self._control.mode is ControlMode.ERG:
            return
        self._control.set_mode_erg()
        self._forget_sent_setpoints()

    def set_mode_resistance(self) -> None:
        if self._control.mode is ControlMode.RESISTANCE:
            return
        self._control.set_mode_resistance()
        self._forget_sent_setpoints()

    def set_mode_simulation(self) -> None:
        if self._control.mode is ControlMode.SIMULATION:
            return
        self._control.set_mode_simulation()
        self._simulation_unsupported = False
        self._forget_sent_setpoints()

    def _forget_sent_setpoints(self) -> None:
        """Clear setpoint tracking so the next update re-sends the new mode's target."""
        self._last_state = None
        self._last_interval_index = None
        self._lead_time_sent_for_interval = None
        self._last_sent_erg_target_watts = None
        self._last_sent_resistance_level = None
        self._last_sent_simulation_grade = None
        self._last_simulation_send_elapsed = None

    def set_erg_jog_offset_watts(self, offset_watts: float) -> None:
        """Apply a manual ERG jog offset and immediately send the updated target."""
        self._erg_jog_offset_watts = offset_watts
        if self._current_erg_target_base_watts is not None:
            jogged = int(round(self._current_erg_target_base_watts + offset_watts))
            self._send_erg_target(self._apply_opentrueup_target(jogged), force=True)

    def set_erg_jog_persistence_mode(self, mode: JogPersistenceMode) -> None:
        """Control whether the manual ERG jog offset survives interval boundaries."""
        self._erg_jog_persistence_mode = mode

    def set_lead_time(self, seconds: int, *, increasing_only: bool) -> None:
        """Change how early the next interval's target is sent, from the next tick on."""
        self._lead_time_seconds = max(0, int(seconds))
        self._lead_time_increasing_only = bool(increasing_only)

    def set_kj_mode(self, enabled: bool) -> None:
        """Enable or disable kJ mode, which suppresses time-based lead-time commands."""
        self._kj_mode = bool(enabled)

    def set_opentrueup(self, opentrueup: OpenTrueUpController | None) -> None:
        """Swap the OpenTrueUp controller and re-send the current ERG target through it."""
        self._opentrueup = opentrueup
        if self._control.mode is not ControlMode.ERG or self._current_erg_target_base_watts is None:
            return
        jogged = int(round(self._current_erg_target_base_watts + self._erg_jog_offset_watts))
        try:
            self._send_erg_target(self._apply_opentrueup_target(jogged))
        except FTMSControlError:
            self._report_error("Error communicating with trainer")

    def apply_manual_erg_target(self, target_watts: int) -> None:
        """Apply a Free Ride ERG target while preserving any active jog offset."""
        base_target = int(target_watts)
        self._current_erg_target_base_watts = base_target
        jogged_target = int(round(base_target + self._erg_jog_offset_watts))
        self._send_erg_target(self._apply_opentrueup_target(jogged_target))

    def apply_manual_resistance_level(self, level: float) -> None:
        """Apply a manual resistance level now, outside interval-derived setpoints."""
        self._current_erg_target_base_watts = None
        try:
            self._send_resistance_level(level)
        except FTMSControlError:
            self._report_error("Error communicating with trainer")

    def apply_simulation_grade(
        self,
        snapshot: WorkoutEngineSnapshot,
        grade_percent: float,
        rolling_resistance: float = ROLLING_RESISTANCE_COEFFICIENT,
    ) -> None:
        """Simulate *grade_percent* while riding, and a flat road in any other state.

        *rolling_resistance* is the Crr of the surface being ridden. Once riding, a change
        goes out only when SIMULATION_GRADE_SEND_INTERVAL_SECONDS of ride time have passed
        since the last send; until then it is held and the latest grade is sent instead.
        """
        self._current_erg_target_base_watts = None
        riding = snapshot.state in _RIDING_STATES
        if riding and self._last_state in _RIDING_STATES and self._within_grade_send_interval(snapshot):
            return
        self._send_simulation_grade(
            grade_percent if riding else _FLAT_GRADE_PERCENT,
            rolling_resistance,
            sent_at_elapsed=snapshot.elapsed_seconds,
        )
        self._last_state = snapshot.state
        self._last_interval_index = snapshot.current_interval_index

    def send_next_grade_at_once(self) -> None:
        """Let the next grade change go out without waiting out the send interval, e.g. after a jog."""
        self._last_simulation_send_elapsed = None

    def _within_grade_send_interval(self, snapshot: WorkoutEngineSnapshot) -> bool:
        """True while too little ride time has passed since the last grade send to send another."""
        if self._last_simulation_send_elapsed is None:
            return False
        since_last_send = snapshot.elapsed_seconds - self._last_simulation_send_elapsed
        return 0.0 <= since_last_send < SIMULATION_GRADE_SEND_INTERVAL_SECONDS

    def on_engine_snapshot(
        self,
        snapshot: WorkoutEngineSnapshot,
        workout: Workout | None,
        *,
        manual_resistance_level: float | None = None,
    ) -> None:
        try:
            self._apply_snapshot(snapshot, workout, manual_resistance_level=manual_resistance_level)
        except FTMSControlError as exc:
            self._report_error("Error communicating with trainer")

    def on_power_sample(
        self,
        *,
        timestamp: datetime | float,
        trainer_power_watts: int | float | None,
        bike_power_watts: int | float | None,
    ) -> None:
        if self._opentrueup is None:
            return

        try:
            status = self._opentrueup.record_power_sample(
                timestamp=timestamp,
                trainer_power_watts=trainer_power_watts,
                bike_power_watts=bike_power_watts,
            )
            if self._opentrueup_status_callback is not None:
                self._opentrueup_status_callback(status)
            if not status.requires_erg_reapply:
                return
            if self._last_state != EngineState.RUNNING:
                return
            if self._control.mode is not ControlMode.ERG:
                return
            if self._current_erg_target_base_watts is None:
                return
            jogged_base = int(round(self._current_erg_target_base_watts + self._erg_jog_offset_watts))
            adjusted_target_watts = self._opentrueup.adjust_erg_target(
                jogged_base,
                apply_offset=True,
            )
            self._send_erg_target(adjusted_target_watts)
        except FTMSControlError as exc:
            self._report_error("Error communicating with trainer")

    def _apply_snapshot(
        self,
        snapshot: WorkoutEngineSnapshot,
        workout: Workout | None,
        *,
        manual_resistance_level: float | None = None,
    ) -> None:
        if workout is None:
            self._last_state = snapshot.state
            self._last_interval_index = snapshot.current_interval_index
            return

        inactive_states = {EngineState.PAUSED, EngineState.STOPPED, EngineState.FINISHED}
        if snapshot.state in inactive_states:
            if self._last_state not in inactive_states:
                self._apply_pause_setpoint()
            self._last_state = snapshot.state
            self._last_interval_index = snapshot.current_interval_index
            return

        if snapshot.state not in _RIDING_STATES:
            self._last_state = snapshot.state
            self._last_interval_index = snapshot.current_interval_index
            return

        # RAMP_IN is treated as riding so the interval setpoint is restored as
        # soon as the rider starts pedaling again, giving the trainer time to
        # reach the target before recording resumes.
        interval_changed = snapshot.current_interval_index != self._last_interval_index
        entered_riding = self._last_state not in _RIDING_STATES
        if interval_changed or entered_riding:
            self._lead_time_sent_for_interval = None
            self._apply_interval_setpoint(snapshot, workout, manual_resistance_level=manual_resistance_level)
        elif (
            snapshot.current_interval_index is not None
            and workout.intervals[snapshot.current_interval_index].is_ramp
        ):
            self._apply_ramp_update(snapshot, workout, manual_resistance_level=manual_resistance_level)
        elif self._should_apply_lead_time(snapshot, workout):
            self._apply_lead_time_setpoint(snapshot, workout, manual_resistance_level=manual_resistance_level)

        self._last_state = snapshot.state
        self._last_interval_index = snapshot.current_interval_index

    def _apply_pause_setpoint(self) -> None:
        if self._control.mode is ControlMode.ERG:
            self._send_erg_target(0, force=True)
            self._current_erg_target_base_watts = 0
        elif self._control.mode is ControlMode.SIMULATION:
            self._send_simulation_grade(
                _FLAT_GRADE_PERCENT,
                self._last_sent_rolling_resistance or ROLLING_RESISTANCE_COEFFICIENT,
            )
        else:
            self._send_resistance_level(0, force=True)

    def _apply_interval_setpoint(
        self,
        snapshot: WorkoutEngineSnapshot,
        workout: Workout,
        *,
        manual_resistance_level: float | None = None,
    ) -> None:
        interval_index = snapshot.current_interval_index
        if interval_index is None:
            return

        interval = workout.intervals[interval_index]
        elapsed_in_interval = snapshot.current_interval_elapsed_seconds or 0.0
        if self._control.mode is ControlMode.ERG:
            if not should_jog_persist_into_interval(self._erg_jog_persistence_mode, interval):
                self._erg_jog_offset_watts = 0.0
            target_watts = _resolve_interval_target_watts(interval, elapsed_in_interval)
            self._current_erg_target_base_watts = target_watts
            jogged_target = int(round(target_watts + self._erg_jog_offset_watts))
            adjusted_target_watts = self._apply_opentrueup_target(jogged_target)
            self._send_erg_target(adjusted_target_watts)
        else:
            self._current_erg_target_base_watts = None
            resistance_level = (
                manual_resistance_level
                if manual_resistance_level is not None
                else _resolve_interval_percent(interval, elapsed_in_interval)
            )
            self._send_resistance_level(resistance_level)

    def _apply_ramp_update(
        self,
        snapshot: WorkoutEngineSnapshot,
        workout: Workout,
        *,
        manual_resistance_level: float | None = None,
    ) -> None:
        """Update trainer target for the current tick of an active ramp interval, preserving any jog offset."""
        interval_index = snapshot.current_interval_index
        if interval_index is None:
            return
        interval = workout.intervals[interval_index]
        elapsed_in_interval = snapshot.current_interval_elapsed_seconds or 0.0
        if self._control.mode is ControlMode.ERG:
            target_watts = _resolve_interval_target_watts(interval, elapsed_in_interval)
            self._current_erg_target_base_watts = target_watts
            jogged = int(round(target_watts + self._erg_jog_offset_watts))
            self._send_erg_target(self._apply_opentrueup_target(jogged))
        else:
            self._current_erg_target_base_watts = None
            resistance_level = (
                manual_resistance_level
                if manual_resistance_level is not None
                else _resolve_interval_percent(interval, elapsed_in_interval)
            )
            self._send_resistance_level(resistance_level)

    def _should_apply_lead_time(
        self, snapshot: WorkoutEngineSnapshot, workout: Workout
    ) -> bool:
        if self._kj_mode or self._lead_time_seconds <= 0:
            return False
        idx = snapshot.current_interval_index
        if idx is None:
            return False
        if self._lead_time_sent_for_interval == idx:
            return False
        if snapshot.current_interval_remaining_seconds is None:
            return False
        if snapshot.current_interval_remaining_seconds > self._lead_time_seconds:
            return False
        if workout.intervals[idx].is_ramp:
            return False
        if idx + 1 >= len(workout.intervals):
            return False
        if self._lead_time_increasing_only and not self._is_increasing_transition(idx, snapshot, workout):
            return False
        return True

    def _is_increasing_transition(
        self, idx: int, snapshot: WorkoutEngineSnapshot, workout: Workout
    ) -> bool:
        """Return True if the next interval's starting target is higher than the current interval's ending target."""
        current = workout.intervals[idx]
        nxt = workout.intervals[idx + 1]
        if self._control.mode is ControlMode.ERG:
            current_end = _resolve_interval_target_watts(current, current.duration_seconds)
            next_start = _resolve_interval_target_watts(nxt, 0.0)
        else:
            current_end = _resolve_interval_percent(current, current.duration_seconds)
            next_start = _resolve_interval_percent(nxt, 0.0)
        return next_start > current_end

    def _apply_lead_time_setpoint(
        self,
        snapshot: WorkoutEngineSnapshot,
        workout: Workout,
        *,
        manual_resistance_level: float | None = None,
    ) -> None:
        next_index = snapshot.current_interval_index + 1  # type: ignore[operator]
        next_interval = workout.intervals[next_index]
        if self._control.mode is ControlMode.ERG:
            target_watts = _resolve_interval_target_watts(next_interval, 0.0)
            self._current_erg_target_base_watts = target_watts
            adjusted_target_watts = self._apply_opentrueup_target(target_watts)
            self._send_erg_target(adjusted_target_watts)
        else:
            self._current_erg_target_base_watts = None
            resistance_level = (
                manual_resistance_level
                if manual_resistance_level is not None
                else _resolve_interval_percent(next_interval, 0.0)
            )
            self._send_resistance_level(resistance_level)
        self._lead_time_sent_for_interval = snapshot.current_interval_index

    def _report_error(self, message: str) -> None:
        if self._alert_callback is not None:
            self._alert_callback(message)

    def _apply_opentrueup_target(self, base_target_watts: int) -> int:
        if self._opentrueup is None:
            return int(base_target_watts)
        return self._opentrueup.adjust_erg_target(base_target_watts, apply_offset=True)

    def _send_erg_target(self, watts: int, *, force: bool = False) -> None:
        target = int(watts)
        if not force and self._last_sent_erg_target_watts == target:
            return
        self._control.set_erg_target_watts(target)
        self._last_sent_erg_target_watts = target
        self._last_sent_resistance_level = None
        self._last_sent_simulation_grade = None
        if self._opentrueup is not None:
            self._opentrueup.note_applied_erg_target(target)

    def _send_resistance_level(self, level: float, *, force: bool = False) -> None:
        resistance = float(level)
        if not force and self._last_sent_resistance_level == resistance:
            return
        self._control.set_resistance_level(resistance)
        self._last_sent_resistance_level = resistance
        self._last_sent_erg_target_watts = None
        self._last_sent_simulation_grade = None

    def _send_simulation_grade(
        self,
        grade_percent: float,
        rolling_resistance: float,
        *,
        sent_at_elapsed: float | None = None,
    ) -> None:
        """Send a grade and surface, unless they are the ones last attempted.

        The grade is limited to the simulation range. A send that failed is still
        remembered, so it is retried only when the grade or surface changes rather than on
        every tick. A trainer that answers that it has no simulation support is not asked
        again until the mode is reselected. *sent_at_elapsed* is the ride time of a send,
        from which the send interval is measured.
        """
        if self._simulation_unsupported:
            return
        limited = max(
            -MAX_SIMULATION_GRADE_PERCENT, min(MAX_SIMULATION_GRADE_PERCENT, float(grade_percent))
        )
        steps = round(limited / SIMULATION_GRADE_STEP_PERCENT)
        same_grade = self._last_sent_simulation_grade is not None and steps == round(
            self._last_sent_simulation_grade / SIMULATION_GRADE_STEP_PERCENT
        )
        if same_grade and rolling_resistance == self._last_sent_rolling_resistance:
            return
        grade = steps * SIMULATION_GRADE_STEP_PERCENT
        self._last_sent_simulation_grade = grade
        self._last_simulation_send_elapsed = sent_at_elapsed
        self._last_sent_rolling_resistance = rolling_resistance
        self._last_sent_erg_target_watts = None
        self._last_sent_resistance_level = None
        try:
            self._control.set_simulation_parameters(grade, rolling_resistance=rolling_resistance)
        except FTMSControlAckError as exc:
            if exc.result_code == _RESULT_OP_CODE_NOT_SUPPORTED:
                self._simulation_unsupported = True
                self._report_error("Trainer does not support grade simulation")
            else:
                self._report_error("Error communicating with trainer")
        except FTMSControlError:
            self._report_error("Error communicating with trainer")


def should_jog_persist_into_interval(
    mode: JogPersistenceMode, interval: WorkoutInterval
) -> bool:
    """Return whether a manual ERG jog offset should survive into *interval* under *mode*.

    ALWAYS keeps it, NEVER clears it, and WORK_INTERVALS_ONLY keeps it only when
    *interval* is at or above :data:`WORK_INTERVAL_MIN_PERCENT_FTP`. For ramp
    intervals, the higher of the start/end intensity is used so a ramp up into
    work still counts as a work interval.
    """
    if mode is JogPersistenceMode.ALWAYS:
        return True
    if mode is JogPersistenceMode.NEVER:
        return False
    intensity = max(interval.start_percent_ftp, interval.end_percent_ftp)
    return intensity >= WORK_INTERVAL_MIN_PERCENT_FTP


def _resolve_interval_target_watts(interval: WorkoutInterval, elapsed_in_interval: float) -> int:
    target = _interpolate_interval(
        start_value=float(interval.start_target_watts),
        end_value=float(interval.end_target_watts),
        duration_seconds=interval.duration_seconds,
        elapsed_seconds=elapsed_in_interval,
    )
    return int(round(target))


def _resolve_interval_percent(interval: WorkoutInterval, elapsed_in_interval: float) -> float:
    percent = _interpolate_interval(
        start_value=interval.start_percent_ftp,
        end_value=interval.end_percent_ftp,
        duration_seconds=interval.duration_seconds,
        elapsed_seconds=elapsed_in_interval,
    )
    if percent < 0:
        return 0.0
    return round(percent, 1)


def _interpolate_interval(
    *,
    start_value: float,
    end_value: float,
    duration_seconds: int,
    elapsed_seconds: float,
) -> float:
    if duration_seconds <= 0:
        return end_value
    elapsed_clamped = min(max(float(elapsed_seconds), 0.0), float(duration_seconds))
    ratio = elapsed_clamped / float(duration_seconds)
    return start_value + (end_value - start_value) * ratio


def _parse_spin_down_target_speeds(parameters: bytes) -> SpinDownTargetSpeeds:
    """Parse Target Speed Low/High (two UINT16 LE, 0.01 km/h) from a spin-down response.

    The two values are sorted so the lower bound is always ``low_kmh``, guarding against
    vendor variance in field ordering.
    """
    if len(parameters) < 4:
        raise FTMSControlError("Spin down response missing target speed parameters.")
    first, second = struct.unpack_from("<HH", parameters)
    low_raw, high_raw = sorted((first, second))
    return SpinDownTargetSpeeds(low_kmh=low_raw / 100.0, high_kmh=high_raw / 100.0)


def _normalize_resistance(level_percent: float, range_: ResistanceLevelRange | None) -> int:
    """Map 0–100% onto the trainer's SINT16 resistance value (0.1 spec units).

    Falls back to raw 0–100 if range is unavailable or degenerate.
    """
    if range_ is None or range_.maximum <= range_.minimum:
        return int(round(level_percent))
    raw_float = (
        range_.minimum * 10
        + (level_percent / 100.0) * (range_.maximum - range_.minimum) * 10
    )
    return max(-32768, min(32767, int(round(raw_float))))


def _opcode_label(opcode: int) -> str:
    return _OPCODE_LABELS.get(opcode, f"opcode_{opcode}")


def _result_label(result_code: int) -> str:
    return _RESULT_LABELS.get(result_code, f"result_{result_code}")
