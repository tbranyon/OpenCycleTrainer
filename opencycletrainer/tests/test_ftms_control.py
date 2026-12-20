from __future__ import annotations

from concurrent.futures import Future
import struct

import pytest

from opencycletrainer.core.bike_physics import ROLLING_RESISTANCE_COEFFICIENT
from opencycletrainer.core.control.ftms_control import (
    ControlMode,
    FTMSControl,
    FTMSControlAckError,
    FTMSControlAckTimeoutError,
    FTMSControlError,
    MAX_SIMULATION_GRADE_PERCENT,
    SIMULATION_GRADE_SEND_INTERVAL_SECONDS,
    WorkoutEngineFTMSBridge,
    _normalize_resistance,
)
from opencycletrainer.core.workout_engine import WorkoutEngine
from opencycletrainer.core.workout_model import Workout, WorkoutInterval
from opencycletrainer.devices.decoders.ftms import (
    FTMSFeatures,
    FTMSCapabilities,
    FitnessMachineStatus,
    ResistanceLevelRange,
    SpinDownStatus,
    SupportedPowerRange,
    decode_ftms_fitness_machine_features,
    decode_ftms_supported_power_range,
    decode_fitness_machine_status,
    decode_resistance_level_range,
)


class _FakeFTMSTransport:
    def __init__(
        self,
        *,
        auto_ack: bool = True,
        ack_result_code: int = 0x01,
        resistance_range: ResistanceLevelRange | None = None,
        ack_parameters: dict[int, bytes] | None = None,
    ) -> None:
        self.auto_ack = auto_ack
        self.ack_result_code = ack_result_code
        self.resistance_range = resistance_range
        self.ack_parameters = ack_parameters or {}
        self.writes: list[bytes] = []
        self._handler = lambda _: None
        self.range_read_count: int = 0

    def write_control_point(self, payload: bytes) -> Future[None]:
        self.writes.append(payload)
        future: Future[None] = Future()
        future.set_result(None)
        if self.auto_ack:
            parameters = self.ack_parameters.get(payload[0], b"")
            self._handler(bytes([0x80, payload[0], self.ack_result_code]) + parameters)
        return future

    def set_indication_handler(self, handler):
        self._handler = handler

    def read_resistance_level_range(self) -> ResistanceLevelRange | None:
        self.range_read_count += 1
        return self.resistance_range


class _StubControl:
    def __init__(
        self,
        *,
        mode: ControlMode = ControlMode.ERG,
        fail_on_apply: bool = False,
        simulation_error: FTMSControlError | None = None,
    ) -> None:
        self.mode = mode
        self.fail_on_apply = fail_on_apply
        self.simulation_error = simulation_error
        self.simulation_attempts = 0
        self.erg_targets: list[int] = []
        self.resistance_levels: list[float] = []
        self.simulation_grades: list[float] = []
        self.simulation_rolling_resistances: list[float] = []

    def set_mode_erg(self) -> None:
        self.mode = ControlMode.ERG

    def set_mode_resistance(self) -> None:
        self.mode = ControlMode.RESISTANCE

    def set_mode_simulation(self) -> None:
        self.mode = ControlMode.SIMULATION

    def set_simulation_parameters(
        self, grade_percent: float, *, rolling_resistance: float | None = None
    ) -> None:
        self.simulation_attempts += 1
        if self.simulation_error is not None:
            raise self.simulation_error
        if self.fail_on_apply:
            raise FTMSControlError("simulated trainer write failure")
        self.simulation_grades.append(grade_percent)
        self.simulation_rolling_resistances.append(rolling_resistance)

    def set_erg_target_watts(self, watts: int) -> None:
        if self.fail_on_apply:
            raise FTMSControlError("simulated trainer write failure")
        self.erg_targets.append(watts)

    def set_resistance_level(self, level: float) -> None:
        if self.fail_on_apply:
            raise FTMSControlError("simulated trainer write failure")
        self.resistance_levels.append(level)


def _build_workout() -> Workout:
    intervals = (
        WorkoutInterval(
            start_offset_seconds=0,
            duration_seconds=10,
            start_percent_ftp=50.0,
            end_percent_ftp=50.0,
            start_target_watts=150,
            end_target_watts=150,
        ),
        WorkoutInterval(
            start_offset_seconds=10,
            duration_seconds=20,
            start_percent_ftp=75.0,
            end_percent_ftp=75.0,
            start_target_watts=225,
            end_target_watts=225,
        ),
    )
    return Workout(name="Bridge Test", ftp_watts=300, intervals=intervals)


