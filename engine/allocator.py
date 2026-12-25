"""Capacity-aware allocation for new pieces.

Policies:

- "round_robin" (default): rotate over online locations that still have
  assigned capacity left, above the reserve and the host safety margin.
- "fastest": pick the eligible location with the highest measured write
  speed. A location with no measured speed counts as 0. If no eligible
  location has a measured speed, fall back to round-robin.
"""

from .models import NotEnoughSpaceError


def choose_location(candidates, start_index, length, policy="round_robin"):
    """Pick a location for a new piece.

    candidates: list of dicts in stable order, each with keys
        "id", "online", "remaining_bytes", and "write_mbps" (may be None).
    start_index: index to try first (round-robin pointer).
    length: bytes needed.
    policy: "round_robin" or "fastest".

    Returns (index, location_id). Raises NotEnoughSpaceError if no
    location can hold the piece.
    """
    n = len(candidates)
    if n == 0:
        raise NotEnoughSpaceError("No storage locations are registered")

    eligible = [
        (idx, cand)
        for idx, cand in enumerate(candidates)
        if cand["online"] and cand["remaining_bytes"] >= length
    ]
    if policy == "fastest":
        measured = [
            (idx, cand)
            for idx, cand in eligible
            if cand.get("write_mbps") is not None
        ]
        if measured:
            # Highest write speed wins. Ties keep the earlier location.
            best_idx, _ = max(
                measured, key=lambda item: (item[1]["write_mbps"], -item[0])
            )
            return best_idx, candidates[best_idx]["id"]

    for step in range(n):
        idx = (start_index + step) % n
        if any(idx == e[0] for e in eligible):
            return idx, candidates[idx]["id"]
    raise NotEnoughSpaceError(
        f"No online location has {length} bytes of free assigned capacity"
    )
