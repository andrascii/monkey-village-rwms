"""ResetUserTraffic: сброс использованного трафика (переход на бесплатный тариф).

Перенос с острова (f57fa44). Панель 2.x: POST /api/users/{uuid}/actions/reset-traffic,
поэтому в SDK 2.7.1 уходит uuid пользователя (на острове, панель 3.x, — числовой
id). Ответ — через dto_to_proto_user; ошибки панели — через _fail; в лог не
попадают ссылка и ключи.
"""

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

import grpc
from remnawave.exceptions import NotFoundError

import rwmanager_pb2 as proto
from config import Config
from server import Server
from tests.test_dto_to_proto_user import make_user


def make_server(reset):
    server = Server(Config())
    sdk = MagicMock()
    sdk.users.reset_user_traffic = reset
    server._Server__remnawave = sdk
    return server


def test_reset_calls_panel_with_uuid(caplog):
    dto = make_user(
        shortUuid="keepshort",
        subscriptionUrl="https://sub.example/keepshort",
        userTraffic={"usedTrafficBytes": 0.0, "lifetimeUsedTrafficBytes": 2048.0},
    )
    reset = AsyncMock(return_value=dto)
    server = make_server(reset)
    context = MagicMock()

    with caplog.at_level(logging.INFO):
        reply = asyncio.run(
            server.ResetUserTraffic(
                proto.ResetUserTrafficRequest(uuid=str(dto.uuid)), context
            )
        )

    reset.assert_awaited_once_with(str(dto.uuid))
    assert reply.uuid == str(dto.uuid)
    assert reply.used_traffic_bytes == 0
    # ссылка и ключи подписки не меняются и в лог не попадают
    assert reply.short_uuid == "keepshort"
    context.set_code.assert_not_called()
    assert "user traffic reset" in caplog.text
    assert "keepshort" not in caplog.text
    assert dto.trojan_password not in caplog.text
    assert dto.ss_password not in caplog.text


def test_reset_without_uuid_is_invalid_argument():
    reset = AsyncMock()
    server = make_server(reset)
    context = MagicMock()

    asyncio.run(server.ResetUserTraffic(proto.ResetUserTrafficRequest(), context))

    reset.assert_not_awaited()
    context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)


def test_reset_not_found_maps_to_not_found():
    error = NotFoundError.__new__(NotFoundError)
    error.status_code = 404
    server = make_server(AsyncMock(side_effect=error))
    context = MagicMock()

    asyncio.run(
        server.ResetUserTraffic(proto.ResetUserTrafficRequest(uuid="missing"), context)
    )

    context.set_code.assert_called_once_with(grpc.StatusCode.NOT_FOUND)


def test_unparsable_panel_response_does_not_leak_values(caplog):
    """Ответ панели, который SDK не разобрал: в лог и gRPC-детали — только
    поля и типы ошибок, без значений (там могут быть ключи подписки)."""
    from pydantic import BaseModel, ValidationError

    class Dto(BaseModel):
        shortUuid: int

    secret = "LeakedShortUuid123"
    try:
        Dto(shortUuid=secret)
    except ValidationError as e:
        error = e
    server = make_server(AsyncMock(side_effect=error))
    context = MagicMock()
    with caplog.at_level(logging.ERROR):
        asyncio.run(
            server.ResetUserTraffic(
                proto.ResetUserTrafficRequest(uuid="0f0e409f-31f3-4c91-a6b9-9e26d7bd4e4b"),
                context,
            )
        )
    assert secret not in caplog.text
    assert secret not in str(context.set_details.call_args)
    assert "shortUuid" in caplog.text
    context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