def test_ftms_control_encodes_erg_and_resistance_commands_and_waits_for_ack():
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    ack_erg = control.set_erg_target_watts(250)
    ack_res = control.set_resistance_level(42.3)

    assert ack_erg.result_label == "success"
    assert ack_res.result_label == "success"
    assert transport.writes == [
        b"\x00",
        b"\x05\xfa\x00",
        struct.pack("<Bh", 0x04, 42),  # opcode 0x04 + SINT16 LE 42 for 42.3 rounded
    ]


def test_ftms_control_raises_timeout_when_ack_is_missing():
    transport = _FakeFTMSTransport(auto_ack=False)
    control = FTMSControl(transport, ack_timeout_seconds=0.01, write_timeout_seconds=0.2)

    with pytest.raises(FTMSControlAckTimeoutError):
        control.set_erg_target_watts(200)


def test_ftms_control_raises_ack_error_for_non_success_result():
    transport = _FakeFTMSTransport(auto_ack=True, ack_result_code=0x04)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(FTMSControlAckError):
        control.set_erg_target_watts(200)


def test_ftms_control_start_spin_down_requests_control_and_parses_target_speeds():
    # target low 3000 (=30.00 km/h), high 3500 (=35.00 km/h), UINT16 LE each
    params = struct.pack("<HH", 3000, 3500)
    transport = _FakeFTMSTransport(ack_parameters={0x13: params})
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    speeds = control.start_spin_down()

    assert transport.writes[0] == b"\x00"               # request control first
    assert transport.writes[1] == bytes([0x13, 0x01])   # spin down start
    assert speeds.low_kmh == pytest.approx(30.0)
    assert speeds.high_kmh == pytest.approx(35.0)


def test_ftms_control_start_spin_down_normalizes_swapped_speed_order():
    params = struct.pack("<HH", 3500, 3000)  # high reported first
    transport = _FakeFTMSTransport(ack_parameters={0x13: params})
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    speeds = control.start_spin_down()

    assert speeds.low_kmh == pytest.approx(30.0)
    assert speeds.high_kmh == pytest.approx(35.0)


def test_ftms_control_start_spin_down_raises_without_target_speeds():
    transport = _FakeFTMSTransport()  # acks 0x13 success but with no parameters
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(FTMSControlError):
        control.start_spin_down()


def test_ftms_control_ignore_spin_down_writes_ignore_parameter():
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    control.ignore_spin_down()

    assert bytes([0x13, 0x02]) in transport.writes


def test_bridge_interval_changes_trigger_control_commands_via_engine_snapshot_updates():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control)
    workout = _build_workout()
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(10)

    assert stub_control.erg_targets == [150, 225]


def test_bridge_pause_sets_zero_for_current_mode():
    workout = _build_workout()

    erg_stub = _StubControl(mode=ControlMode.ERG)
    erg_bridge = WorkoutEngineFTMSBridge(erg_stub)
    erg_engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: erg_bridge.on_engine_snapshot(snapshot, workout),
    )
    erg_engine.load_workout(workout)
    erg_engine.start()
    erg_engine.pause()
    assert erg_stub.erg_targets[-1] == 0

    resistance_stub = _StubControl(mode=ControlMode.RESISTANCE)
    resistance_bridge = WorkoutEngineFTMSBridge(resistance_stub, mode=ControlMode.RESISTANCE)
    resistance_engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: resistance_bridge.on_engine_snapshot(snapshot, workout),
    )
    resistance_engine.load_workout(workout)
    resistance_engine.start()
    resistance_engine.pause()
    assert resistance_stub.resistance_levels[-1] == 0


def test_bridge_sends_next_interval_command_early_when_lead_time_is_set():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)
    workout = _build_workout()  # interval 0: 10s/150W, interval 1: 20s/225W
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()   # sends 150 for interval 0
    engine.tick(0)
    engine.tick(7)   # 3s remaining → lead-time fires, sends 225
    engine.tick(10)  # interval changes → would send 225 again, but deduplicated

    assert stub_control.erg_targets == [150, 225]


def test_bridge_sends_lead_time_command_only_once_per_interval():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)
    workout = _build_workout()
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(7)   # lead-time fires
    engine.tick(8)   # still within lead-time window, should NOT fire again

    assert stub_control.erg_targets == [150, 225]


