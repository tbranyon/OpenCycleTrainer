from __future__ import annotations

from .bike_physics import ROLLING_RESISTANCE_COEFFICIENT
from .course_model import Course
from .virtual_ride import VirtualRide


class CourseRide(VirtualRide):
    """Tracks a rider's virtual progress along a course, driven by their power output."""

    def __init__(
        self,
        course: Course,
        *,
        total_mass_kg: float,
        rolling_resistance: float = ROLLING_RESISTANCE_COEFFICIENT,
    ) -> None:
        super().__init__(total_mass_kg=total_mass_kg, rolling_resistance=rolling_resistance)
        self._course = course

    @property
    def course(self) -> Course:
        return self._course

    @property
    def remaining_m(self) -> float:
        return self._course.total_distance_m - self._distance_m

    @property
    def finished(self) -> bool:
        return self._distance_m >= self._course.total_distance_m

    @property
    def grade_percent(self) -> float:
        """Grade of the road under the rider."""
        return self._course.grade_percent_at(self._distance_m)

    @property
    def elevation_m(self) -> float:
        return self._course.elevation_at(self._distance_m)

    @property
    def position(self) -> tuple[float, float] | None:
        """The rider's (latitude, longitude), or None if the course has no coordinates."""
        return self._course.position_at(self._distance_m)

    def advance(self, dt_seconds: float, power_watts: float | None) -> None:
        """Ride for *dt_seconds* at *power_watts*; no-op once the course is finished."""
        if self.finished:
            return
        super().advance(dt_seconds, power_watts)
        self._distance_m = min(self._distance_m, self._course.total_distance_m)
