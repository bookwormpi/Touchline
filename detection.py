"""Debounced occupancy detection for an 8x8 VL53L8CX grid."""

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class DetectionConfig:
    enter_mm: int = 1000
    exit_mm: int = 1200
    min_zones: int = 3
    max_distance_mm: int = 4000
    enter_seconds: float = 0.3
    exit_seconds: float = 0.5
    frame_timeout: float = 1.0

    def __post_init__(self):
        # Check to make sure everything is an int
        if any(
            type(value) is not int
            for value in (
                self.enter_mm,
                self.exit_mm,
                self.min_zones,
                self.max_distance_mm,
            )
        ):
            raise ValueError("Distances and zone counts must be integers")

        # Check to make sure configured distances are correct
        if not 0 < self.enter_mm < self.exit_mm < self.max_distance_mm:
            raise ValueError(
                "Detection distances must satisfy 0 < enter < exit < max distance"
            )

        # Check to make sure the min_zones is less than the total amount of zones we have but greater than 1
        if not 1 <= self.min_zones <= 64:
            raise ValueError("Require 1 <= min_zones <= 64")

        # Ensure debounce and timeout values are positive numbers
        if not all(
            type(value) in (int, float) and math.isfinite(value) and value > 0
            for value in (self.enter_seconds, self.exit_seconds, self.frame_timeout)
        ):
            raise ValueError("Debounce and timeout values must be positive")


def orient_grid(grid, rotation):
    """Return a rotated grid accroding to the rotation of the sensor."""
    # The sensor can be installed in different directions, so this function ensures we don't deal with that.
    if len(grid) != 8 or any(len(row) != 8 for row in grid):
        raise ValueError("Expected an 8x8 sensor grid")
    if type(rotation) is not int or rotation not in (0, 90, 180, 270):
        raise ValueError("Rotation must be 0, 90, 180 or 270 degrees")
    result = [list(row) for row in grid]
    for _ in range(rotation // 90):
        result = [list(row) for row in zip(*result[::-1])]
    return result


def active_readings(grid, dead_zones):
    """Return a grid of valid readings"""
    return [
        mm
        for y, row in enumerate(grid)
        for x, (mm, valid) in enumerate(row)
        if (y, x) not in dead_zones and valid and mm > 0
    ]


def occupancy_distance(mm, valid, max_distance_mm):
    """Return the distance to the observation, with invalid being treated as max_distance_mm."""
    return mm if valid and mm > 0 else max_distance_mm


def occupancy_readings(grid, dead_zones, max_distance_mm):
    """Return readings for squares not excluded in the dead zones."""
    return [
        occupancy_distance(mm, valid, max_distance_mm)
        for y, row in enumerate(grid)
        for x, (mm, valid) in enumerate(row)
        if (y, x) not in dead_zones
    ]


class OccupancyDetector:
    def __init__(self, config, rotation=0, dead_zones=frozenset()):
        self.config = config
        if type(rotation) is not int or rotation not in (0, 90, 180, 270):
            raise ValueError("Rotation must be 0, 90, 180 or 270 degrees")

        # Check to make sure dead zones are actually valid
        for zone in dead_zones:
            if (
                not isinstance(zone, tuple)
                or len(zone) != 2
                or any(type(value) is not int or not 0 <= value < 8 for value in zone)
            ):
                raise ValueError(
                    f"Invalid dead zone {zone!r}; use (row, column) from 0 to 7"
                )
        self.dead_zones = frozenset(dead_zones)

        # Check to make sure we have enough actual zones
        if 64 - len(self.dead_zones) < config.min_zones:
            raise ValueError("Dead zones leave fewer active zones than MIN_ZONES")

        self.rotation = rotation
        self.occupied = None
        self.candidate = None
        self.candidate_since = None
        self.last_frame = None
        self.fault = True

    def invalidate(self):
        """Invalidate a measurement, setting it to None."""
        self.last_frame = None
        self.fault = True
        self.occupied = None
        self._reset_candidate()

    def _reset_candidate(self):
        self.candidate = self.candidate_since = None

    def check_timeout(self, now):
        """Check whether a valid frame has been recieved in a while."""
        if self.last_frame is None or now - self.last_frame > self.config.frame_timeout:
            # A fault has happened, and we need to restart the sensor.
            self.fault = True
            self.occupied = None
            self._reset_candidate()
        return self.fault

    def update(self, grid, now):
        """Update the grid based on sensor data, udpating the time it was last done."""
        # Make sure the sensor hasn't disconnected.
        self.check_timeout(now)

        # Get the readings oriented correctly.
        oriented = orient_grid(grid, self.rotation)
        readings = occupancy_readings(
            oriented, self.dead_zones, self.config.max_distance_mm
        )

        # Set some flags
        self.last_frame = now
        self.fault = False

        # Count the grid measurements with values showing we've entered
        near = sum(mm <= self.config.enter_mm for mm in readings)

        # Count the grid measurements with values showing we've exited
        not_clear = sum(mm < self.config.exit_mm for mm in readings)

        # Check to see if we want the occupancy state to update
        # If the number of near is above the min_zones required, we've entered.
        if near >= self.config.min_zones:
            desired = True
        # If the number of exited zones is less than min zones, we don't update.
        elif not_clear < self.config.min_zones:
            desired = False
        # Otherwise, reset the candiate and don't update.
        else:
            self._reset_candidate()
            return None

        # If our desired occupancy update has been recieved, reset.
        if desired == self.occupied:
            self._reset_candidate()
            return None
        # If our candidate doesn't match the occupancy update, set them equal to each other.
        if desired != self.candidate:
            self.candidate = desired
            self.candidate_since = now
            return None

        # Debounce, to ensure we have the user solidly in the zone or out of it.
        delay = self.config.enter_seconds if desired else self.config.exit_seconds
        if now - self.candidate_since < delay:
            return None
        previous = self.occupied
        self.occupied = desired
        self._reset_candidate()
        if previous is None:
            return None
        return "arrived" if desired else "left"
