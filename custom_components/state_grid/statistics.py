"""Import published daily consumption into Home Assistant long-term statistics."""

from __future__ import annotations

import hashlib
import logging
import math
from datetime import UTC, date, datetime, time, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_conversion import EnergyConverter

from .api import StateGridAppApi, StateGridAuthenticationError, StateGridError
from .const import DOMAIN
from .models import CHINA_TZ, AccountUsage, DailyReading, PowerAccount

_LOGGER = logging.getLogger(__name__)

# One row per day, plus a baseline preceding the longest history window.
_HISTORY_ROWS = 3 * 31 + 1


def _metadata(account: PowerAccount) -> StatisticMetaData:
    # Suffixes can collide. Keep the full identifier out of the statistics UI.
    key = hashlib.sha256(account.account_id.encode()).hexdigest()[:24]
    label = account.account_suffix or key[:6]
    return StatisticMetaData(
        statistic_id=f"{DOMAIN}:usage_{key}",
        source=DOMAIN,
        name=f"国家电网 {label} 用电量",
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
    )


def _changes(
    readings: tuple[DailyReading, ...],
    today: date,
    stored: dict[date, tuple[float, float]],
) -> list[StatisticData]:
    """Merge corrections and late arrivals without dropping previously seen days."""
    incoming = {
        row.day: row.usage
        for row in readings
        if row.day < today
        and row.usage is not None
        and math.isfinite(row.usage)
        and row.usage >= 0
    }
    first = min(
        (
            day
            for day, value in incoming.items()
            if day not in stored or stored[day][0] != value
        ),
        default=None,
    )
    if first is None:
        return []
    prior = max((day for day in stored if day < first), default=None)
    total = stored[prior][1] if prior else 0.0
    values = {day: state for day, (state, _) in stored.items()}
    values.update(incoming)
    changes = []
    for day in sorted(values):
        if day < first:
            continue
        total = round(total + values[day], 6)
        # The last hourly bucket belongs to the consumption day in China.
        start = datetime.combine(day, time(23), CHINA_TZ).astimezone(UTC)
        changes.append(StatisticData(start=start, state=values[day], sum=total))
    return changes


async def async_import_usage(
    hass: HomeAssistant, api: StateGridAppApi, usage: AccountUsage, months: int
) -> None:
    """Reconcile one account with Recorder after a successful history query."""
    metadata = _metadata(usage.account)
    statistic_id = metadata["statistic_id"]
    history = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, _HISTORY_ROWS, statistic_id, True, {"state", "sum"}
    )
    stored = {
        datetime.fromtimestamp(row["start"], CHINA_TZ).date(): (
            row["state"],
            row["sum"],
        )
        for row in history.get(statistic_id, [])
    }
    readings = usage.readings
    previous_end = usage.as_of.replace(day=1) - timedelta(days=1)
    if (
        months == 1
        and previous_end not in stored
        and (usage.as_of.day <= 7 or any(day < previous_end for day in stored))
    ):
        # A late publication on the first of a month falls outside today's query.
        try:
            previous, _ = await api.async_query_daily_usage(
                usage.account, previous_end.replace(day=1), previous_end
            )
        except StateGridAuthenticationError:
            raise
        except StateGridError as error:
            _LOGGER.warning("Previous month unavailable (%s)", type(error).__name__)
        else:
            readings = (*previous, *readings)
    if changes := _changes(readings, usage.as_of, stored):
        async_add_external_statistics(hass, metadata, changes)