def test_bridge_does_not_send_lead_time_for_ramp_intervals():
    intervals = (
        WorkoutInterval(
            start_offset_seconds=0,
            duration_seconds=10,
            start_percent_ftp=50.0,
            end_percent_ftp=75.0,  # ramp
            start_target_watts=150,
            end_target_watts=225,
        ),
        WorkoutInterval(
            start_offset_seconds=10,
            duration_seconds=20,
            start_percent_ftp=100.0,
            end_percent_ftp=100.0,
            start_target_watts=300,
            end_target_watts=300,
        ),
    )
    workout = Workout(name="Ramp Test", ftp_watts=300, intervals=intervals)
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(8)  # 2s remaining in ramp, within lead_time=3, but should NOT trigger

    assert 300 not in stub_control.erg_targets

    engine.tick(10)  # interval changes, now 300 is sent

    assert 300 in stub_control.erg_targets


def test_bridge_does_not_send_lead_time_for_last_interval():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)
    workout = _build_workout()  # last interval is interval 1
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(10)  # enters interval 1 (last interval)
    engine.tick(27)  # 3s remaining in last interval, no next interval

    # Only two commands: one per interval transition, no spurious lead-time command
    assert stub_control.erg_targets == [150, 225]


def _build_workout_decreasing() -> Workout:
    """225W → 150W workout for testing decreasing transitions."""
    intervals = (
        WorkoutInterval(
            start_offset_seconds=0,
            duration_seconds=10,
            start_percent_ftp=75.0,
            end_percent_ftp=75.0,
            start_target_watts=225,
            end_target_watts=225,
        ),
        WorkoutInterval(
            start_offset_seconds=10,
            duration_seconds=20,
            start_percent_ftp=50.0,
            end_percent_ftp=50.0,
            start_target_watts=150,
            end_target_watts=150,
        ),
    )
    return Workout(name="Decreasing Test", ftp_watts=300, intervals=intervals)


def test_bridge_lead_time_skips_decreasing_transition_when_increasing_only():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3, lead_time_increasing_only=True)
    workout = _build_workout_decreasing()  # 225W → 150W
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(7)   # 3s remaining, next is 150W (lower) — lead time should NOT fire
    engine.tick(10)  # interval transition fires normally

    assert stub_control.erg_targets == [225, 150]


def test_bridge_lead_time_fires_for_increasing_transition_when_increasing_only():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3, lead_time_increasing_only=True)
    workout = _build_workout()  # 150W → 225W
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(7)   # 3s remaining, next is 225W (higher) — lead time SHOULD fire

    assert stub_control.erg_targets == [150, 225]


def test_bridge_lead_time_applies_to_decreasing_transition_when_not_increasing_only():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3, lead_time_increasing_only=False)
    workout = _build_workout_decreasing()  # 225W → 150W
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(7)   # 3s remaining, next is 150W — lead time fires because increasing_only=False

    assert stub_control.erg_targets == [225, 150]


def test_bridge_updates_erg_target_continuously_during_ramp_interval():
    intervals = (
        WorkoutInterval(
            start_offset_seconds=0,
            duration_seconds=10,
            start_percent_ftp=50.0,
            end_percent_ftp=75.0,  # ramp: 150W → 225W
            start_target_watts=150,
            end_target_watts=225,
        ),
    )
    workout = Workout(name="Ramp Progress Test", ftp_watts=300, intervals=intervals)
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control)
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)  # elapsed=0 → 150W
    engine.tick(5)  # elapsed=5 → 188W (midpoint of 150→225)

    assert 150 in stub_control.erg_targets
    assert any(150 < t < 225 for t in stub_control.erg_targets), (
        f"Expected intermediate ramp target between 150 and 225, got: {stub_control.erg_targets}"
    )


def test_bridge_resistance_ramp_updates_continuously():
    intervals = (
        WorkoutInterval(
            start_offset_seconds=0,
            duration_seconds=10,
            start_percent_ftp=20.0,
            end_percent_ftp=80.0,  # ramp
            start_target_watts=60,
            end_target_watts=240,
        ),
    )
    workout = Workout(name="Resistance Ramp Test", ftp_watts=300, intervals=intervals)
    stub_control = _StubControl(mode=ControlMode.RESISTANCE)
    bridge = WorkoutEngineFTMSBridge(stub_control, mode=ControlMode.RESISTANCE)
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)  # elapsed=0 → 20% resistance
    engine.tick(5)  # elapsed=5 → 50% resistance (midpoint of 20→80)

    assert 20.0 in stub_control.resistance_levels
    assert any(20.0 < r < 80.0 for r in stub_control.resistance_levels), (
        f"Expected intermediate resistance between 20% and 80%, got: {stub_control.resistance_levels}"
    )


