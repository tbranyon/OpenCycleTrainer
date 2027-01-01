from __future__ import annotations

from .virtual_ride import VirtualRide

FLAT_ROAD_SPEED_FACTOR = 0.95
"""Share of the modelled flat-road speed credited to the rider.

Real "flat" roads roll a little, and at steady power the climbs cost more time than the
descents win back: about 1-6 % with this model on grades of up to 1-2 %. Set towards the
slow end of that, so that distance is under- rather than overestimated.
"""


class FlatRide(VirtualRide):
    """Estimates the distance of a ride without a course, as if ridden on a flat road."""

    @property
    def distance_m(self) -> float:
        return self._distance_m * FLAT_ROAD_SPEED_FACTOR

    @property
    def speed_mps(self) -> float:
        return self._speed_mps * FLAT_ROAD_SPEED_FACTOR

    @property
    def grade_percent(self) -> float:
        return 0.0
