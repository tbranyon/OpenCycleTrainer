from __future__ import annotations

import json
import logging
import queue
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

from opencycletrainer.core.fit_exporter import FitExportSample, FitExporter
from opencycletrainer.core.workout_metrics import WorkoutMetrics, compute_workout_metrics
from opencycletrainer.storage.filenames import build_activity_filename
from opencycletrainer.storage.paths import (
    ensure_dir,
    get_workout_data_root,
    get_workout_fit_dir,
    get_workout_json_dir,
    get_workout_png_dir,
)


@dataclass(frozen=True)
class RecorderSample:
    timestamp_utc: datetime
    target_power_watts: int | None = None
    trainer_power_watts: int | None = None
    bike_power_watts: int | None = None
    heart_rate_bpm: int | None = None
    cadence_rpm: float | None = None
    speed_mps: float | None = None
    mode: str | None = None
    erg_setpoint_watts: int | None = None
    total_kj: float | None = None
    dfa_alpha1: float | None = None
    dfa_quality: str | None = None
    # Distance ridden, estimated outside a course; the fields after it are None without a course.
    distance_m: float | None = None
    altitude_m: float | None = None
    grade_percent: float | None = None
    latitude_deg: float | None = None
    longitude_deg: float | None = None
    lap_number: int | None = None


COURSE_SAMPLE_FIELDS = (
    "distance_m", "altitude_m", "grade_percent", "latitude_deg", "longitude_deg", "lap_number",
)
"""Names of the RecorderSample fields that describe where the rider is: distance, then course position."""


def to_fit_export_sample(sample: RecorderSample) -> FitExportSample:
    """Convert a recorded sample for FIT export: bike power is preferred over trainer power."""
    return FitExportSample(
        timestamp_utc=sample.timestamp_utc,
        power_watts=(
            sample.bike_power_watts
            if sample.bike_power_watts is not None
            else sample.trainer_power_watts
        ),
        heart_rate_bpm=sample.heart_rate_bpm,
        cadence_rpm=sample.cadence_rpm,
        speed_mps=sample.speed_mps,
        dfa_alpha1=getattr(sample, "dfa_alpha1", None),
        **{name: getattr(sample, name, None) for name in COURSE_SAMPLE_FIELDS},
    )


@dataclass(frozen=True)
class RecorderSession:
    workout_name: str
    started_at_utc: datetime
    fit_file_path: Path
    samples_file_path: Path
    summary_file_path: Path


@dataclass(frozen=True)
class RecorderSummary:
    workout_name: str
    start_time_utc: datetime
    duration_seconds: int
    avg_power_watts: float | None
    normalized_power: int | None
    kj: float
    avg_hr: int | None
    sample_count: int
    fit_file_path: Path
    samples_file_path: Path
    summary_file_path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "workout_name": self.workout_name,
            "start_time_utc": _isoformat_utc(self.start_time_utc),
            "duration_seconds": self.duration_seconds,
            "avg_power_watts": self.avg_power_watts,
            "normalized_power": self.normalized_power,
            "kj": round(self.kj, 3),
            "avg_hr": self.avg_hr,
            "sample_count": self.sample_count,
        }


class FinishedRecording:
    """An ended recording whose files have not been written yet.

    Holds its own copy of everything ``write()`` needs, so it is safe to write from a
    worker thread while the recorder starts the next session.
    """

    def __init__(
        self,
        *,
        session: RecorderSession,
        finished_at_utc: datetime,
        activity_name: str | None,
        samples: list[RecorderSample],
        avg_power_watts: float | None,
        metrics: WorkoutMetrics | None,
        fit_exporter: FitExporter,
    ) -> None:
        self._session = session
        self._finished_at_utc = finished_at_utc
        self._workout_name = activity_name or session.workout_name
        self._samples = list(samples)
        self._avg_power_watts = avg_power_watts
        self._metrics = metrics
        self._fit_exporter = fit_exporter

    @property
    def fit_file_path(self) -> Path:
        return self._session.fit_file_path

    @property
    def samples_file_path(self) -> Path:
        return self._session.samples_file_path

    @property
    def summary_file_path(self) -> Path:
        return self._session.summary_file_path

    def write(self) -> RecorderSummary:
        """Encode the FIT file and write the JSON summary; returns the summary.

        A FIT export failure is logged and the summary is still written, since the raw
        samples file already holds the ride.
        """
        session = self._session
        metrics = self._metrics or compute_workout_metrics(self._samples, ftp_watts=0)
        fit_samples = [to_fit_export_sample(sample) for sample in self._samples]
        try:
            self._fit_exporter.export_activity(
                workout_name=self._workout_name,
                started_at_utc=session.started_at_utc,
                finished_at_utc=self._finished_at_utc,
                fit_file_path=session.fit_file_path,
                samples=fit_samples,
            )
        except Exception:
            _logger.exception(
                "FIT export failed; workout data preserved in %s",
                session.samples_file_path,
            )
        else:
            size_kb = session.fit_file_path.stat().st_size / 1024
            _logger.info("FIT file written: %s (%.1f KB)", session.fit_file_path, size_kb)

        summary = RecorderSummary(
            workout_name=self._workout_name,
            start_time_utc=session.started_at_utc,
            duration_seconds=int((self._finished_at_utc - session.started_at_utc).total_seconds()),
            avg_power_watts=self._avg_power_watts,
            normalized_power=metrics.normalized_power,
            kj=metrics.kj,
            avg_hr=metrics.avg_hr,
            sample_count=len(self._samples),
            fit_file_path=session.fit_file_path,
            samples_file_path=session.samples_file_path,
            summary_file_path=session.summary_file_path,
        )
        session.summary_file_path.write_text(
            json.dumps(summary.to_dict(), indent=2),
            encoding="utf-8",
        )
        return summary