def test_bridge_reports_control_errors_to_alert_callback():
    alerts: list[str] = []
    failing_control = _StubControl(mode=ControlMode.ERG, fail_on_apply=True)
    bridge = WorkoutEngineFTMSBridge(failing_control, alert_callback=alerts.append)
    workout = _build_workout()
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()

    assert alerts
    assert "Error communicating with trainer" in alerts[0]


# --- ResistanceLevelRange decoder tests ---

def test_decode_resistance_level_range_parses_six_bytes():
    # min=0 (SINT16), max=100 spec units=10.0 (SINT16), inc=1 spec unit=0.1 (UINT16)
    payload = struct.pack("<hhH", 0, 100, 1)
    result = decode_resistance_level_range(payload)
    assert result == ResistanceLevelRange(minimum=0.0, maximum=10.0, minimum_increment=0.1)
    assert result.step_count == 100


def test_decode_resistance_level_range_small_step_count():
    payload = struct.pack("<hhH", 0, 10, 1)
    result = decode_resistance_level_range(payload)
    assert result.step_count == 10


def test_decode_resistance_level_range_raises_on_short_payload():
    with pytest.raises(ValueError, match="too short"):
        decode_resistance_level_range(bytes([0, 100, 0, 0, 0]))


# --- _normalize_resistance tests ---

def test_normalize_resistance_no_range_returns_rounded_level():
    assert _normalize_resistance(50.0, None) == 50
    assert _normalize_resistance(42.3, None) == 42


def test_normalize_resistance_with_range_maps_linearly():
    # range [0.0, 10.0] → 100 steps, level 50% → raw 50
    range_ = ResistanceLevelRange(minimum=0.0, maximum=10.0, minimum_increment=0.1)
    assert _normalize_resistance(0.0, range_) == 0
    assert _normalize_resistance(50.0, range_) == 50
    assert _normalize_resistance(100.0, range_) == 100


def test_normalize_resistance_clamps_to_sint16_bounds():
    range_ = ResistanceLevelRange(minimum=0.0, maximum=25.5, minimum_increment=0.1)
    assert _normalize_resistance(100.0, range_) == 255


def test_normalize_resistance_degenerate_range_falls_back():
    degenerate = ResistanceLevelRange(minimum=5.0, maximum=5.0, minimum_increment=0.1)
    assert _normalize_resistance(50.0, degenerate) == 50


# --- FTMSControl normalization integration tests ---

def test_ftms_control_normalizes_resistance_with_range():
    range_ = ResistanceLevelRange(minimum=0.0, maximum=10.0, minimum_increment=0.1)
    transport = _FakeFTMSTransport(resistance_range=range_)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    control.set_resistance_level(50.0)

    # opcode 0x04 + SINT16 LE 50
    assert transport.writes[-1] == struct.pack("<Bh", 0x04, 50)


def test_ftms_control_resistance_range_read_only_once():
    range_ = ResistanceLevelRange(minimum=0.0, maximum=10.0, minimum_increment=0.1)
    transport = _FakeFTMSTransport(resistance_range=range_)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    control.set_resistance_level(25.0)
    control.set_resistance_level(75.0)

    assert transport.range_read_count == 1


def test_ftms_control_resistance_fallback_without_range():
    transport = _FakeFTMSTransport(resistance_range=None)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    control.set_resistance_level(42.3)

    # opcode 0x04 + SINT16 LE 42 (fallback: round(level_percent))
    assert transport.writes[-1] == struct.pack("<Bh", 0x04, 42)


# --- FTMSFeatures decoder tests ---

def test_decode_ftms_fitness_machine_features_decodes_power_and_cadence():
    fitness = (1 << 14) | (1 << 1)  # Power Measurement + Cadence
    target = 1 << 3                  # Power Target Setting
    payload = fitness.to_bytes(4, "little") + target.to_bytes(4, "little")
    result = decode_ftms_fitness_machine_features(payload)
    assert "Power Measurement" in result.fitness_feature_names()
    assert "Cadence" in result.fitness_feature_names()
    assert "Power Target Setting" in result.target_setting_names()


def test_decode_ftms_fitness_machine_features_empty_returns_no_names():
    result = decode_ftms_fitness_machine_features(bytes(8))
    assert result.fitness_feature_names() == []
    assert result.target_setting_names() == []


