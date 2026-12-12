"""Focused planner tests with only Home Assistant adapters stubbed."""
import datetime as dt
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch


def load_modules():
    root = Path(__file__).resolve().parents[1]
    package = types.ModuleType("_charge_calculator_test")
    package.__path__ = [str(root)]
    dates = types.ModuleType("homeassistant.util.dt")
    dates.as_local = lambda value: value
    dates.utcnow = lambda: dt.datetime.now(dt.timezone.utc)
    dates.parse_datetime = dt.datetime.fromisoformat
    dates.as_timestamp = lambda value: value.timestamp()
    dates.utc_from_timestamp = lambda value: dt.datetime.fromtimestamp(value, dt.timezone.utc)
    modules = {"_charge_calculator_test": package}
    for name in (
        "homeassistant", "homeassistant.core", "homeassistant.helpers",
        "homeassistant.helpers.event", "homeassistant.helpers.storage",
        "homeassistant.helpers.dispatcher",
        "homeassistant.util",
    ):
        modules[name] = types.ModuleType(name)
    modules["homeassistant.core"].HomeAssistant = Mock
    modules["homeassistant.core"].callback = lambda func: func
    modules["homeassistant.helpers.event"].async_track_state_change_event = Mock()
    modules["homeassistant.helpers.storage"].Store = Mock()
    modules["homeassistant.helpers.dispatcher"].async_dispatcher_send = Mock()
    modules["homeassistant.util"].dt = dates
    modules["homeassistant.util.dt"] = dates
    with patch.dict(sys.modules, modules):
        return tuple(
            importlib.import_module(f"_charge_calculator_test.{name}")
            for name in ("scheduler", "prices", "strategies", "drain", "coordinator")
        )


scheduler, prices, strategies, drain, coordinator = load_modules()
START = dt.datetime(2026, 10, 15, 19, 30, tzinfo=dt.timezone.utc)


def periods(values, start=START):
    return [
        {
            "start": start + dt.timedelta(minutes=15 * index),
            "end": start + dt.timedelta(minutes=15 * (index + 1)),
            "value": value,
        }
        for index, value in enumerate(values)
    ]


class Context:
    def __init__(self, values, runway, max_sessions=1, charge_before_reserve=False):
        self.now = START
        self.horizon = prices.PriceHorizon(
            types.SimpleNamespace(attributes={"raw_today": periods(values)}), START
        )
        self.drain = types.SimpleNamespace(hours_until=lambda *args: runway)
        self.solar = types.SimpleNamespace(available=False)
        self.options = {
            "size": 10, "charge_effect": 4, "charge_stop": 90,
            "sensor_id": "sensor.soc", "max_sessions": max_sessions,
            "warmup_minutes": 0,
        }
        if charge_before_reserve:
            self.options["charge_before_reserve"] = True

    def option(self, group, key, default=None):
        return self.options.get(key, default)

    def override(self, key, fallback):
        return fallback

    def state_float(self, entity):
        return 50


