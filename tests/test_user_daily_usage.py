"""GetUserDailyUsage: трафик одной подписки по дням (отчёт ip-guard в боте)."""

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("RW_MS_GRPC_PORT", "50051")
os.environ.setdefault("RW_MS_BASE_URL", "http://localhost")
os.environ.setdefault("RW_MS_TOKEN", "test-token")

import grpc  # noqa: E402
import rwmanager_pb2 as proto  # noqa: E402
from google.protobuf.timestamp_pb2 import Timestamp  # noqa: E402

from config import Config  # noqa: E402
from server import Server, user_daily_usage_to_proto  # noqa: E402

from remnawave.exceptions import ApiError  # noqa: E402


USER_UUID = "091fae80-e27a-4e35-9ddb-8e737f4d2732"


def make_server() -> tuple[Server, MagicMock]:
    server = Server(Config())
    sdk = MagicMock()
    server._Server__remnawave = sdk
    return server, sdk


def to_ts(dt: datetime) -> Timestamp:
    ts = Timestamp()
    ts.FromDatetime(dt)
    return ts


def make_stats(dates, totals, series):
    return SimpleNamespace(
        root=SimpleNamespace(
            categories=dates,
            sparkline_data=totals,
            top_nodes=[],
            series=[SimpleNamespace(name=name, data=data) for name, data in series],
        )
    )


def request(username="594514115"):
    return proto.GetUserDailyUsageRequest(
        username=username,
        start=to_ts(datetime(2026, 11, 16, tzinfo=timezone.utc)),
        end=to_ts(datetime(2026, 11, 23, 1, 30, tzinfo=timezone.utc)),
    )


def test_looks_up_numeric_id_and_passes_dates():
    server, sdk = make_server()
    sdk.users.get_user_by_username = AsyncMock(return_value=SimpleNamespace(uuid=USER_UUID))
    sdk.bandwidthstats.get_stats_user_usage = AsyncMock(
        return_value=make_stats(
            ["2026-11-22", "2026-11-23"],
            [56_000_000_000, 3_000_000_000],
            [("Канада - servhost", [50_000_000_000, 0]), ("NL #1", [6_000_000_000, 3_000_000_000])],
        )
    )

    response = asyncio.run(server.GetUserDailyUsage(request(), MagicMock()))

    sdk.users.get_user_by_username.assert_awaited_once_with("594514115")
    call = sdk.bandwidthstats.get_stats_user_usage.await_args
    # панель 2.x: по uuid, даты сначала как YYYY-MM-DD
    assert call.kwargs == {
        "uuid": USER_UUID,
        "top_nodes_limit": 20,
        "start": "2026-11-16",
        "end": "2026-11-23",
    }
    assert list(response.dates) == ["2026-11-22", "2026-11-23"]
    assert list(response.daily_bytes) == [56_000_000_000, 3_000_000_000]
    assert [n.node_name for n in response.nodes] == ["Канада - servhost", "NL #1"]
    assert list(response.nodes[0].daily_bytes) == [50_000_000_000, 0]


def test_series_with_wrong_length_is_skipped():
    response = user_daily_usage_to_proto(
        make_stats(["2026-11-22", "2026-11-23"], [1, 2], [("bad", [1]), ("ok", [1, 1])])
    )
    assert [n.node_name for n in response.nodes] == ["ok"]


def test_totals_not_matching_dates_give_empty_response():
    response = user_daily_usage_to_proto(make_stats(["2026-11-22"], [1, 2], []))
    assert list(response.dates) == []
    assert list(response.daily_bytes) == []


def test_panel_error_sets_status_and_returns_empty():
    server, sdk = make_server()
    sdk.users.get_user_by_username = AsyncMock(return_value=SimpleNamespace(uuid=USER_UUID))
    sdk.bandwidthstats.get_stats_user_usage = AsyncMock(side_effect=ApiError.__new__(ApiError))
    context = MagicMock()

    response = asyncio.run(server.GetUserDailyUsage(request(), context))

    assert list(response.dates) == []
    context.set_code.assert_called_once()
    assert context.set_code.call_args.args[0] != grpc.StatusCode.OK


def test_rejected_date_format_is_retried_as_iso_datetime():
    server, sdk = make_server()
    sdk.users.get_user_by_username = AsyncMock(return_value=SimpleNamespace(uuid=USER_UUID))
    stats = make_stats(["2026-11-22"], [5], [("NL #1", [5])])
    sdk.bandwidthstats.get_stats_user_usage = AsyncMock(
        side_effect=[ApiError.__new__(ApiError), stats]
    )

    response = asyncio.run(server.GetUserDailyUsage(request(), MagicMock()))

    calls = sdk.bandwidthstats.get_stats_user_usage.await_args_list
    assert calls[0].kwargs["start"] == "2026-11-16"
    assert calls[1].kwargs["start"] == "2026-11-16T00:00:00.000Z"
    assert calls[1].kwargs["end"] == "2026-11-23T01:30:00.000Z"
    assert list(response.daily_bytes) == [5]
