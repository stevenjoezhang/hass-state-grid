"""Daily energy import and Recorder regression tests."""

import asyncio
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import loader
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.state_grid.models import (
    CHINA_TZ,
    AccountUsage,
    DailyReading,
    PowerAccount,
)
from custom_components.state_grid.statistics import (
    _changes,
    _metadata,
    async_import_usage,
)


def _account(key="first"):
    return PowerAccount.from_api({"id": key, "consNo": "00001234"})


def _reading(day, value):
    return DailyReading.from_api({"day": day, "dayElePq": value})


def test_account_ids_do_not_depend_on_visible_suffix():
    first = _metadata(_account())
    second = _metadata(_account("second"))
    assert first["name"] == "国家电网 1234 用电量"
    assert first["statistic_id"].startswith("state_grid:")
    assert first["statistic_id"] != second["statistic_id"]
    assert "00001234" not in first["statistic_id"]


def test_partial_refresh_keeps_baseline_and_ignores_unpublished_days():
    stored = {
        date(2026, 1, 1): (5, 105),
        date(2026, 1, 2): (3, 108),
        date(2026, 1, 3): (2, 110),
    }
    readings = (
        _reading("20260102", 1),
        _reading("20260103", "-"),
        _reading("20260104", 0),
        _reading("20260105", "NaN"),
        _reading("20260106", -1),
        _reading("20260107", 10),
        _reading("20260108", 0),
    )
    changes = _changes(readings, date(2026, 1, 7), stored)
    assert [(row["state"], row["sum"]) for row in changes] == [
        (1, 106),
        (2, 108),
        (0, 108),
    ]
    assert changes[0]["start"] == datetime(2026, 1, 2, 15, tzinfo=UTC)
    assert not _changes((_reading("20260102", 3),), date(2026, 1, 7), stored)


def test_one_month_query_recovers_delayed_month_end():
    usage = AccountUsage(_account(), (), None, as_of=date(2026, 1, 2))
    api = Mock()
    api.async_query_daily_usage = AsyncMock(return_value=([_reading("20251231", 7)], 7))
    with (
        patch("custom_components.state_grid.statistics.get_instance") as recorder,
        patch(
            "custom_components.state_grid.statistics.async_add_external_statistics"
        ) as add,
    ):
        read = recorder.return_value.async_add_executor_job = AsyncMock(return_value={})
        asyncio.run(async_import_usage(None, api, usage, 1))
        api.async_query_daily_usage.assert_awaited_once_with(
            usage.account, date(2025, 12, 1), date(2025, 12, 31)
        )
        (row,) = add.call_args.args[2]
        assert row["sum"] == 7
        read.return_value = {
            _metadata(usage.account)["statistic_id"]: [
                {**row, "start": row["start"].timestamp()}
            ]
        }
        asyncio.run(async_import_usage(None, api, usage, 1))
        assert api.async_query_daily_usage.await_count == 1
        assert add.call_count == 1


def test_recorder_daily_totals_after_late_data_and_corrections(tmp_path):
    """Exercise actual SQLite writes and HA's daily change calculation."""

    async def run():
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        async_initialize_recorder(hass)
        old_zone = dt_util.DEFAULT_TIME_ZONE
        await hass.config.async_set_time_zone("Asia/Shanghai")
        try:
            assert await async_setup_component(hass, "recorder", {"recorder": {}})
            await hass.async_start()
            recorder = get_instance(hass)
            account = _account()
            stat_id = _metadata(account)["statistic_id"]
            days = ["20251230", "20251231", "20260101"]
            for values in [(10, None, 8), (10, 12, 8), (9, 12, 8), (9, 12, 8)]:
                readings = tuple(
                    _reading(day, value)
                    for day, value in zip(days, values, strict=True)
                )
                usage = AccountUsage(account, readings, None, as_of=date(2026, 1, 2))
                await async_import_usage(hass, Mock(), usage, 2)
                expected = {
                    day: value
                    for day, value in zip(days, values, strict=True)
                    if value is not None
                }
                # Recorder queues writes. Wait for the committed rows to be visible.
                async with asyncio.timeout(5):
                    while True:
                        data = await recorder.async_add_executor_job(
                            statistics_during_period,
                            hass,
                            datetime(2025, 12, 29, tzinfo=UTC),
                            None,
                            {stat_id},
                            "day",
                            None,
                            {"sum", "change"},
                        )
                        actual = {
                            datetime.fromtimestamp(row["start"], CHINA_TZ).strftime(
                                "%Y%m%d"
                            ): row["change"]
                            for row in data.get(stat_id, [])
                        }
                        if actual == expected:
                            break
                        await asyncio.sleep(0.02)
        finally:
            await hass.async_stop(force=True)
            dt_util.set_default_time_zone(old_zone)

    asyncio.run(run())