class HousePlanningTests(unittest.TestCase):
    def test_default_warmup_adds_thirty_minutes_without_lowering_power(self):
        ctx = Context([1] * 16, None)
        del ctx.options["warmup_minutes"]
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(result.details["hours_needed"], 1.5)
        self.assertEqual(result.details["periods_needed"], 6)
        self.assertEqual(result.details["charge_power_kw"], 4)
        self.assertEqual(result.windows[0]["stop"], START + dt.timedelta(minutes=90))

    def test_configurable_warmup_added_after_minimum_charge_time(self):
        ctx = Context([1] * 16, None)
        ctx.options.update({"warmup_minutes": 45, "min_charge_time": 2})
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(result.details["hours_needed"], 2.75)
        self.assertEqual(result.details["periods_needed"], 11)

    def test_reported_nine_percent_case_buys_eleven_periods(self):
        ctx = Context([1] * 16, None)
        ctx.options["warmup_minutes"] = 30
        ctx.state_float = lambda entity: 9
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(result.details["hours_needed"], 2.53)
        self.assertEqual(result.details["periods_needed"], 11)
        self.assertEqual(result.windows[0]["stop"], START + dt.timedelta(minutes=165))

    def test_warmup_does_not_schedule_when_target_already_reached(self):
        ctx = Context([1] * 16, None)
        ctx.options.update({"warmup_minutes": 30, "charge_stop": 50})
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(result.status, "idle")
        self.assertEqual(result.windows, [])

    def test_invalid_warmup_warns_and_uses_default(self):
        for value in (-1, "bad", float("nan"), float("inf")):
            with self.subTest(value=value):
                ctx = Context([1] * 16, None)
                ctx.options["warmup_minutes"] = value
                with self.assertLogs(level="WARNING"):
                    result = strategies.HouseStrategy(ctx).plan()
                self.assertEqual(result.details["hours_needed"], 1.5)

    def test_session_can_finish_after_reserve(self):
        result = strategies.HouseStrategy(
            Context([1] * 6 + [.1] * 8, 1.5, charge_before_reserve=True)
        ).plan()
        window = result.windows[0]
        self.assertEqual(window["start"], START + dt.timedelta(hours=1.5))
        self.assertEqual(window["stop"], START + dt.timedelta(hours=2.5))
        self.assertNotIn("deadline_relaxed", result.details)

    def test_short_runway_does_not_force_earliest_window(self):
        result = strategies.HouseStrategy(
            Context([2] + [.1] * 4, .25, charge_before_reserve=True)
        ).plan()
        self.assertEqual(result.windows[0]["start"], START + dt.timedelta(minutes=15))
        self.assertNotIn("deadline_relaxed", result.details)

    def test_no_runway_chooses_cheapest_in_entire_horizon(self):
        result = strategies.HouseStrategy(
            Context([2] * 8 + [.1] * 4, None, charge_before_reserve=True)
        ).plan()
        self.assertEqual(result.windows[0]["start"], START + dt.timedelta(hours=2))

    def test_zero_runway_starts_now(self):
        result = strategies.HouseStrategy(
            Context([2] * 4 + [.1] * 4, 0, charge_before_reserve=True)
        ).plan()
        self.assertEqual(result.windows[0]["start"], START)
        self.assertNotIn("deadline_relaxed", result.details)

    def test_unreachable_start_deadline_uses_earliest_full_window(self):
        ctx = Context([2] * 4 + [.1] * 4, .25, charge_before_reserve=True)
        ctx.horizon.periods = periods(
            [2] * 4 + [.1] * 4, start=START + dt.timedelta(hours=1)
        )
        result = strategies.HouseStrategy(ctx).plan()
        self.assertTrue(result.details["deadline_relaxed"])
        self.assertEqual(result.windows[0]["start"], START + dt.timedelta(hours=1))

    def test_default_waits_for_cheapest_window_after_reserve(self):
        result = strategies.HouseStrategy(Context([4] * 6 + [1] * 4, 1)).plan()
        self.assertEqual(result.windows[0]["start"], START + dt.timedelta(hours=1.5))
        self.assertEqual(result.details["hours_until_reserve"], 1)
        self.assertNotIn("deadline_relaxed", result.details)

    def test_default_waits_for_cheapest_window_at_reserve(self):
        result = strategies.HouseStrategy(Context([4] * 4 + [1] * 4, 0)).plan()
        self.assertEqual(result.windows[0]["start"], START + dt.timedelta(hours=1))

    def test_default_can_select_published_tomorrow_prices(self):
        ctx = Context([4] * 4, .25)
        ctx.now = START + dt.timedelta(hours=3.5)
        ctx.horizon = prices.PriceHorizon(
            types.SimpleNamespace(attributes={
                "raw_today": periods([4] * 4, ctx.now),
                "raw_tomorrow": periods([1] * 4, ctx.now + dt.timedelta(hours=1)),
                "tomorrow_valid": True,
            }),
            ctx.now,
        )
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(result.windows[0]["start"], ctx.now + dt.timedelta(hours=1))

    def test_default_split_sessions_can_start_after_reserve(self):
        ctx = Context([1] * 2 + [4] * 4 + [1] * 2, .25, max_sessions=2)
        ctx.options["min_session_minutes"] = 30
        result = strategies.HouseStrategy(ctx).plan()
        self.assertEqual(
            [window["start"] for window in result.windows],
            [START, START + dt.timedelta(hours=1.5)],
        )

    def test_insufficient_prices_returns_no_window(self):
        result = strategies.HouseStrategy(Context([1, 1], .25)).plan()
        self.assertEqual(result.status, "no_window")
        self.assertEqual(result.windows, [])

    def test_split_sessions_respect_start_deadline(self):
        data = periods([.1] * 4 + [2] * 4 + [.1] * 4 + [2] * 4 + [.01] * 4)
        deadline = START + dt.timedelta(hours=2)
        result = scheduler.plan_windows(
            data, 8, max_windows=2, min_window_periods=4,
            min_saving_ratio=.05, latest_start=deadline,
        )
        self.assertEqual(len(result["windows"]), 2)
        self.assertEqual(sum(w["period_count"] for w in result["windows"]), 8)
        self.assertTrue(all(w["start"] <= deadline for w in result["windows"]))
        self.assertEqual(result["windows"][-1]["stop"], START + dt.timedelta(hours=3))

    def test_unconstrained_scheduler_behavior_unchanged(self):
        result = scheduler.plan_windows(periods([1] * 4 + [.1] * 4), 4)
        self.assertEqual(result["windows"][0]["start"], START + dt.timedelta(hours=1))

    def test_start_constraint_does_not_bridge_gaps(self):
        data = periods([.1, .1]) + periods([.1, .1], START + dt.timedelta(hours=1))
        result = scheduler.plan_windows(data, 4, latest_start=START)
        self.assertEqual(result["windows"], [])


