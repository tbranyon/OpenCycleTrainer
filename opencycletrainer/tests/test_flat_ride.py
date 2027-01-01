from __future__ import annotations

import pytest

from opencycletrainer.core.course_model import Course, CoursePoint
from opencycletrainer.core.course_ride import CourseRide
from opencycletrainer.core.flat_ride import FlatRide

MASS_KG = 84.0
STEP_SECONDS = 0.25
LONG_COURSE_M = 100_000.0


def _ride(ride: FlatRide | CourseRide, seconds: float, power_watts: float | None) -> None:
    for _ in range(int(seconds / STEP_SECONDS)):
        ride.advance(STEP_SECONDS, power_watts)


@pytest.mark.parametrize("power_watts", [100.0, 200.0, 300.0])
def test_flat_ride_falls_slightly_short_of_a_perfectly_flat_course(power_watts):
    course = Course(
        name="Flat",
        points=(CoursePoint(distance_m=0.0, elevation_m=50.0), CoursePoint(distance_m=LONG_COURSE_M, elevation_m=50.0)),
    )
    on_course = CourseRide(course, total_mass_kg=MASS_KG)
    estimated = FlatRide(total_mass_kg=MASS_KG)

    _ride(on_course, 1800.0, power_watts)
    _ride(estimated, 1800.0, power_watts)

    assert 0.90 * on_course.distance_m < estimated.distance_m < 0.98 * on_course.distance_m


def test_flat_ride_speed_matches_the_distance_it_covers():
    ride = FlatRide(total_mass_kg=MASS_KG)
    _ride(ride, 600.0, 200.0)
    distance_before = ride.distance_m

    _ride(ride, 10.0, 200.0)

    assert ride.distance_m - distance_before == pytest.approx(ride.speed_mps * 10.0, rel=0.01)


def test_flat_ride_without_power_goes_nowhere():
    ride = FlatRide(total_mass_kg=MASS_KG)

    _ride(ride, 60.0, None)

    assert ride.distance_m == 0.0