def test_decode_ftms_fitness_machine_features_raises_on_short_payload():
    with pytest.raises(ValueError, match="too short"):
        decode_ftms_fitness_machine_features(bytes(4))


def test_ftms_features_all_feature_labels_contains_all_bits():
    fitness = (1 << 14) | (1 << 1)
    result = decode_ftms_fitness_machine_features(fitness.to_bytes(4, "little") + bytes(4))
    labels = result.all_feature_labels()
    supported = [name for name, supported in labels if supported]
    assert "Power Measurement" in supported
    assert "Cadence" in supported
    unsupported = [name for name, supported in labels if not supported]
    assert "Resistance Level" in unsupported


# --- Fitness Machine Status (0x2ADA) decoder tests ---

def test_decode_fitness_machine_status_decodes_spin_down_values():
    cases = {
        0x01: SpinDownStatus.REQUESTED,
        0x02: SpinDownStatus.SUCCESS,
        0x03: SpinDownStatus.ERROR,
        0x04: SpinDownStatus.STOP_PEDALING,
    }
    for value, expected in cases.items():
        result = decode_fitness_machine_status(bytes([0x14, value]))
        assert isinstance(result, FitnessMachineStatus)
        assert result.opcode == 0x14
        assert result.spin_down_status is expected


def test_decode_fitness_machine_status_ignores_non_spin_down_opcode():
    # 0x02 is some other Fitness Machine Status op code, not Spin Down Status.
    result = decode_fitness_machine_status(bytes([0x02, 0x01]))
    assert result.opcode == 0x02
    assert result.spin_down_status is None


def test_decode_fitness_machine_status_unknown_spin_down_value_is_none():
    result = decode_fitness_machine_status(bytes([0x14, 0x09]))
    assert result.opcode == 0x14
    assert result.spin_down_status is None


def test_decode_fitness_machine_status_raises_on_empty_payload():
    with pytest.raises(ValueError):
        decode_fitness_machine_status(b"")


def test_decode_fitness_machine_status_raises_on_missing_spin_down_value():
    with pytest.raises(ValueError):
        decode_fitness_machine_status(bytes([0x14]))


# --- SupportedPowerRange decoder tests ---

def test_decode_ftms_supported_power_range_parses_fields():
    payload = (
        (-10).to_bytes(2, "little", signed=True)
        + (2000).to_bytes(2, "little", signed=True)
        + (1).to_bytes(2, "little")
    )
    result = decode_ftms_supported_power_range(payload)
    assert result.minimum_watts == -10
    assert result.maximum_watts == 2000
    assert result.minimum_increment_watts == 1


def test_decode_ftms_supported_power_range_raises_on_short_payload():
    with pytest.raises(ValueError, match="too short"):
        decode_ftms_supported_power_range(bytes(5))


def test_bridge_restores_interval_target_on_ramp_in():
    """Ramp-in must re-apply the interval setpoint so the trainer spins up before recording resumes."""
    workout = _build_workout()
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control)
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.pause()
    assert stub_control.erg_targets[-1] == 0

    engine.resume()

    assert stub_control.erg_targets[-1] == 150


def test_bridge_restores_resistance_level_on_ramp_in():
    workout = _build_workout()
    stub_control = _StubControl(mode=ControlMode.RESISTANCE)
    bridge = WorkoutEngineFTMSBridge(stub_control, mode=ControlMode.RESISTANCE)
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )

    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.pause()
    assert stub_control.resistance_levels[-1] == 0

    engine.resume()

    assert stub_control.resistance_levels[-1] == 50.0


# ── Live settings updates (no bridge rebuild) ─────────────────────────────────


class _FakeOpenTrueUp:
    """Minimal OpenTrueUp stand-in that applies a fixed offset to ERG targets."""

    def __init__(self, offset_watts: int = 0) -> None:
        self.offset_watts = offset_watts
        self.power_samples: list[dict] = []

    def adjust_erg_target(self, base_target_watts: int, *, apply_offset: bool = True) -> int:
        return int(base_target_watts) + (self.offset_watts if apply_offset else 0)

    def note_applied_erg_target(self, target_watts: int) -> None:
        pass

    def record_power_sample(self, **kwargs):
        from types import SimpleNamespace

        self.power_samples.append(kwargs)
        return SimpleNamespace(requires_erg_reapply=False, last_computed_offset_watts=self.offset_watts)


