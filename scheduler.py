"""Window selection: find the cheapest (or priciest) contiguous periods to act in."""
from __future__ import annotations

import datetime
import logging
import math
from typing import Any, Dict, List, Optional

_LOGGER = logging.getLogger(__name__)


def contiguous_blocks(periods: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Split a time-sorted period list into runs with no gaps."""
    blocks: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    for period in sorted(periods, key=lambda item: item["start"]):
        if current and period["start"] != current[-1]["end"]:
            blocks.append(current)
            current = []
        current.append(period)
    if current:
        blocks.append(current)
    return blocks


def earliest_contiguous_periods(
    periods: List[Dict[str, Any]], size: int
) -> List[Dict[str, Any]]:
    """Return the first contiguous block large enough for the requested session."""
    if size <= 0:
        return []
    for block in contiguous_blocks(periods):
        if len(block) >= size:
            return block[:size]
    return []


def candidate_windows(periods: List[Dict[str, Any]], size: int) -> List[Dict[str, Any]]:
    """Every contiguous run of `size` periods, with its average price."""
    candidates: List[Dict[str, Any]] = []
    if size <= 0:
        return candidates
    for block in contiguous_blocks(periods):
        for index in range(len(block) - size + 1):
            chunk = block[index : index + size]
            candidates.append(
                {"value": sum(p["value"] for p in chunk) / size, "periods": chunk}
            )
    return candidates


def cheapest_window(
    periods: List[Dict[str, Any]],
    size: int,
    latest_start: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    candidates = candidate_windows(periods, size)
    if latest_start is not None:
        candidates = [
            item for item in candidates if item["periods"][0]["start"] <= latest_start
        ]
    return min(candidates, key=lambda item: item["value"]) if candidates else None


def priciest_window(periods: List[Dict[str, Any]], size: int) -> Optional[Dict[str, Any]]:
    candidates = candidate_windows(periods, size)
    return max(candidates, key=lambda item: item["value"]) if candidates else None


def _greedy_plan(
    periods: List[Dict[str, Any]],
    total_periods: int,
    window_count: int,
    min_window_periods: int,
    latest_start: Optional[datetime.datetime] = None,
) -> Optional[List[Dict[str, Any]]]:
    remaining = list(periods)
    selected: List[Dict[str, Any]] = []
    remaining_periods = total_periods
    remaining_windows = window_count

    while remaining_periods > 0 and remaining and remaining_windows > 0:
        size = math.ceil(remaining_periods / remaining_windows)
        size = min(max(size, min_window_periods), remaining_periods)

        best = cheapest_window(remaining, size, latest_start)
        while best is None and size > 1:
            size -= 1
            best = cheapest_window(remaining, size, latest_start)
        if best is None:
            return None

        selected.append(best)
        used = {(p["start"], p["end"]) for p in best["periods"]}
        remaining = [p for p in remaining if (p["start"], p["end"]) not in used]
        remaining_periods -= len(best["periods"])
        remaining_windows -= 1

    return selected if remaining_periods <= 0 else None


def _to_windows(plan: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    windows = [
        {
            "start": block["periods"][0]["start"],
            "stop": block["periods"][-1]["end"],
            "avg": block["value"],
            "period_count": len(block["periods"]),
        }
        for block in plan
    ]
    windows.sort(key=lambda item: item["start"])

    # Greedy selection can pick neighbouring blocks; present them as one session.
    merged: List[Dict[str, Any]] = []
    for window in windows:
        if merged and merged[-1]["stop"] == window["start"]:
            previous = merged[-1]
            total = previous["period_count"] + window["period_count"]
            previous["avg"] = (
                previous["avg"] * previous["period_count"]
                + window["avg"] * window["period_count"]
            ) / total
            previous["period_count"] = total
            previous["stop"] = window["stop"]
        else:
            merged.append(dict(window))
    return merged


def plan_windows(
    periods: List[Dict[str, Any]],
    total_periods: int,
    max_windows: int = 1,
    min_window_periods: int = 1,
    min_saving_ratio: float = 0.0,
    latest_start: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Cheapest plan, optionally requiring each session to start by a deadline."""
    empty = {"windows": [], "cost": None, "baseline_cost": None, "saving": None}
    if total_periods <= 0 or not periods:
        return empty

    max_windows = max(1, int(max_windows))
    min_window_periods = max(1, int(min_window_periods))

    baseline_cost: Optional[float] = None
    best_plan: Optional[List[Dict[str, Any]]] = None
    best_cost: Optional[float] = None

    for window_count in range(1, max_windows + 1):
        if window_count > 1 and window_count * min_window_periods > total_periods:
            break

        plan = _greedy_plan(
            periods, total_periods, window_count, min_window_periods, latest_start
        )
        if not plan:
            continue

        cost = sum(block["value"] * len(block["periods"]) for block in plan)
        if baseline_cost is None:
            baseline_cost = best_cost = cost
            best_plan = plan
            continue

        if cost < best_cost and cost <= baseline_cost * (1 - min_saving_ratio):
            best_cost = cost
            best_plan = plan

    if not best_plan:
        return empty

    windows = _to_windows(best_plan)
    return {
        "windows": windows,
        "cost": round(best_cost, 4),
        "baseline_cost": round(baseline_cost, 4),
        "saving": round((baseline_cost - best_cost) / baseline_cost, 4) if baseline_cost else 0.0,
    }


def weighted_average(windows: List[Dict[str, Any]]) -> Optional[float]:
    total = sum(window["period_count"] for window in windows)
    if total <= 0:
        return None
    return sum(window["avg"] * window["period_count"] for window in windows) / total


def plan_household_cost(
    periods: List[Dict[str, Any]],
    now: datetime.datetime,
    size: float,
    initial_kwh: float,
    reserve_kwh: float,
    target_kwh: float,
    power_kw: float,
    efficiency: float,
    cycle_cost: float,
    max_windows: int,
    min_minutes: float,
    warmup_minutes: float,
    min_saving_ratio: float,
    latest_start: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Approximate minimum cost over the published horizon using 0.5% SoC buckets."""
    # Each node contains cost, exact energy, predecessor and whether this period charges.
    initial = (0.0, initial_kwh, None, False)
    states = {(round(initial_kwh / size * 200), 0, 0.0): initial}
    progress_limit = max(min_minutes, warmup_minutes)

    def update(next_states, key, node):
        previous = next_states.get(key)
        if previous is None or node[0] < previous[0] - 1e-9:
            next_states[key] = node

    for period in periods:
        start = max(period["start"], now)
        minutes = (period["end"] - start).total_seconds() / 60
        if minutes <= 0:
            continue
        load = period["load_kwh"]
        solar = period["solar_kwh"]
        net_load = max(load - solar, 0.0)
        surplus = max(solar - load, 0.0)
        price = period["value"]
        next_states = {}

        for (_, count, elapsed), node in states.items():
            cost, energy = node[:2]
            can_stop = elapsed == 0 or elapsed >= min_minutes or energy >= target_kwh - 1e-9
            if can_stop:
                used = min(net_load, max(energy - reserve_kwh, 0.0))
                next_energy = min(size, energy - used + surplus)
                next_cost = cost + (net_load - used) * price + used * cycle_cost
                key = (round(next_energy / size * 200), count, 0.0)
                update(next_states, key, (next_cost, next_energy, node, False))

            continuing = elapsed > 0
            if energy >= target_kwh - 1e-9:
                continue
            if not continuing and (
                count >= max_windows
                or (latest_start is not None and start > latest_start)
            ):
                continue
            next_count = count if continuing else count + 1
            charge_minutes = max(minutes - max(warmup_minutes - elapsed, 0.0), 0.0)
            solar_energy = min(surplus, max(size - energy, 0.0))
            grid_energy = min(
                power_kw * charge_minutes / 60,
                max(target_kwh - energy - solar_energy, 0.0),
            )
            next_energy = energy + solar_energy + grid_energy
            next_cost = cost + (net_load + grid_energy / efficiency) * price
            next_elapsed = round(min(elapsed + minutes, progress_limit), 6)
            key = (round(next_energy / size * 200), next_count, next_elapsed)
            update(next_states, key, (next_cost, next_energy, node, True))
        states = next_states

    best_by_count = {}
    for (_, count, elapsed), node in states.items():
        if elapsed and elapsed < min_minutes and node[1] < target_kwh - 1e-9:
            continue
        best = best_by_count.get(count)
        if best is None or node[0] < best[0]:
            best_by_count[count] = node

    baseline = best_by_count[0]
    best = baseline
    one_window = best_by_count.get(1)
    if one_window is not None and one_window[0] < best[0] - 1e-9:
        best = one_window
    for count, candidate in best_by_count.items():
        if count <= 1 or one_window is None:
            continue
        saving = one_window[0] - candidate[0]
        if candidate[0] < best[0] - 1e-9 and saving >= abs(one_window[0]) * min_saving_ratio:
            best = candidate

    selected = []
    node = best
    while node[2] is not None:
        selected.append(node[3])
        node = node[2]
    selected.reverse()
    windows = []
    for period, charging in zip(periods, selected):
        if not charging:
            continue
        if windows and windows[-1]["stop"] == period["start"]:
            window = windows[-1]
            count = window["period_count"]
            window["avg"] = (window["avg"] * count + period["value"]) / (count + 1)
            window["period_count"] += 1
            window["stop"] = period["end"]
        else:
            windows.append({
                "start": period["start"], "stop": period["end"],
                "avg": period["value"], "period_count": 1, "allow_extension": False,
            })
    return {"windows": windows, "cost": best[0], "no_charge_cost": baseline[0]}
