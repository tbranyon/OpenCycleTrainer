from __future__ import annotations

from .bike_physics import ROLLING_RESISTANCE_COEFFICIENT, advance_speed

MAX_ADVANCE_SECONDS = 5.0
"""Longest time one advance() may cover, so a stalled clock cannot jump the rider ahead."""


class VirtualRide:
    """Turns a rider's power output into speed and distance on a road; base for each kind of road."""

    def __init__(
        self,
        *,
        total_mass_kg: float,
        rolling_resistance: float = ROLLING_RESISTANCE_COEFFICIENT,
    ) -> None:
        self._total_mass_kg = float(total_mass_kg)
        self._rolling_resistance = float(rolling_resistance)
        self._distance_m = 0.0
        self._speed_mps = 0.0

    @property
    def distance_m(self) -> float:
        return self._distance_m

    @property
    def speed_mps(self) -> float:
        return self._speed_mps

    @property
    def grade_percent(self) -> float:
        """Grade of the road under the rider."""
        raise NotImplementedError

    def set_total_mass_kg(self, total_mass_kg: float) -> None:
        """Change the rider + bike mass used from the next advance on."""
        self._total_mass_kg = float(total_mass_kg)

    def set_rolling_resistance(self, rolling_resistance: float) -> None:
        """Change the road's Crr used from the next advance on."""
        self._rolling_resistance = float(rolling_resistance)

    def advance(self, dt_seconds: float, power_watts: float | None) -> None:
        """Ride for *dt_seconds* at *power_watts*."""
        dt = min(max(0.0, float(dt_seconds)), MAX_ADVANCE_SECONDS)
        previous_speed = self._speed_mps
        self._speed_mps = advance_speed(
            previous_speed,
            power_watts or 0.0,
            self.grade_percent,
            self._total_mass_kg,
            dt,
            rolling_resistance=self._rolling_resistance,
        )
        self._distance_m += (previous_speed + self._speed_mps) / 2.0 * dt

    def halt(self) -> None:
        """Bring the bike to a stop where it is, e.g. when the ride is paused."""
        self._speed_mps = 0.0

    def reset(self) -> None:
        """Return to the start of the road, stationary."""
        self._distance_m = 0.0
        self._speed_mps = 0.0
