"""GetUserByShortUuid: только чтение по short_uuid ссылки подписки (вход в
кабинет по кнопке «i» в Happ). short_uuid — секрет: в логи и детали не
попадает целиком."""

import asyncio
import logging
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("RW_MS_GRPC_PORT", "50051")
os.environ.setdefault("RW_MS_BASE_URL", "http://localhost")
os.environ.setdefault("RW_MS_TOKEN", "test-token")

import grpc  # noqa: E402
from remnawave.exceptions import ApiErrorResponse, NotFoundError  # noqa: E402

import rwmanager_pb2 as proto  # noqa: E402
from config import Config  # noqa: E402
from server import Server  # noqa: E402
from tests.test_dto_to_proto_user import make_user  # noqa: E402

SECRET = "AbCdEfGhIjKlMnOp"


def make_server(getter):
    server = Server(Config())
    sdk = MagicMock()
    sdk.users.get_user_by_short_uuid = getter
    server._Server__remnawave = sdk
    return server


def test_returns_user():
    getter = AsyncMock(return_value=make_user(shortUuid=SECRET))
    server = make_server(getter)
    context = MagicMock()
    reply = asyncio.run(server.GetUserByShortUuid(proto.GetUserByShortUuidRequest(short_uuid=SECRET), context))
    getter.assert_awaited_once_with(SECRET)
    assert reply.short_uuid == SECRET
    context.set_code.assert_not_called()


def test_invalid_format_does_not_call_panel():
    getter = AsyncMock()
    server = make_server(getter)
    context = MagicMock()
    for bad in ("", "a/b/../c", "x" * 80, "has space", "ab"):
        asyncio.run(server.GetUserByShortUuid(proto.GetUserByShortUuidRequest(short_uuid=bad), context))
    getter.assert_not_awaited()
    context.set_code.assert_called_with(grpc.StatusCode.INVALID_ARGUMENT)


def test_not_found_is_masked_and_info(caplog):
    error = NotFoundError(404, ApiErrorResponse(path=f"/api/users/by-short-uuid/{SECRET}", message=f"User {SECRET} not found"))
    getter = AsyncMock(side_effect=error)
    server = make_server(getter)
    context = MagicMock()
    with caplog.at_level(logging.INFO):
        asyncio.run(server.GetUserByShortUuid(proto.GetUserByShortUuidRequest(short_uuid=SECRET), context))
    context.set_code.assert_called_with(grpc.StatusCode.NOT_FOUND)
    details = context.set_details.call_args[0][0]
    assert SECRET not in details
    assert SECRET not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
