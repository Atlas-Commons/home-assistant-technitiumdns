"""Regression tests for non-blocking startup and update checks in sensor.py."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock


def _install_stubs():
    """Install lightweight stubs for Home Assistant and technitiumdns if absent."""
    saved = {}

    def _set_module(name: str, module: types.ModuleType) -> None:
        if name in sys.modules:
            saved[name] = sys.modules[name]
        else:
            saved[name] = None
        sys.modules[name] = module

    # Always stub homeassistant modules so tests are hermetic and fast.
    ha = types.ModuleType("homeassistant")
    ha_components = types.ModuleType("homeassistant.components")
    ha_sensor = types.ModuleType("homeassistant.components.sensor")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_coord = types.ModuleType("homeassistant.helpers.update_coordinator")
    ha_entity = types.ModuleType("homeassistant.helpers.entity")
    ha_exceptions = types.ModuleType("homeassistant.exceptions")

    class SensorEntity:
        pass

    class SensorDeviceClass:
        TIMESTAMP = "timestamp"

    class DeviceInfo(dict):
        pass

    class EntityCategory:
        DIAGNOSTIC = "diagnostic"

    class ConfigEntryNotReady(Exception):
        pass

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator:
        def __init__(self, hass, logger, *, name, update_interval=None, config_entry=None):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.config_entry = config_entry
            self.data = None
            self.last_update_success = True
            self.updated_data_calls = []

        async def async_config_entry_first_refresh(self):
            self.data = await self._async_update_data()

        def async_set_updated_data(self, data):
            self.data = data
            self.updated_data_calls.append(data)

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator

    ha_sensor.SensorEntity = SensorEntity
    ha_sensor.SensorDeviceClass = SensorDeviceClass
    ha_dt.utcnow = lambda: datetime.now(timezone.utc)
    ha_coord.DataUpdateCoordinator = DataUpdateCoordinator
    ha_coord.UpdateFailed = UpdateFailed
    ha_coord.CoordinatorEntity = CoordinatorEntity
    ha_entity.DeviceInfo = DeviceInfo
    ha_entity.EntityCategory = EntityCategory
    ha_exceptions.ConfigEntryNotReady = ConfigEntryNotReady

    ha.components = ha_components
    ha.util = ha_util
    ha.helpers = ha_helpers
    ha.exceptions = ha_exceptions
    ha_components.sensor = ha_sensor
    ha_util.dt = ha_dt
    ha_helpers.update_coordinator = ha_coord
    ha_helpers.entity = ha_entity

    for mod_name, mod in [
        ("homeassistant", ha),
        ("homeassistant.components", ha_components),
        ("homeassistant.components.sensor", ha_sensor),
        ("homeassistant.util", ha_util),
        ("homeassistant.util.dt", ha_dt),
        ("homeassistant.helpers", ha_helpers),
        ("homeassistant.helpers.update_coordinator", ha_coord),
        ("homeassistant.helpers.entity", ha_entity),
        ("homeassistant.exceptions", ha_exceptions),
    ]:
        _set_module(mod_name, mod)

    # Stub technitiumdns exceptions if the library is not installed locally.
    try:
        import technitiumdns  # noqa: F401
    except ModuleNotFoundError:
        tdns = types.ModuleType("technitiumdns")

        class TechnitiumError(Exception):
            pass

        class TransportError(TechnitiumError):
            pass

        tdns.TechnitiumError = TechnitiumError
        tdns.TransportError = TransportError
        _set_module("technitiumdns", tdns)

    # Create lightweight parent package to import sensor.py without __init__.py side effects.
    pkg = types.ModuleType("custom_components")
    pkg.__path__ = ["custom_components"]
    subpkg = types.ModuleType("custom_components.technitiumdns")
    subpkg.__path__ = ["custom_components/technitiumdns"]
    _set_module("custom_components", pkg)
    _set_module("custom_components.technitiumdns", subpkg)

    return saved


def _restore_modules(saved):
    for name in list(sys.modules):
        if name.startswith("custom_components.technitiumdns"):
            sys.modules.pop(name, None)
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


def _make_stats():
    counters = SimpleNamespace(
        total_queries=100,
        total_blocked=10,
        total_clients=5,
        total_no_error=90,
        total_server_failure=0,
        total_nx_domain=5,
        total_refused=0,
        total_authoritative=20,
        total_recursive=30,
        total_cached=40,
        total_dropped=0,
        zones=3,
        cached_entries=50,
        allowed_zones=1,
        blocked_zones=2,
        allow_list_zones=1,
        block_list_zones=2,
    )
    return SimpleNamespace(
        stats=counters,
        top_clients=[SimpleNamespace(name="client1", hits=10)],
        top_domains=[SimpleNamespace(name="example.com", hits=20)],
        top_blocked_domains=[SimpleNamespace(name="ads.example.com", hits=5)],
    )


class _FakeEntry:
    def __init__(self, entry_id="entry-1", options=None):
        self.entry_id = entry_id
        self.options = options or {}
        self.background_tasks = []

    def async_create_background_task(self, hass, target, name):
        task = asyncio.create_task(target, name=name)
        self.background_tasks.append(task)
        return task


class _FakeHass:
    def __init__(self):
        self.data = {}
        self.background_tasks = []

    def async_create_background_task(self, target, name):
        task = asyncio.create_task(target, name=name)
        self.background_tasks.append(task)
        return task


class TestSensorStartupAndUpdateCheck(unittest.IsolatedAsyncioTestCase):
    """Tests for non-blocking update checks and single initial refresh."""

    def setUp(self):
        self._saved = _install_stubs()
        self.sensor = importlib.import_module("custom_components.technitiumdns.sensor")
        self.technitiumdns = importlib.import_module("technitiumdns")
        self.now = datetime(2026, 12, 13, 15, 0, 0, tzinfo=timezone.utc)
        self.sensor.dt_util.utcnow = lambda: self.now

    def tearDown(self):
        _restore_modules(self._saved)

    async def test_setup_does_not_block_on_slow_update_check_or_double_refresh(self):
        """Setup finishes immediately without update_before_add or waiting on check_for_update."""
        release_update_check = asyncio.Event()
        update_check_started = asyncio.Event()

        async def slow_check_for_update():
            update_check_started.set()
            await release_update_check.wait()
            return SimpleNamespace(update_available=True)

        api = SimpleNamespace(
            dashboard=SimpleNamespace(stats=AsyncMock(return_value=_make_stats())),
            user=SimpleNamespace(check_for_update=AsyncMock(side_effect=slow_check_for_update)),
        )

        hass = _FakeHass()
        entry = _FakeEntry()
        hass.data[self.sensor.DOMAIN] = {
            entry.entry_id: {
                "api": api,
                "server_name": "dns.example.com",
                "stats_duration": "LastDay",
            }
        }

        added_calls = []

        def fake_add_entities(entities, update_before_add=False):
            added_calls.append((list(entities), update_before_add))

        await asyncio.wait_for(
            self.sensor.async_setup_entry(hass, entry, fake_add_entities),
            timeout=1.0,
        )

        # Stats fetched once, update_before_add is False, update check runs in background.
        self.assertEqual(api.dashboard.stats.await_count, 1)
        self.assertEqual(len(added_calls), 1)
        entities, update_before_add = added_calls[0]
        self.assertFalse(update_before_add)
        self.assertGreater(len(entities), 0)
        self.assertEqual(len(entry.background_tasks), 1)

        await asyncio.wait_for(update_check_started.wait(), timeout=1.0)
        coordinator = entities[0].coordinator
        self.assertFalse(coordinator.data["update_available"])

        # When the background update check finishes, coordinator data updates immediately.
        release_update_check.set()
        await asyncio.wait_for(entry.background_tasks[0], timeout=1.0)
        self.assertTrue(coordinator.data["update_available"])
        self.assertEqual(len(coordinator.updated_data_calls), 1)

    async def test_in_flight_update_check_is_not_duplicated(self):
        """A second stats poll while an update check is running does not spawn another check."""
        release_update_check = asyncio.Event()

        async def slow_check_for_update():
            await release_update_check.wait()
            return SimpleNamespace(update_available=False)

        api = SimpleNamespace(
            dashboard=SimpleNamespace(stats=AsyncMock(return_value=_make_stats())),
            user=SimpleNamespace(check_for_update=AsyncMock(side_effect=slow_check_for_update)),
        )

        hass = _FakeHass()
        entry = _FakeEntry()
        coordinator = self.sensor.TechnitiumDNSCoordinator(
            hass, api, "LastDay", config_entry=entry
        )

        await coordinator.async_config_entry_first_refresh()
        self.now += timedelta(seconds=60)
        await coordinator._async_update_data()

        self.assertEqual(len(entry.background_tasks), 1)
        release_update_check.set()
        await entry.background_tasks[0]
        self.assertEqual(api.user.check_for_update.await_count, 1)

    async def test_failed_update_check_backs_off_before_retrying(self):
        """A failed update check backs off for UPDATE_CHECK_RETRY_INTERVAL instead of every poll."""
        transport_err = self.technitiumdns.TransportError("Timeout calling api/user/checkForUpdate")
        api = SimpleNamespace(
            dashboard=SimpleNamespace(stats=AsyncMock(return_value=_make_stats())),
            user=SimpleNamespace(
                check_for_update=AsyncMock(
                    side_effect=[transport_err, SimpleNamespace(update_available=True)]
                )
            ),
        )

        hass = _FakeHass()
        entry = _FakeEntry()
        coordinator = self.sensor.TechnitiumDNSCoordinator(
            hass, api, "LastDay", config_entry=entry
        )

        await coordinator.async_config_entry_first_refresh()
        await entry.background_tasks[0]
        self.assertEqual(api.user.check_for_update.await_count, 1)
        self.assertFalse(coordinator.data["update_available"])
        self.assertEqual(
            coordinator._next_update_check,
            self.now + self.sensor.UPDATE_CHECK_RETRY_INTERVAL,
        )

        # 60 seconds later: still within retry backoff -> no retry.
        self.now += timedelta(seconds=60)
        data = await coordinator._async_update_data()
        self.assertFalse(data["update_available"])
        self.assertEqual(len(entry.background_tasks), 1)

        # After UPDATE_CHECK_RETRY_INTERVAL: retries and caches the result for 1 hour.
        self.now += self.sensor.UPDATE_CHECK_RETRY_INTERVAL
        await coordinator._async_update_data()
        self.assertEqual(len(entry.background_tasks), 2)
        await entry.background_tasks[1]
        self.assertEqual(api.user.check_for_update.await_count, 2)
        self.assertTrue(coordinator.data["update_available"])
        self.assertEqual(
            coordinator._next_update_check,
            self.now + self.sensor.UPDATE_CHECK_INTERVAL,
        )

        # 30 minutes later: cached -> no new update check.
        self.now += timedelta(minutes=30)
        data = await coordinator._async_update_data()
        self.assertTrue(data["update_available"])
        self.assertEqual(len(entry.background_tasks), 2)

        # After UPDATE_CHECK_INTERVAL from last success: checks again.
        self.now += timedelta(minutes=31)
        api.user.check_for_update = AsyncMock(
            return_value=SimpleNamespace(update_available=True)
        )
        await coordinator._async_update_data()
        self.assertEqual(len(entry.background_tasks), 3)
        await entry.background_tasks[2]
        self.assertEqual(api.user.check_for_update.await_count, 1)
        self.assertTrue(coordinator.data["update_available"])
        self.assertEqual(
            coordinator._next_update_check,
            self.now + self.sensor.UPDATE_CHECK_INTERVAL,
        )

    async def test_unchanged_update_result_does_not_push_redundant_data_update(self):
        """Background check with unchanged update_available does not call async_set_updated_data."""
        api = SimpleNamespace(
            dashboard=SimpleNamespace(stats=AsyncMock(return_value=_make_stats())),
            user=SimpleNamespace(
                check_for_update=AsyncMock(
                    return_value=SimpleNamespace(update_available=False)
                )
            ),
        )

        hass = _FakeHass()
        entry = _FakeEntry()
        coordinator = self.sensor.TechnitiumDNSCoordinator(
            hass, api, "LastDay", config_entry=entry
        )

        await coordinator.async_config_entry_first_refresh()
        await entry.background_tasks[0]
        self.assertFalse(coordinator.data["update_available"])
        self.assertEqual(coordinator.updated_data_calls, [])
        self.assertEqual(
            coordinator._next_update_check,
            self.now + self.sensor.UPDATE_CHECK_INTERVAL,
        )

    async def test_cancelled_background_task_clears_reference(self):
        """Cancelling the background update task on unload cleans up cleanly."""
        never = asyncio.Event()

        async def hang_forever():
            await never.wait()

        api = SimpleNamespace(
            dashboard=SimpleNamespace(stats=AsyncMock(return_value=_make_stats())),
            user=SimpleNamespace(check_for_update=AsyncMock(side_effect=hang_forever)),
        )

        hass = _FakeHass()
        entry = _FakeEntry()
        coordinator = self.sensor.TechnitiumDNSCoordinator(
            hass, api, "LastDay", config_entry=entry
        )

        await coordinator.async_config_entry_first_refresh()
        self.assertIsNotNone(coordinator._update_check_task)

        task = entry.background_tasks[0]
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

        self.assertIsNone(coordinator._update_check_task)


if __name__ == "__main__":
    unittest.main()