class DrainSourceTests(unittest.IsolatedAsyncioTestCase):
    def tracker(self, stored, load_entity="sensor.house_without_ev"):
        tracker = drain.DrainTracker(
            Mock(), "sensor.soc", 10, load_entity=load_entity
        )
        tracker._store = types.SimpleNamespace(
            async_load=AsyncMock(return_value=stored), async_save=AsyncMock()
        )
        return tracker

    def stored(self, source):
        return {
            "load_entity": source,
            "profile": {key: [8.0] * 24 for key in ("weekday", "weekend")},
            "counts": {key: [3] * 24 for key in ("weekday", "weekend")},
        }

    async def test_changed_source_clears_and_persists_profile(self):
        tracker = self.tracker(self.stored("sensor.old_load"))
        await tracker.async_load()
        self.assertEqual(tracker.learned_hours, 0)
        await tracker.async_save()
        saved = tracker._store.async_save.call_args.args[0]
        self.assertEqual(saved["load_entity"], "sensor.house_without_ev")
        self.assertEqual(saved["profile"]["weekday"], [None] * 24)
        self.assertEqual(saved["counts"]["weekday"], [0] * 24)

    async def test_unchanged_source_preserves_profile(self):
        tracker = self.tracker(self.stored("sensor.house_without_ev"))
        await tracker.async_load()
        self.assertEqual(tracker.learned_hours, 48)
        await tracker.async_save()
        tracker._store.async_save.assert_not_awaited()

    async def test_legacy_load_profile_is_relearned_once(self):
        stored = self.stored("sensor.old_load")
        del stored["load_entity"]
        tracker = self.tracker(stored)
        await tracker.async_load()
        self.assertEqual(tracker.learned_hours, 0)
        await tracker.async_save()
        saved = tracker._store.async_save.call_args.args[0]
        reloaded = self.tracker(saved)
        await reloaded.async_load()
        await reloaded.async_save()
        reloaded._store.async_save.assert_not_awaited()

    async def test_legacy_soc_profile_is_preserved(self):
        stored = self.stored(None)
        del stored["load_entity"]
        tracker = self.tracker(stored, load_entity=None)
        await tracker.async_load()
        self.assertEqual(tracker.learned_hours, 48)


