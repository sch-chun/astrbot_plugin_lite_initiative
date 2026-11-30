from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ..src.time_utils import (
    _get_datetime_from_timestamp,
    _get_now_tz,
    _parse_time_str,
    _is_in_sleep_hours,
    _format_time_delta,
    _parse_trigger_time,
    calc_sleep_end_unix,
)


def test_parse_time_str() -> None:
    assert _parse_time_str("23:59") == (23, 59)
    assert _parse_time_str("00:00") == (0, 0)
    assert _parse_time_str("24:00") is None
    assert _parse_time_str("12:60") is None
    assert _parse_time_str("abc") is None


def test_get_now_tz() -> None:
    now = _get_now_tz(None)
    assert isinstance(now, datetime)
    now_sh = _get_now_tz("Asia/Shanghai")
    assert now_sh.tzinfo is not None
    offset = now_sh.tzinfo.utcoffset(now_sh)
    assert offset is not None
    assert offset.total_seconds() == 28800


def test_is_in_sleep_hours() -> None:
    now = datetime(2026, 1, 1, 2, 0, 0)
    assert _is_in_sleep_hours(now, "23:00-07:00") is True
    now = datetime(2026, 1, 1, 6, 59, 0)
    assert _is_in_sleep_hours(now, "23:00-07:00") is True
    now = datetime(2026, 1, 1, 7, 0, 0)
    assert _is_in_sleep_hours(now, "23:00-07:00") is False
    now = datetime(2026, 1, 1, 12, 0, 0)
    assert _is_in_sleep_hours(now, "23:00-07:00") is False
    now = datetime(2026, 1, 1, 22, 0, 0)
    assert _is_in_sleep_hours(now, "22:00-06:00") is True
    now = datetime(2026, 1, 1, 23, 30, 0)
    assert _is_in_sleep_hours(now, "22:00-06:00") is True
    now = datetime(2026, 1, 1, 5, 30, 0)
    assert _is_in_sleep_hours(now, "22:00-06:00") is True
    now = datetime(2026, 1, 1, 6, 0, 0)
    assert _is_in_sleep_hours(now, "22:00-06:00") is False
    now = datetime(2026, 1, 1, 10, 0, 0)
    assert _is_in_sleep_hours(now, "22:00-06:00") is False


def test_is_in_sleep_hours_same_start_and_end() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0)
    assert _is_in_sleep_hours(now, "08:00-08:00") is False


def test_get_datetime_from_timestamp_uses_configured_timezone() -> None:
    tz = ZoneInfo("Asia/Shanghai")
    timestamp = datetime(2026, 1, 1, 2, 0, 0, tzinfo=tz).timestamp()

    converted = _get_datetime_from_timestamp(timestamp, "Asia/Shanghai")

    assert converted == datetime(2026, 1, 1, 2, 0, 0, tzinfo=tz)
    assert converted.astimezone(ZoneInfo("UTC")).hour == 18


def test_format_time_delta() -> None:
    assert _format_time_delta(0) == "不到1分钟"
    assert _format_time_delta(30) == "不到1分钟"
    assert _format_time_delta(60) == "1分钟"
    assert _format_time_delta(90) == "1分钟"
    assert _format_time_delta(120) == "2分钟"
    assert _format_time_delta(3660) == "1小时1分钟"
    assert _format_time_delta(3600) == "1小时"
    assert _format_time_delta(86400) == "1天"
    assert _format_time_delta(90000) == "1天1小时"


def test_parse_trigger_time_absolute() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0)
    ts = _parse_trigger_time("13:30:45", now, None)
    assert ts is not None
    dt = datetime.fromtimestamp(ts)
    assert dt.hour == 13 and dt.minute == 30 and dt.second == 45
    ts = _parse_trigger_time("11:00:00", now, None)
    assert ts is not None
    dt = datetime.fromtimestamp(ts)
    assert dt.day == now.day + 1
    ts = _parse_trigger_time("2026-12-31 23:59:59", now, None)
    assert ts is not None
    dt = datetime.fromtimestamp(ts)
    assert dt.year == 2026 and dt.month == 12 and dt.day == 31


def test_parse_trigger_time_rolls_over_month_end() -> None:
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 1, 31, 23, 59, 59, tzinfo=tz)

    ts = _parse_trigger_time("00:00:00", now, "Asia/Shanghai")

    assert ts is not None
    assert datetime.fromtimestamp(ts, tz) == datetime(2026, 2, 1, 0, 0, 0, tzinfo=tz)
    assert _parse_trigger_time("24:00:00", now, "Asia/Shanghai") is None
    assert _parse_trigger_time("After 24:00:00", now, "Asia/Shanghai") is None


def test_parse_trigger_time_relative() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0)
    ts = _parse_trigger_time("After 01:30:00", now, None)
    assert ts is not None
    assert ts == now.timestamp() + 5400
    ts = _parse_trigger_time("After 2 hours 15 minutes", now, None)
    assert ts == now.timestamp() + 8100
    ts = _parse_trigger_time("After 1 hour 0 minutes 30 seconds", now, None)
    assert ts == now.timestamp() + 3630


def test_calc_sleep_end_unix() -> None:
    tz = "Asia/Shanghai"
    now = _get_now_tz(tz)
    end_ts = calc_sleep_end_unix("23:00-07:00", tz)
    assert end_ts is not None
    end_dt = datetime.fromtimestamp(end_ts, tz=now.tzinfo)
    # 用完整日期比较：day-of-month 在月末会回绕（如 11-30 -> 12-01），
    # 直接比 day 会在每月最后一天假失败
    if now.hour >= 7:
        assert end_dt.date() == (now.date() + timedelta(days=1))
    else:
        assert end_dt.date() == now.date()
    assert end_dt.hour == 7 and end_dt.minute == 0


def test_calc_sleep_end_unix_rolls_over_month_end() -> None:
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 1, 31, 23, 30, 0, tzinfo=tz)

    with patch(
        "astrbot_plugin_lite_initiative.src.time_utils._get_now_tz",
        return_value=now,
    ):
        end_ts = calc_sleep_end_unix("23:00-07:00", "Asia/Shanghai")

    assert end_ts is not None
    assert datetime.fromtimestamp(end_ts, tz) == datetime(
        2026, 2, 1, 7, 0, 0, tzinfo=tz
    )