def _drive_to_lead_time_window(bridge: WorkoutEngineFTMSBridge) -> None:
    """Start the two-interval workout and tick to 3 s before the 150 W -> 225 W change."""
    workout = _build_workout()
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )
    engine.load_workout(workout)
    engine.start()
    engine.tick(0)
    engine.tick(7)


def test_bridge_set_lead_time_enables_early_next_interval_command():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=0)

    bridge.set_lead_time(3, increasing_only=False)
    _drive_to_lead_time_window(bridge)

    assert stub_control.erg_targets == [150, 225]


def test_bridge_set_lead_time_zero_disables_early_command():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)

    bridge.set_lead_time(0, increasing_only=False)
    _drive_to_lead_time_window(bridge)

    assert stub_control.erg_targets == [150]


def test_bridge_set_kj_mode_suppresses_lead_time():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, lead_time_seconds=3)

    bridge.set_kj_mode(True)
    _drive_to_lead_time_window(bridge)

    assert stub_control.erg_targets == [150]


def test_bridge_set_opentrueup_reapplies_current_erg_target():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, opentrueup=_FakeOpenTrueUp(offset_watts=15))
    workout = _build_workout()
    engine = WorkoutEngine(
        on_snapshot_update=lambda snapshot: bridge.on_engine_snapshot(snapshot, workout),
    )
    engine.load_workout(workout)
    engine.start()
    engine.tick(0)

    bridge.set_opentrueup(None)

    assert stub_control.erg_targets == [165, 150]


def test_bridge_set_opentrueup_routes_power_samples_to_new_controller():
    stub_control = _StubControl(mode=ControlMode.ERG)
    bridge = WorkoutEngineFTMSBridge(stub_control, opentrueup=None)
    replacement = _FakeOpenTrueUp()

    bridge.set_opentrueup(replacement)
    bridge.on_power_sample(timestamp=1.0, trainer_power_watts=200, bike_power_watts=210)

    assert replacement.power_samples == [
        {"timestamp": 1.0, "trainer_power_watts": 200, "bike_power_watts": 210}
    ]


def test_manual_resistance_write_failure_is_reported_not_raised():
    stub_control = _StubControl(mode=ControlMode.RESISTANCE, fail_on_apply=True)
    alerts: list[str] = []
    bridge = WorkoutEngineFTMSBridge(stub_control, mode=ControlMode.RESISTANCE, alert_callback=alerts.append)

    bridge.apply_manual_resistance_level(43.0)

    assert alerts == ["Error communicating with trainer"]


# ── Indoor bike simulation (grade) ────────────────────────────────────────────


def test_ftms_control_encodes_simulation_parameters():
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    ack = control.set_simulation_parameters(
        4.56,
        wind_speed_mps=-1.5,
        rolling_resistance=0.004,
        wind_resistance_kg_per_m=0.51,
    )

    assert ack.result_label == "success"
    assert ack.request_label == "set_indoor_bike_simulation"
    # opcode, wind SINT16 (0.001 m/s), grade SINT16 (0.01 %), Crr UINT8 (0.0001), Cw UINT8 (0.01 kg/m)
    assert transport.writes == [b"\x00", struct.pack("<BhhBB", 0x11, -1500, 456, 40, 51)]


def test_ftms_control_encodes_negative_grade_with_default_coefficients():
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    control.set_simulation_parameters(-3.2)

    opcode, wind_raw, grade_raw, crr_raw, cw_raw = struct.unpack("<BhhBB", transport.writes[-1])
    assert (opcode, wind_raw, grade_raw) == (0x11, 0, -320)
    assert 0 < crr_raw <= 255
    assert 0 < cw_raw <= 255


@pytest.mark.parametrize("grade_percent", [400.0, -400.0])
def test_ftms_control_rejects_grade_outside_the_encodable_range(grade_percent):
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(ValueError):
        control.set_simulation_parameters(grade_percent)

    assert transport.writes == []


def test_ftms_control_rejects_coefficients_outside_the_encodable_range():
    transport = _FakeFTMSTransport()
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(ValueError):
        control.set_simulation_parameters(1.0, rolling_resistance=0.5)
    with pytest.raises(ValueError):
        control.set_simulation_parameters(1.0, wind_resistance_kg_per_m=-0.1)


def test_ftms_control_reports_trainer_rejecting_simulation():
    transport = _FakeFTMSTransport(ack_result_code=0x02)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(FTMSControlAckError):
        control.set_simulation_parameters(2.0)


def _riding_snapshot():
    engine = WorkoutEngine()
    engine.load_workout(_build_workout())
    engine.start()
    return engine, engine.tick(0.0)


