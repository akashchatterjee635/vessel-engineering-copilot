"""Deterministic validation for telemetry used by safety-sensitive workflows."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


DEFAULT_MAX_AGE_SECONDS = 120


def validate_telemetry(
    reading: dict[str, Any] | None,
    *,
    vessel_id: str,
    equipment_id: str,
    required_measurement: str,
    expected_unit: str,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
) -> tuple[bool, list[str]]:
    """Return whether a reading is admissible and the deterministic rejection reasons."""
    errors: list[str] = []
    if not isinstance(reading, dict):
        return False, ["missing reading"]

    if reading.get("vessel_id") != vessel_id:
        errors.append("unexpected vessel ID")
    if reading.get("equipment_id") != equipment_id:
        errors.append("unexpected equipment ID")
    if reading.get("sensor_fault") or reading.get("status") in {"fault", "invalid", "offline"}:
        errors.append("sensor reports a fault or invalid state")
    if reading.get("stuck_sensor") is True:
        errors.append("sensor diagnostic reports a stuck value")

    value = reading.get(required_measurement)
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        errors.append(f"{required_measurement} is missing or not finite")
    units = reading.get("units") if isinstance(reading.get("units"), dict) else {}
    if units.get(required_measurement) != expected_unit:
        errors.append(f"{required_measurement} unit is missing or invalid")

    raw_timestamp = reading.get("timestamp")
    try:
        timestamp = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds()
        if age < -5:
            errors.append("reading timestamp is in the future")
        elif age > max_age_seconds:
            errors.append("reading is stale")
    except (TypeError, ValueError):
        errors.append("reading timestamp is missing or invalid")

    valid_ranges = reading.get("valid_ranges") if isinstance(reading.get("valid_ranges"), dict) else {}
    ranges = valid_ranges.get(required_measurement)
    if ranges and isinstance(value, (int, float)) and math.isfinite(value):
        low, high = ranges
        if value < low or value > high:
            errors.append(f"{required_measurement} is outside its declared sensor range")
    return not errors, errors