class HouseSessionTests(unittest.IsolatedAsyncioTestCase):
    def make_coordinator(self, soc=70, **options):
        ctx = coordinator.ChargeCoordinator(
            Mock(), {"house_battery": {"sensor_id": "sensor.soc", **options}}
        )
        ctx.state_float = Mock(return_value=soc)
        ctx.call_action = AsyncMock(return_value=True)
        ctx.async_save_sessions = AsyncMock()
        ctx.sessions["house"] = {
            "task": "house", "start_ts": START.timestamp(),
            "stop_ts": START.timestamp() + 3600,
            "target_pct": 90, "current_pct": 9,
            "is_final_session": True, "session_index": 1, "hours": 1, "power_kw": 4,
        }
        return ctx

    async def test_unfinished_final_session_extends_once_and_persists(self):
        ctx = self.make_coordinator()
        planned_stop = ctx.sessions["house"]["stop_ts"]
        with self.assertLogs(level="WARNING"):
            active = await ctx._reconcile("house", planned_stop)
        self.assertEqual(active["stop_ts"], planned_stop + 1800)
        self.assertEqual(active["planned_stop_ts"], planned_stop)
        self.assertEqual(active["current_pct"], 70)
        ctx.call_action.assert_not_awaited()
        ctx.async_save_sessions.assert_awaited_once()
        restored = self.make_coordinator()
        restored.sessions = ctx._migrate_sessions(ctx.sessions)
        active = await restored._reconcile("house", planned_stop + 900)
        self.assertEqual(active["stop_ts"], planned_stop + 1800)
        restored.async_save_sessions.assert_not_awaited()
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(await restored._reconcile("house", planned_stop + 1800))
        restored.call_action.assert_awaited_once_with(active, "stop")
        self.assertNotIn("house", restored.sessions)

    async def test_target_reached_stops_early(self):
        for extended in (False, True):
            with self.subTest(extended=extended):
                ctx = self.make_coordinator(soc=90)
                active = ctx.sessions["house"]
                if extended:
                    active["planned_stop_ts"] = active["stop_ts"]
                    active["stop_ts"] += 1800
                self.assertIsNone(await ctx._reconcile("house", active["stop_ts"] - 60))
                ctx.call_action.assert_awaited_once_with(active, "stop")

    async def test_missing_soc_does_not_extend(self):
        ctx = self.make_coordinator(soc=None)
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(await ctx._reconcile("house", ctx.sessions["house"]["stop_ts"]))
        ctx.call_action.assert_awaited_once()

    async def test_disabled_extension_and_intermediate_session_stop_on_time(self):
        for options, final in (({"max_extension_minutes": 0}, True), ({}, False)):
            with self.subTest(options=options, final=final):
                ctx = self.make_coordinator(**options)
                ctx.sessions["house"]["is_final_session"] = final
                with self.assertLogs(level="WARNING"):
                    self.assertIsNone(
                        await ctx._reconcile("house", ctx.sessions["house"]["stop_ts"])
                    )
                ctx.call_action.assert_awaited_once()

    async def test_configured_extension_is_bounded_by_original_stop(self):
        ctx = self.make_coordinator(max_extension_minutes=10)
        planned_stop = ctx.sessions["house"]["stop_ts"]
        with self.assertLogs(level="WARNING"):
            active = await ctx._reconcile("house", planned_stop + 60)
        self.assertEqual(active["stop_ts"], planned_stop + 600)

    def test_split_plan_marks_only_last_session_for_extension(self):
        planning = Context([1] * 2 + [4] * 4 + [1] * 2, None, max_sessions=2)
        planning.options["min_session_minutes"] = 30
        ctx = self.make_coordinator()
        ctx.horizon = planning.horizon
        sessions = ctx._build_sessions(strategies.HouseStrategy(planning).plan())
        self.assertEqual([item["is_final_session"] for item in sessions], [False, True])

    async def test_late_run_cannot_restart_expired_extension(self):
        ctx = self.make_coordinator()
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(
                await ctx._reconcile("house", ctx.sessions["house"]["stop_ts"] + 1800)
            )
        ctx.call_action.assert_awaited_once()

    async def test_car_keeps_existing_time_based_stop(self):
        ctx = self.make_coordinator(soc=90)
        active = ctx.sessions.pop("house")
        active["task"] = "car"
        ctx.sessions["car"] = active
        self.assertIs(await ctx._reconcile("car", active["stop_ts"] - 60), active)
        ctx.state_float.assert_not_called()
        self.assertIsNone(await ctx._reconcile("car", active["stop_ts"]))
        ctx.call_action.assert_awaited_once_with(active, "stop")

    async def test_executing_run_publishes_extended_window_and_live_soc(self):
        ctx = self.make_coordinator()
        planned_stop = ctx.sessions["house"]["stop_ts"]
        now = dt.datetime.fromtimestamp(planned_stop, dt.timezone.utc)
        ctx.cfg["nordpol_entity"] = "sensor.prices"
        ctx.hass.states.get.return_value = types.SimpleNamespace(
            attributes={"raw_today": periods([1] * 16, now)}
        )
        ctx.enabled.update({"car": False, "house_discharge": False})
        ctx.solar = types.SimpleNamespace(available=False, async_refresh=AsyncMock())
        ctx.drain.async_save = AsyncMock()
        ctx._log_horizon = Mock()
        with patch.object(coordinator.dt_util, "utcnow", return_value=now):
            with self.assertLogs(level="WARNING"):
                result = await ctx.async_run(execute=True)
        self.assertEqual(result["house"][0]["stop_ts"], planned_stop + 1800)
        self.assertEqual(
            ctx.scheduled_windows("house")[0]["stop"], now + dt.timedelta(minutes=30)
        )
        self.assertEqual(ctx.plans["house"]["current_pct"], 70)
        self.assertEqual(ctx.plans["house"]["planned_stop"], now.isoformat())
        self.assertIn("bounded extension", ctx.plans["house"]["reason"])
        ctx.call_action.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