def test_bridge_sends_grade_while_riding():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    _, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 4.5)

    assert bridge.mode is ControlMode.SIMULATION
    assert control.simulation_grades == [4.5]
    assert control.erg_targets == []
    assert control.resistance_levels == []


def test_bridge_does_not_resend_an_unchanged_grade():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    _, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 4.5)
    bridge.apply_simulation_grade(snapshot, 4.5)
    bridge.apply_simulation_grade(snapshot, 4.52)

    assert control.simulation_grades == [4.5]


def test_bridge_sends_grade_changes_at_tenth_of_a_percent_resolution():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    interval = SIMULATION_GRADE_SEND_INTERVAL_SECONDS

    bridge.apply_simulation_grade(snapshot, 4.5)
    bridge.apply_simulation_grade(engine.tick(interval), 4.68)
    bridge.apply_simulation_grade(engine.tick(2 * interval), -2.04)

    assert control.simulation_grades == pytest.approx([4.5, 4.7, -2.0])


def test_bridge_sends_mid_ride_grade_changes_at_most_once_per_interval():
    """Changes within the send interval are held, then the latest grade goes out."""
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    interval = SIMULATION_GRADE_SEND_INTERVAL_SECONDS
    bridge.apply_simulation_grade(snapshot, 2.0)

    bridge.apply_simulation_grade(engine.tick(0.25 * interval), 3.0)
    bridge.apply_simulation_grade(engine.tick(0.5 * interval), 4.0)
    bridge.apply_simulation_grade(engine.tick(0.99 * interval), 4.5)

    assert control.simulation_grades == [2.0]

    bridge.apply_simulation_grade(engine.tick(interval), 4.5)

    assert control.simulation_grades == [2.0, 4.5]


def test_bridge_can_be_told_to_send_the_next_grade_at_once():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    bridge.apply_simulation_grade(snapshot, 2.0)

    bridge.send_next_grade_at_once()
    bridge.apply_simulation_grade(engine.tick(0.25 * SIMULATION_GRADE_SEND_INTERVAL_SECONDS), 3.0)

    assert control.simulation_grades == [2.0, 3.0]


def test_bridge_limits_grade_to_the_supported_simulation_range():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 60.0)
    bridge.apply_simulation_grade(engine.tick(SIMULATION_GRADE_SEND_INTERVAL_SECONDS), -60.0)

    assert control.simulation_grades == [MAX_SIMULATION_GRADE_PERCENT, -MAX_SIMULATION_GRADE_PERCENT]


def test_bridge_flattens_the_road_while_paused_and_restores_grade_on_resume():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    bridge.apply_simulation_grade(snapshot, 6.0)

    bridge.apply_simulation_grade(engine.pause(), 6.0)
    bridge.apply_simulation_grade(engine.resume(), 6.0)

    assert control.simulation_grades == [6.0, 0.0, 6.0]


def test_bridge_keeps_the_road_flat_before_the_ride_starts():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine = WorkoutEngine()
    ready_snapshot = engine.load_workout(_build_workout())

    bridge.apply_simulation_grade(ready_snapshot, 8.0)

    assert control.simulation_grades == [0.0]


def test_switching_to_simulation_and_back_resends_each_modes_setpoint():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.ERG)
    workout = _build_workout()
    engine, snapshot = _riding_snapshot()
    bridge.on_engine_snapshot(snapshot, workout)

    bridge.set_mode_simulation()
    bridge.apply_simulation_grade(snapshot, 3.0)
    bridge.set_mode_erg()
    bridge.on_engine_snapshot(snapshot, workout)
    bridge.set_mode_simulation()
    bridge.apply_simulation_grade(snapshot, 3.0)

    assert control.erg_targets == [150, 150]
    assert control.simulation_grades == [3.0, 3.0]


def test_bridge_reports_simulation_failure_once_per_grade():
    alerts: list[str] = []
    control = _StubControl(fail_on_apply=True)
    bridge = WorkoutEngineFTMSBridge(
        control, mode=ControlMode.SIMULATION, alert_callback=alerts.append
    )
    engine, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 5.0)
    bridge.apply_simulation_grade(snapshot, 5.0)

    assert alerts == ["Error communicating with trainer"]

    bridge.apply_simulation_grade(engine.tick(SIMULATION_GRADE_SEND_INTERVAL_SECONDS), 6.0)

    assert len(alerts) == 2