class WorkoutRecorder:
    """Records workout samples at 1 Hz and writes buffered sample data in the background."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        flush_batch_size: int = 10,
        fit_exporter: FitExporter | None = None,
    ) -> None:
        if flush_batch_size <= 0:
            raise ValueError("flush_batch_size must be greater than zero.")

        self._data_root = get_workout_data_root(data_dir)
        self._flush_batch_size = flush_batch_size
        self._fit_exporter = fit_exporter if fit_exporter is not None else FitExporter()

        self._session: RecorderSession | None = None
        self._recording_enabled = False
        self._recorded_samples: list[RecorderSample] = []
        self._pending_rows: list[dict[str, Any]] = []
        self._last_recorded_timestamp_utc: datetime | None = None
        # High-water mark of every timestamp ever accepted this session. Unlike
        # _last_recorded_timestamp_utc, set_recording_active(True) does not reset
        # this, so a resume cannot re-emit a UTC second already recorded pre-pause.
        self._max_recorded_timestamp_utc: datetime | None = None
        self._effective_power_sum = 0.0
        self._effective_power_count = 0

        self._write_queue: queue.SimpleQueue[list[dict[str, Any]] | None] | None = None
        self._writer_thread: threading.Thread | None = None

    @property
    def is_recording(self) -> bool:
        return self._session is not None

    @property
    def recording_enabled(self) -> bool:
        return self._session is not None and self._recording_enabled

    @property
    def session(self) -> RecorderSession | None:
        return self._session

    def set_data_dir(self, data_dir: Path) -> None:
        if self._session is not None:
            raise RuntimeError("Cannot update recorder data directory while active.")
        self._data_root = data_dir

    def get_recorded_samples(self) -> list[RecorderSample]:
        return list(self._recorded_samples)

    def start(self, workout_name: str, started_at_utc: datetime | None = None) -> RecorderSession:
        if self._session is not None:
            raise RuntimeError("Recorder is already active.")

        start_time_utc = _normalize_utc(started_at_utc or datetime.now(timezone.utc))
        fit_dir = get_workout_fit_dir(self._data_root)
        json_dir = get_workout_json_dir(self._data_root)
        get_workout_png_dir(self._data_root)

        fit_filename = build_activity_filename(workout_name, start_time_utc, "fit")
        fit_file_path = fit_dir / fit_filename
        samples_file_path = json_dir / Path(fit_filename).with_suffix(".samples.jsonl")
        summary_file_path = json_dir / Path(fit_filename).with_suffix(".json")

        self._session = RecorderSession(
            workout_name=workout_name,
            started_at_utc=start_time_utc,
            fit_file_path=fit_file_path,
            samples_file_path=samples_file_path,
            summary_file_path=summary_file_path,
        )
        self._recorded_samples = []
        self._recording_enabled = True
        self._pending_rows = []
        self._last_recorded_timestamp_utc = None
        self._max_recorded_timestamp_utc = None
        self._effective_power_sum = 0.0
        self._effective_power_count = 0

        self._write_queue = queue.SimpleQueue()
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="WorkoutRecorderWriter",
            daemon=True,
        )
        self._writer_thread.start()
        return self._session

    def record_sample(self, sample: RecorderSample) -> bool:
        if self._session is None:
            raise RuntimeError("Recorder is not active.")
        if not self._recording_enabled:
            return False

        normalized_timestamp = _normalize_utc(sample.timestamp_utc)
        if (
            self._max_recorded_timestamp_utc is not None
            and normalized_timestamp <= self._max_recorded_timestamp_utc
        ):
            # set_recording_active(True) resets _last_recorded_timestamp_utc so a
            # resume can accept its first sample immediately; this high-water mark
            # persists across that reset and rejects an already-emitted UTC second.
            return False

        last_timestamp = self._last_recorded_timestamp_utc
        if last_timestamp is not None:
            delta_seconds = (normalized_timestamp - last_timestamp).total_seconds()
            if delta_seconds < 0:
                raise ValueError("Sample timestamps must be monotonic.")
            if delta_seconds < 1:
                return False

        normalized_sample = replace(sample, timestamp_utc=normalized_timestamp)
        self._recorded_samples.append(normalized_sample)
        self._last_recorded_timestamp_utc = normalized_timestamp
        self._max_recorded_timestamp_utc = normalized_timestamp

        effective_power = normalized_sample.bike_power_watts
        if effective_power is None:
            effective_power = normalized_sample.trainer_power_watts
        if effective_power is not None:
            self._effective_power_sum += float(effective_power)
            self._effective_power_count += 1

        self._pending_rows.append(self._sample_to_row(normalized_sample))
        if len(self._pending_rows) >= self._flush_batch_size:
            self._flush_pending_rows()
        return True

    def stop(self, finished_at_utc: datetime | None = None, activity_name: str | None = None) -> RecorderSummary:
        """End the session and write its FIT and summary files before returning."""
        return self.finish(finished_at_utc=finished_at_utc, activity_name=activity_name).write()

    def finish(
        self,
        finished_at_utc: datetime | None = None,
        activity_name: str | None = None,
        metrics: WorkoutMetrics | None = None,
    ) -> FinishedRecording:
        """End the session without writing files yet; call ``write()`` on the result.

        This part is quick (it only drains the samples writer), so it can run on the UI
        thread; the slow FIT encode in ``write()`` can then run elsewhere. The recorder is
        free to start a new session as soon as this returns. Pass *metrics* when they were
        already computed for the summary screen, to avoid computing them twice.
        """
        session = self._session
        if session is None:
            raise RuntimeError("Recorder is not active.")

        finish_time_utc = _normalize_utc(finished_at_utc or datetime.now(timezone.utc))
        if finish_time_utc < session.started_at_utc:
            raise ValueError("finish timestamp cannot be before start timestamp.")

        self._flush_pending_rows()
        if self._write_queue is not None:
            self._write_queue.put(None)
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=5)
            if self._writer_thread.is_alive():
                raise RuntimeError("Timed out waiting for recorder writer thread.")

        avg_power_watts: float | None = None
        if self._effective_power_count > 0:
            avg_power_watts = round(self._effective_power_sum / self._effective_power_count, 2)

        finished = FinishedRecording(
            session=session,
            finished_at_utc=finish_time_utc,
            activity_name=activity_name,
            samples=self._recorded_samples,
            avg_power_watts=avg_power_watts,
            metrics=metrics,
            fit_exporter=self._fit_exporter,
        )

        self._session = None
        self._recording_enabled = False
        self._write_queue = None
        self._writer_thread = None
        self._pending_rows = []
        self._last_recorded_timestamp_utc = None
        self._max_recorded_timestamp_utc = None
        return finished

    def discard(self) -> None:
        """Abort the current session without saving any files."""
        session = self._session
        if session is None:
            return
        self._flush_pending_rows()
        if self._write_queue is not None:
            self._write_queue.put(None)
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=5)
        try:
            if session.samples_file_path.exists():
                session.samples_file_path.unlink()
        except OSError:
            pass
        self._session = None
        self._recording_enabled = False
        self._write_queue = None
        self._writer_thread = None
        self._pending_rows = []
        self._recorded_samples = []
        self._last_recorded_timestamp_utc = None
        self._max_recorded_timestamp_utc = None
        self._effective_power_sum = 0.0
        self._effective_power_count = 0

    def set_recording_active(self, active: bool) -> None:
        if self._session is None:
            raise RuntimeError("Recorder is not active.")
        active_bool = bool(active)
        if self._recording_enabled == active_bool:
            return
        self._recording_enabled = active_bool
        if active_bool:
            # Allow immediate sample acceptance after pause/ramp-in transitions.
            self._last_recorded_timestamp_utc = None

    def _flush_pending_rows(self) -> None:
        if not self._pending_rows:
            return
        if self._write_queue is None:
            raise RuntimeError("Recorder writer queue is not initialized.")
        batch = list(self._pending_rows)
        self._pending_rows = []
        self._write_queue.put(batch)

    def _writer_loop(self) -> None:
        session = self._session
        write_queue = self._write_queue
        if session is None or write_queue is None:
            return

        ensure_dir(session.samples_file_path.parent)
        with session.samples_file_path.open("w", encoding="utf-8") as handle:
            while True:
                batch = write_queue.get()
                if batch is None:
                    break
                for row in batch:
                    handle.write(json.dumps(row, separators=(",", ":")))
                    handle.write("\n")
                handle.flush()

    @staticmethod
    def _sample_to_row(sample: RecorderSample) -> dict[str, Any]:
        return {
            "timestamp_utc": _isoformat_utc(sample.timestamp_utc),
            "target_power_watts": sample.target_power_watts,
            "trainer_power_watts": sample.trainer_power_watts,
            "bike_power_watts": sample.bike_power_watts,
            "heart_rate_bpm": sample.heart_rate_bpm,
            "cadence_rpm": sample.cadence_rpm,
            "speed_mps": sample.speed_mps,
            "mode": sample.mode,
            "erg_setpoint_watts": sample.erg_setpoint_watts,
            "total_kj": sample.total_kj,
            "dfa_alpha1": sample.dfa_alpha1,
            "dfa_quality": sample.dfa_quality,
            **{name: getattr(sample, name) for name in COURSE_SAMPLE_FIELDS},
        }


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware.")
    return value.astimezone(timezone.utc)


def _isoformat_utc(value: datetime) -> str:
    return _normalize_utc(value).isoformat().replace("+00:00", "Z")
