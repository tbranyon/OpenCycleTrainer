from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from opencycletrainer.core.one_second_aggregator import OneSecondAggregator
from opencycletrainer.core.recorder import COURSE_SAMPLE_FIELDS, RecorderSample, RecorderSummary
from opencycletrainer.core.workout_metrics import compute_workout_metrics
from opencycletrainer.core.workout_engine import WorkoutEngineSnapshot
from opencycletrainer.core.workout_model import Workout
from opencycletrainer.storage.paths import get_workout_data_root, get_workout_png_dir
from opencycletrainer.storage.settings import AppSettings

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SensorSnapshot:
    """Live sensor readings bundled for a single recorder sync call."""

    last_power_watts: int | None
    last_bike_power_watts: int | None
    last_hr_bpm: int | None
    last_cadence_rpm: float | None
    last_speed_mps: float | None
    dfa_alpha1: float | None = None
    dfa_quality: str | None = None
    # Distance ridden, estimated outside a course; the fields after it are None without a course.
    distance_m: float | None = None
    altitude_m: float | None = None
    grade_percent: float | None = None
    latitude_deg: float | None = None
    longitude_deg: float | None = None
    lap_number: int | None = None


class RecorderIntegration:
    """Owns the workout recorder lifecycle, kJ tracking, and Strava upload queue."""

    def __init__(
        self,
        recorder: object,
        screen: object,
        settings: AppSettings,
        utc_now: Callable[[], datetime],
        strava_upload_fn: Callable[[Path, str | None], None] | None,
        alert_signal: Callable[[str, str], None],
        mode_state: object,
        intervals_icu_upload_fn: Callable[[Path, str | None], None] | None = None,
        monotonic_now: Callable[[], float] | None = None,
    ) -> None:
        self._recorder = recorder
        self._screen = screen
        self._settings = settings
        self._utc_now = utc_now
        self._monotonic_now = monotonic_now if monotonic_now is not None else monotonic
        self._strava_upload_fn = strava_upload_fn
        self._intervals_icu_upload_fn = intervals_icu_upload_fn
        self._alert_signal = alert_signal
        self._mode_state = mode_state

        self._recorder_active = False
        self._recorder_started = False
        self._pending_finalize = False
        self._total_kj = 0.0
        self._last_energy_tick_monotonic: float | None = None
        self._upload_executor: ThreadPoolExecutor | None = None
        self._save_executor: ThreadPoolExecutor | None = None
        self._pending_metrics: object | None = None
        self._workout: Workout | None = None
        self._aggregator = OneSecondAggregator()
        # Session anchor: every sample timestamp is derived from these two
        # values plus elapsed monotonic time, making the recorded stream
        # immune to wall-clock steps (NTP corrections, sleep/resume) mid-session.
        self._session_start_utc: datetime | None = None
        self._session_start_monotonic: float | None = None

        self._configure_recorder_data_dir()

    @property
    def recorder_active(self) -> bool:
        """True while a recording session is open and accepting samples."""
        return self._recorder_active

    @property
    def total_kj(self) -> float:
        """Accumulated target-based kilojoules for the current session."""
        return self._total_kj

    def start(self, workout: Workout, utc_now: datetime, now_monotonic: float | None = None) -> None:
        """Start a new recording session for *workout*.

        When *now_monotonic* is supplied it anchors the session: subsequent
        sample timestamps are derived from elapsed monotonic time rather than
        the live wall clock, so an NTP correction or sleep/resume clock step
        mid-session cannot corrupt recorded timing. Omitting it preserves the
        prior behaviour of stamping samples straight from the wall clock.
        """
        if workout is None or self._recorder_started:
            return
        self._recorder.start(
            workout_name=workout.name,
            started_at_utc=utc_now,
        )
        self._workout = workout
        self._recorder_active = True
        self._recorder_started = True
        self._total_kj = 0.0
        self._last_energy_tick_monotonic = None
        self._session_start_utc = utc_now
        self._session_start_monotonic = now_monotonic
        self._aggregator.reset()
        self._aggregator.set_recording_active(True)

    def prepare_summary(self) -> object | None:
        """Stop accepting samples and compute summary metrics without writing files.

        Returns a namespace with normalized_power, kj, avg_hr, or None if no
        recording was active. After this call, either commit() or discard() must
        be called to finish the session.
        """
        if not self._recorder_started:
            return None
        self._recorder_started = False
        self._recorder_active = False
        self._pending_finalize = True
        flush_sample = self._aggregator.flush()
        self._aggregator.reset()
        if flush_sample is not None:
            try:
                self._recorder.record_sample(flush_sample)
            except RuntimeError as exc:
                _logger.warning("Recorder record_sample (flush) failed: %s", exc)
        get_samples = getattr(self._recorder, "get_recorded_samples", None)
        if callable(get_samples):
            samples = get_samples()
            metrics = compute_workout_metrics(samples, ftp_watts=0)
            self._pending_metrics = metrics
            return SimpleNamespace(
                normalized_power=metrics.normalized_power,
                kj=metrics.kj,
                avg_hr=metrics.avg_hr,
            )
        return None

    def commit(self, activity_name: str | None = None, *, wait: bool = False) -> None:
        """Save the ride and trigger uploads. Call after prepare_summary().

        The session is ended here, but the slow FIT encode (seconds for a long ride) runs
        on a background thread, followed by the uploads, so the UI stays responsive. Pass
        *wait* to block until the files are written (used when the app is closing).
        """
        if not self._pending_finalize:
            return
        self._pending_finalize = False
        finished_at_utc = self._anchored_timestamp(self._monotonic_now())
        metrics, self._pending_metrics = self._pending_metrics, None
        finish = getattr(self._recorder, "finish", None)
        if not callable(finish):
            self._commit_synchronously(finished_at_utc, activity_name)
            return
        try:
            finished = finish(finished_at_utc=finished_at_utc, activity_name=activity_name, metrics=metrics)
        except RuntimeError as exc:
            _logger.warning("Recorder finish failed: %s", exc)
            self._workout = None
            return
        # Drawing the chart has to happen on the UI thread, before it is cleared.
        self._export_chart_image(finished.fit_file_path, activity_name)
        future = self._ensure_save_executor().submit(self._write_and_upload, finished, activity_name)
        self._workout = None
        if wait:
            future.result()

    def _commit_synchronously(self, finished_at_utc: datetime, activity_name: str | None) -> None:
        """Save through a recorder that only offers a blocking ``stop()``."""
        try:
            summary = self._recorder.stop(finished_at_utc=finished_at_utc, activity_name=activity_name)
        except RuntimeError as exc:
            _logger.warning("Recorder stop failed: %s", exc)
            self._workout = None
            return
        self._screen.show_alert(
            f"Workout saved: {summary.fit_file_path.name}",
            alert_type="success",
        )
        self._export_chart_image(summary.fit_file_path, activity_name)
        self._enqueue_uploads(summary.fit_file_path, activity_name)
        self._workout = None

    def _write_and_upload(self, finished: object, activity_name: str | None) -> None:
        """Background job: write the ride's files, report the result, then upload."""
        try:
            summary = finished.write()
        except Exception:
            _logger.exception("Saving the workout failed")
            kept_in = getattr(finished, "samples_file_path", None)
            detail = f" Your ride data is kept in {kept_in}." if kept_in is not None else ""
            self._alert_signal(f"Couldn't save the workout file.{detail}", "error")
            return
        self._alert_signal(f"Workout saved: {summary.fit_file_path.name}", "success")
        self._enqueue_uploads(summary.fit_file_path, activity_name)

    def _export_chart_image(self, fit_file_path: Path, activity_name: str | None) -> None:
        """Save the ride's chart beside its other files; a failure never blocks the save."""
        title = activity_name or getattr(self._workout, "name", None)
        try:
            data_root = get_workout_data_root(self._settings.workout_data_dir)
            self._screen.export_chart_image(
                get_workout_png_dir(data_root) / f"{fit_file_path.stem}.png", title,
            )
        except Exception:
            _logger.exception("Saving the workout chart image failed")

    def _enqueue_uploads(self, fit_file_path: Path, activity_name: str | None) -> None:
        if self._settings.strava_auto_sync_enabled and self._strava_upload_fn is not None:
            self._enqueue_strava_upload(fit_file_path, activity_name)
        if (
            self._settings.intervals_icu_auto_sync_enabled
            and self._intervals_icu_upload_fn is not None
        ):
            self._enqueue_intervals_icu_upload(fit_file_path, activity_name)

    def _ensure_save_executor(self) -> ThreadPoolExecutor:
        if self._save_executor is None:
            self._save_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workout-save")
        return self._save_executor

    def discard(self) -> None:
        """Abandon the current workout without writing any files."""
        if not self._pending_finalize:
            return
        self._pending_finalize = False
        self._pending_metrics = None
        discard_fn = getattr(self._recorder, "discard", None)
        if callable(discard_fn):
            try:
                discard_fn()
            except Exception as exc:
                _logger.warning("Recorder discard failed: %s", exc)
        self._workout = None

    def finalize(self, workout: Workout, *, wait: bool = False) -> object | None:  # noqa: ARG002
        """Stop recording, save the file, and trigger any post-workout uploads.

        Convenience method that calls prepare_summary() then commit(). Used by
        shutdown() and any path that must save without showing a dialog.
        Returns an object with normalized_power, kj, avg_hr, or None.
        """
        pending = self.prepare_summary()
        if pending is None:
            return None
        self.commit(wait=wait)
        return pending

    def sync(
        self,
        snapshot: WorkoutEngineSnapshot,
        now_monotonic: float | None,
        sensor_snapshot: SensorSnapshot,
    ) -> None:
        """Feed one raw sensor snapshot through the 1-second aggregator into the recorder.

        Raw samples are accumulated per UTC second; the recorder only receives completed
        1-second bins, making FIT records deterministic and independent of tick jitter.
        kJ is updated on every call when *now_monotonic* is provided.
        """
        try:
            self._recorder.set_recording_active(snapshot.recording_active)
        except RuntimeError as exc:
            _logger.warning(
                "Recorder set_recording_active failed, halting recording: %s", exc
            )
            self._recorder_active = False
            return

        # Keep the aggregator in sync with the engine's pause/resume state.
        self._aggregator.set_recording_active(snapshot.recording_active)

        if now_monotonic is not None:
            self.update_total_kj(snapshot, now_monotonic)

        target_watts = self._mode_state.resolve_target_watts(snapshot, self._workout)
        active_mode = self._mode_state.active_control_mode(snapshot, self._workout)
        erg_setpoint = target_watts if active_mode == "ERG" else None

        raw_sample = RecorderSample(
            timestamp_utc=self._anchored_timestamp(now_monotonic),
            target_power_watts=target_watts,
            # Power is fed exclusively through ingest_power() at notification
            # time; carrying it here too would double-count it (see Task A).
            trainer_power_watts=None,
            bike_power_watts=None,
            heart_rate_bpm=sensor_snapshot.last_hr_bpm,
            cadence_rpm=sensor_snapshot.last_cadence_rpm,
            speed_mps=sensor_snapshot.last_speed_mps,
            mode=active_mode,
            erg_setpoint_watts=erg_setpoint,
            total_kj=round(self._total_kj, 3),
            dfa_alpha1=sensor_snapshot.dfa_alpha1,
            dfa_quality=sensor_snapshot.dfa_quality,
            **{name: getattr(sensor_snapshot, name) for name in COURSE_SAMPLE_FIELDS},
        )

        completed = self._aggregator.feed(raw_sample)
        for s in completed:
            try:
                self._recorder.record_sample(s)
            except (RuntimeError, ValueError) as exc:
                _logger.warning("Recorder record_sample failed, halting recording: %s", exc)
                self._recorder_active = False
                return

    def ingest_power(
        self,
        now_monotonic: float,
        trainer_watts: int | None = None,
        bike_watts: int | None = None,
    ) -> None:
        """Feed one power reading into the aggregator at BLE-notification time.

        Unlike sync(), which samples held power on the poll tick, this enters
        power the moment it was actually measured so time-weighted averaging
        reflects real reading lifetimes rather than poll timing. Any samples
        completed by crossing a UTC second are forwarded to the recorder
        immediately, using the same error handling as sync().
        """
        ts = self._anchored_timestamp(now_monotonic)
        completed = self._aggregator.add_power(ts, trainer_watts, bike_watts)
        for s in completed:
            try:
                self._recorder.record_sample(s)
            except (RuntimeError, ValueError) as exc:
                _logger.warning("Recorder record_sample failed, halting recording: %s", exc)
                self._recorder_active = False
                return

    def update_total_kj(self, snapshot: WorkoutEngineSnapshot, now_monotonic: float) -> None:
        """Integrate target watts over the elapsed tick to accumulate kJ."""
        last_tick = self._last_energy_tick_monotonic
        self._last_energy_tick_monotonic = float(now_monotonic)
        if last_tick is None:
            return
        delta_seconds = float(now_monotonic) - float(last_tick)
        if delta_seconds <= 0:
            return
        if not snapshot.recording_active:
            return
        target_watts = self._mode_state.resolve_target_watts(snapshot, self._workout)
        if target_watts is None or target_watts <= 0:
            return
        self._total_kj += (float(target_watts) * delta_seconds) / 1000.0

    def configure_data_dir(self, settings: AppSettings) -> None:
        """Apply updated settings and push the new data directory to the recorder."""
        self._settings = settings
        self._configure_recorder_data_dir()

    def shutdown(self) -> None:
        """Finalize any in-progress recording and shut down the upload thread pool."""
        if self._recorder_started:
            self.finalize(self._workout, wait=True)
        elif self._pending_finalize:
            self.commit(wait=True)
        if self._save_executor is not None:
            # Rides finished just before closing must reach disk before the app exits.
            self._save_executor.shutdown(wait=True)
            self._save_executor = None
        if self._upload_executor is not None:
            self._upload_executor.shutdown(wait=False)

    # ── Private ───────────────────────────────────────────────────────────────

    def _anchored_timestamp(self, now_monotonic: float | None) -> datetime:
        """Return the current sample timestamp, anchored to elapsed monotonic time.

        Once a session anchor exists every timestamp comes from the monotonic
        clock -- reading it now when *now_monotonic* was not supplied -- so the
        sample stream never mixes clock domains: a wall-clock stamp that had
        drifted ahead of the anchored stream (NTP step, suspend/resume) would
        open a future bin and silently reject real readings until the stream
        caught up.  Falls back to the injected wall clock only when no anchor
        was established (start() called without a monotonic anchor).
        """
        if self._session_start_monotonic is None:
            return self._utc_now()
        if now_monotonic is None:
            now_monotonic = self._monotonic_now()
        elapsed_seconds = now_monotonic - self._session_start_monotonic
        return self._session_start_utc + timedelta(seconds=elapsed_seconds)

    def _configure_recorder_data_dir(self) -> None:
        set_data_dir = getattr(self._recorder, "set_data_dir", None)
        if not callable(set_data_dir):
            return
        data_root = get_workout_data_root(self._settings.workout_data_dir)
        try:
            set_data_dir(data_root)
        except RuntimeError:
            # Recorder is active; new setting takes effect next session.
            return

    def _ensure_upload_executor(self) -> ThreadPoolExecutor:
        if self._upload_executor is None:
            self._upload_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="ride_upload",
            )
        return self._upload_executor

    def _enqueue_upload(
        self,
        upload_fn: Callable[[Path, str | None], None],
        fit_path: Path,
        activity_name: str | None,
        *,
        success_msg: str,
        duplicate_msg: str,
        failure_msg: str,
        duplicate_exc_type: type[Exception],
        service_label: str,
    ) -> None:
        executor = self._ensure_upload_executor()
        fut: Future[None] = executor.submit(upload_fn, fit_path, activity_name)

        def _done(future: object) -> None:
            from concurrent.futures import Future as _Future  # noqa: PLC0415

            if not isinstance(future, _Future):
                return
            exc = future.exception()
            if exc is None:
                self._alert_signal(success_msg, "success")
            elif isinstance(exc, duplicate_exc_type):
                self._alert_signal(duplicate_msg, "info")
            else:
                _logger.warning("%s upload failed: %s", service_label, exc)
                self._alert_signal(failure_msg, "error")

        fut.add_done_callback(_done)

    def _enqueue_strava_upload(self, fit_path: Path, activity_name: str | None = None) -> None:
        from opencycletrainer.integrations.strava.sync_service import DuplicateUploadError  # noqa: PLC0415

        self._enqueue_upload(
            self._strava_upload_fn,
            fit_path,
            activity_name,
            success_msg="Ride synced to Strava",
            duplicate_msg="Ride already synced to Strava",
            failure_msg="Strava sync failed (ride kept locally)",
            duplicate_exc_type=DuplicateUploadError,
            service_label="Strava",
        )

    def _enqueue_intervals_icu_upload(self, fit_path: Path, activity_name: str | None = None) -> None:
        from opencycletrainer.integrations.intervalsicu.sync_service import DuplicateUploadError  # noqa: PLC0415

        self._enqueue_upload(
            self._intervals_icu_upload_fn,
            fit_path,
            activity_name,
            success_msg="Ride synced to intervals.icu",
            duplicate_msg="Ride already synced to intervals.icu",
            failure_msg="intervals.icu sync failed (ride kept locally)",
            duplicate_exc_type=DuplicateUploadError,
            service_label="intervals.icu",
        )