_RESULT_OP_CODE_NOT_SUPPORTED = 0x02
_RESULT_INVALID_PARAMETER = 0x03


def test_ack_error_carries_the_trainers_result_code():
    transport = _FakeFTMSTransport(ack_result_code=_RESULT_INVALID_PARAMETER)
    control = FTMSControl(transport, ack_timeout_seconds=0.2, write_timeout_seconds=0.2)

    with pytest.raises(FTMSControlAckError) as raised:
        control.set_simulation_parameters(2.0)

    assert raised.value.result_code == _RESULT_INVALID_PARAMETER


def test_bridge_stops_asking_a_trainer_without_simulation_support():
    alerts: list[str] = []
    control = _StubControl(
        simulation_error=FTMSControlAckError(
            "not supported", result_code=_RESULT_OP_CODE_NOT_SUPPORTED
        )
    )
    bridge = WorkoutEngineFTMSBridge(
        control, mode=ControlMode.SIMULATION, alert_callback=alerts.append
    )
    _, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 5.0)
    bridge.apply_simulation_grade(snapshot, 6.0)
    bridge.apply_simulation_grade(snapshot, 7.0)

    assert alerts == ["Trainer does not support grade simulation"]
    assert control.simulation_attempts == 1


def test_bridge_asks_about_simulation_again_when_the_mode_is_reselected():
    alerts: list[str] = []
    control = _StubControl(
        simulation_error=FTMSControlAckError(
            "not supported", result_code=_RESULT_OP_CODE_NOT_SUPPORTED
        )
    )
    bridge = WorkoutEngineFTMSBridge(
        control, mode=ControlMode.SIMULATION, alert_callback=alerts.append
    )
    _, snapshot = _riding_snapshot()
    bridge.apply_simulation_grade(snapshot, 5.0)

    bridge.set_mode_resistance()
    bridge.set_mode_simulation()
    bridge.apply_simulation_grade(snapshot, 5.0)

    assert control.simulation_attempts == 2
    assert len(alerts) == 2


def test_bridge_keeps_trying_after_a_grade_the_trainer_rejects_as_out_of_range():
    alerts: list[str] = []
    control = _StubControl(
        simulation_error=FTMSControlAckError(
            "invalid parameter", result_code=_RESULT_INVALID_PARAMETER
        )
    )
    bridge = WorkoutEngineFTMSBridge(
        control, mode=ControlMode.SIMULATION, alert_callback=alerts.append
    )
    engine, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 24.0)
    control.simulation_error = None
    bridge.apply_simulation_grade(engine.tick(SIMULATION_GRADE_SEND_INTERVAL_SECONDS), 10.0)

    assert alerts == ["Error communicating with trainer"]
    assert control.simulation_grades == [10.0]


# ── Rolling resistance of the simulated road ─────────────────────────────────


def test_bridge_sends_the_roads_rolling_resistance_with_the_grade():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    _, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 4.5, rolling_resistance=0.012)

    assert control.simulation_grades == [4.5]
    assert control.simulation_rolling_resistances == [0.012]


def test_bridge_uses_the_default_rolling_resistance_when_none_is_given():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    _, snapshot = _riding_snapshot()

    bridge.apply_simulation_grade(snapshot, 4.5)

    assert control.simulation_rolling_resistances == [ROLLING_RESISTANCE_COEFFICIENT]


def test_bridge_resends_an_unchanged_grade_when_the_surface_changes():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    later = engine.tick(SIMULATION_GRADE_SEND_INTERVAL_SECONDS)

    bridge.apply_simulation_grade(snapshot, 4.5, rolling_resistance=0.004)
    bridge.apply_simulation_grade(later, 4.5, rolling_resistance=0.004)
    bridge.apply_simulation_grade(later, 4.5, rolling_resistance=0.012)

    assert control.simulation_grades == [4.5, 4.5]
    assert control.simulation_rolling_resistances == [0.004, 0.012]


def test_bridge_keeps_the_surface_while_the_road_is_flattened_for_a_pause():
    control = _StubControl()
    bridge = WorkoutEngineFTMSBridge(control, mode=ControlMode.SIMULATION)
    engine, snapshot = _riding_snapshot()
    bridge.apply_simulation_grade(snapshot, 6.0, rolling_resistance=0.012)

    bridge.apply_simulation_grade(engine.pause(), 6.0, rolling_resistance=0.012)

    assert control.simulation_grades == [6.0, 0.0]
    assert control.simulation_rolling_resistances == [0.012, 0.012]
