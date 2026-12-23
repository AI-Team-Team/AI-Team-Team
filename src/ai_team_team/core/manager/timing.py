"""Monotonic deadlines and wall times bounded by committed evidence."""

from typing import Any


async def wait_until(clock: Any, deadline: float) -> None:
    """Calculate the relative delay when the timer actually starts running."""
    await clock.sleep(max(0.0, deadline - clock.monotonic()))


def causal_wall_time(clock: Any, *predecessors: float | None) -> float:
    """Record a wall time no earlier than the facts it depends on."""
    times = [clock.wall_time()]
    times.extend(value for value in predecessors if value is not None)
    return max(times)
