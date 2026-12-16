import math

# The most points one house point record may add or remove
MAX_RECORD_POINTS = 1000


def points_error(points):
    """Why these points can't be saved, or None. Infinite or NaN points break
    every house page (the JSON renderer can't write them)."""
    if not math.isfinite(points):
        return "Points must be a finite number"
    if abs(points) > MAX_RECORD_POINTS:
        return f"Points must be between -{MAX_RECORD_POINTS} and {MAX_RECORD_POINTS}"
    return None
