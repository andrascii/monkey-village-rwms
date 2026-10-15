"""
Уровень лога NOT_FOUND в RWMS.

Для поисковых RPC (GetUserByUsername/ById/ByUuid) отсутствие подписки в
панели — штатный исход: по нему бот и сайт создают новую подписку. Такой
NOT_FOUND пишется в INFO, чтобы не поднимать алерты «ERROR» в Grafana.
Остальные ошибки поиска и NOT_FOUND в мутациях по-прежнему ERROR.
gRPC-статус от уровня лога не зависит.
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

import grpc  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
from remnawave.exceptions import ApiError, ApiErrorResponse, NotFoundError  # noqa: E402

import rwmanager_pb2 as proto  # noqa: E402
from config import Config  # noqa: E402
from server import Server  # noqa: E402


def make_api_error(status_code: int, cls=ApiError) -> ApiError:
    return cls(
        status_code,
        ApiErrorResponse(message=f"panel says {status_code}", code=f"HTTP_{status_code}"),
    )


def make_server() -> tuple[Server, MagicMock]:
    server = Server(Config())
    sdk = MagicMock()
    server._Server__remnawave = sdk
    return server, sdk


USER_UUID = "5f0c2b9e-1111-2222-3333-444455556666"

LOOKUPS = [
    (
        "get_user_by_username",
        "GetUserByUsername",
        lambda: proto.GetUserByUsernameRequest(username="tg_100500"),
    ),
    ("get_user_by_id", "GetUserById", lambda: proto.GetUserByIdRequest(id=42)),
    (
        "get_user_by_uuid",
        "GetUserByUuid",
        lambda: proto.GetUserByUuidRequest(uuid=USER_UUID),
    ),
]


def run_lookup(sdk_method, rpc, request, side_effect):
    server, sdk = make_server()
    setattr(sdk.users, sdk_method, AsyncMock(side_effect=side_effect))
    context = MagicMock()
    asyncio.run(getattr(server, rpc)(request(), context))
    return context


def rwms_records(caplog):
    return [r for r in caplog.records if r.name == "Server"]


@pytest.mark.parametrize("sdk_method,rpc,request_factory", LOOKUPS)
def test_lookup_not_found_logs_info(caplog, sdk_method, rpc, request_factory):
    caplog.set_level(logging.DEBUG)
    context = run_lookup(
        sdk_method, rpc, request_factory, make_api_error(404, NotFoundError)
    )

    context.set_code.assert_called_once_with(grpc.StatusCode.NOT_FOUND)
    records = [r for r in rwms_records(caplog) if "NOT_FOUND" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert not [r for r in rwms_records(caplog) if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("sdk_method,rpc,request_factory", LOOKUPS)
@pytest.mark.parametrize(
    "error,code",
    [
        (httpx.ConnectError("connection refused"), grpc.StatusCode.UNAVAILABLE),
        (make_api_error(500), grpc.StatusCode.INTERNAL),
    ],
)
def test_lookup_real_failures_still_log_error(
    caplog, sdk_method, rpc, request_factory, error, code
):
    caplog.set_level(logging.DEBUG)
    context = run_lookup(sdk_method, rpc, request_factory, error)

    context.set_code.assert_called_once_with(code)
    errors = [r for r in rwms_records(caplog) if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert code.name in errors[0].getMessage()


def test_mutation_not_found_still_logs_error(caplog):
    # NOT_FOUND при удалении/обновлении — не штатный поиск, оставляем ERROR.
    caplog.set_level(logging.DEBUG)
    server, sdk = make_server()
    sdk.users.delete_user = AsyncMock(side_effect=make_api_error(404, NotFoundError))
    context = MagicMock()
    asyncio.run(server.DeleteUser(proto.DeleteUserRequest(uuid=USER_UUID), context))

    context.set_code.assert_called_once_with(grpc.StatusCode.NOT_FOUND)
    errors = [r for r in rwms_records(caplog) if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "NOT_FOUND" in errors[0].getMessage()
