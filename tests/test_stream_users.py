"""StreamUsers: пользователи по курсору (keyset по id) с фильтрами по статусу /
тегу / внешнему отряду.

Перенос с острова (f57fa44). У панели 2.x нет GET /api/users/stream, а SDK
2.7.1 его не оборачивает, поэтому RWMS читает панель через GET /api/users
(offset-страницы, как GetAllUsers), сам фильтрует, сортирует по id и отдаёт
страницу после курсора. Тесты держат семантику острова: size до 1000 (0 —
250), next_cursor — id последнего в странице, пока has_more.
"""

import asyncio
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import grpc
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("RW_MS_GRPC_PORT", "50051")
os.environ.setdefault("RW_MS_BASE_URL", "http://localhost")
os.environ.setdefault("RW_MS_TOKEN", "test-token-secret")

import rwmanager_pb2 as proto
import server as server_module
from config import Config
from server import Server, dto_to_proto_user
from tests.test_dto_to_proto_user import make_user

FREE_SQUAD = "be4e12f0-098a-4d44-88d4-37cff58bf2d7"


def user(n: int, **overrides):
    """Пользователь панели с числовым id = n и своими ссылкой и ключами."""
    return make_user(
        uuid=str(UUID(int=n)),
        id=n,
        username=f"u{n}",
        shortUuid=f"short{n:04d}",
        subscriptionUrl=f"https://sub.example/short{n:04d}",
        trojanPassword=f"trojan-pass-{n:04d}",
        ssPassword=f"ss-pass-{n:04d}",
        **overrides,
    )


def panel(users):
    """GET /api/users панели 2.x: offset-страницы, по умолчанию id по убыванию."""
    ordered = sorted(users, key=lambda u: u.id, reverse=True)

    async def get_all_users(start=None, size=None):
        start = start or 0
        return SimpleNamespace(users=ordered[start : start + size], total=len(ordered))

    return AsyncMock(side_effect=get_all_users)


def make_server(get_all_users):
    server = Server(Config())
    sdk = MagicMock()
    sdk.users.get_all_users = get_all_users
    server._Server__remnawave = sdk
    return server, sdk


def stream(server, **kwargs):
    context = MagicMock()
    reply = asyncio.run(server.StreamUsers(proto.StreamUsersRequest(**kwargs), context))
    return reply, context


def ids(reply):
    # Числового id в UserResponse нет (на панели 2.x идентификатор — uuid),
    # номер берём из username «u<id>».
    return [int(u.username[1:]) for u in reply.users]


def test_stream_filters_by_status_and_tag_after_cursor():
    users = [
        user(1, status="ACTIVE", tag="FREE"),
        user(2, status="ACTIVE", tag="FREE"),
        user(3, status="ACTIVE", tag="FREE"),
        user(4, status="EXPIRED", tag="FREE"),
        user(5, status="ACTIVE", tag="FREE"),
        user(6, status="ACTIVE"),
        user(7, status="ACTIVE", tag="FREE"),
    ]
    server, _ = make_server(panel(users))

    reply, context = stream(
        server, size=2, cursor=2, status=proto.UserStatus.ACTIVE, tag="FREE"
    )

    context.set_code.assert_not_called()
    assert ids(reply) == [3, 5]
    assert reply.has_more is True
    assert reply.next_cursor == 5
    assert reply.users[0].username == "u3"


def test_last_page_has_no_next_cursor():
    server, _ = make_server(panel([user(1), user(2), user(3)]))

    reply, context = stream(server)

    context.set_code.assert_not_called()
    assert ids(reply) == [1, 2, 3]
    assert reply.has_more is False
    assert not reply.HasField("next_cursor")


def test_exactly_size_left_is_last_page():
    server, _ = make_server(panel([user(1), user(2)]))
    reply, _ = stream(server, size=2)
    assert ids(reply) == [1, 2]
    assert reply.has_more is False
    assert not reply.HasField("next_cursor")


def test_zero_size_means_panel_default_250():
    server, _ = make_server(panel([user(n) for n in range(1, 252)]))
    reply, _ = stream(server)
    assert len(reply.users) == 250
    assert reply.has_more is True
    assert reply.next_cursor == 250


def test_status_zero_is_active_not_unset():
    # proto3: ACTIVE = 0, но поле optional — HasField отличает «ACTIVE» от «не задано».
    users = [user(1, status="ACTIVE"), user(2, status="EXPIRED")]
    server, _ = make_server(panel(users))

    only_active, _ = stream(server, status=proto.UserStatus.ACTIVE)
    everyone, _ = stream(server)

    assert ids(only_active) == [1]
    assert ids(everyone) == [1, 2]


def test_external_squad_filter():
    users = [
        user(1, externalSquadUuid=FREE_SQUAD),
        user(2),
        user(3, externalSquadUuid="11111111-1111-1111-1111-111111111111"),
    ]
    server, _ = make_server(panel(users))

    reply, context = stream(server, external_squad_uuid=FREE_SQUAD.upper())

    context.set_code.assert_not_called()
    assert ids(reply) == [1]


def test_empty_external_squad_means_not_set():
    server, _ = make_server(panel([user(1, externalSquadUuid=FREE_SQUAD), user(2)]))
    reply, _ = stream(server, external_squad_uuid="")
    assert ids(reply) == [1, 2]


def test_invalid_external_squad_is_invalid_argument():
    get_all_users = panel([user(1)])
    server, _ = make_server(get_all_users)
    _, context = stream(server, external_squad_uuid="not-a-uuid")
    context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
    get_all_users.assert_not_awaited()


@pytest.mark.parametrize("size", [1001, -1])
def test_page_size_outside_limits_is_invalid(size):
    get_all_users = panel([user(1)])
    server, _ = make_server(get_all_users)
    _, context = stream(server, size=size)
    context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
    get_all_users.assert_not_awaited()


def test_unknown_status_is_invalid():
    get_all_users = panel([user(1)])
    server, _ = make_server(get_all_users)
    _, context = stream(server, status=99)
    context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
    get_all_users.assert_not_awaited()


@pytest.mark.parametrize(
    "error, code",
    [
        (httpx.ConnectError("boom"), grpc.StatusCode.UNAVAILABLE),
        (RuntimeError("boom"), grpc.StatusCode.INTERNAL),
    ],
)
def test_panel_error_is_reported(error, code):
    server, _ = make_server(AsyncMock(side_effect=error))
    reply, context = stream(server, size=10)
    context.set_code.assert_called_once_with(code)
    assert len(reply.users) == 0


def test_error_on_second_panel_page_gives_no_partial_list(monkeypatch):
    # Неполный список хуже ошибки: rw-cleaner и user-notify по ошибке
    # откатываются на полный перебор, а неполный приняли бы за правду.
    monkeypatch.setattr(server_module, "PANEL_PAGE_SIZE", 2)
    first = SimpleNamespace(users=[user(4), user(3)], total=4)
    server, _ = make_server(AsyncMock(side_effect=[first, httpx.ReadTimeout("slow")]))
    reply, context = stream(server, size=10)
    context.set_code.assert_called_once_with(grpc.StatusCode.UNAVAILABLE)
    assert len(reply.users) == 0


def test_reads_every_panel_page(monkeypatch):
    monkeypatch.setattr(server_module, "PANEL_PAGE_SIZE", 3)
    get_all_users = panel([user(n) for n in range(1, 11)])
    server, _ = make_server(get_all_users)

    reply, _ = stream(server, size=1000)

    assert ids(reply) == list(range(1, 11))
    starts = [call.kwargs["start"] for call in get_all_users.await_args_list]
    assert starts == [0, 3, 6, 9]
    assert {call.kwargs["size"] for call in get_all_users.await_args_list} == {3}


def test_user_repeated_on_two_panel_pages_is_returned_once(monkeypatch):
    # Новый пользователь, созданный между запросами страниц, сдвигает offset:
    # последний с первой страницы приходит ещё раз на второй.
    monkeypatch.setattr(server_module, "PANEL_PAGE_SIZE", 2)
    pages = [
        SimpleNamespace(users=[user(4), user(3)], total=4),
        SimpleNamespace(users=[user(3), user(2)], total=5),
        SimpleNamespace(users=[user(1)], total=5),
        SimpleNamespace(users=[], total=5),
    ]
    server, _ = make_server(AsyncMock(side_effect=pages))
    reply, _ = stream(server, size=10)
    assert ids(reply) == [1, 2, 3, 4]


def test_full_stream_returns_every_matching_user_once(monkeypatch):
    """Цикл потребителя (user-notify, rw-cleaner): пока has_more, cursor =
    next_cursor. Каждый подходящий пользователь — ровно один раз, курсор растёт."""
    monkeypatch.setattr(server_module, "PANEL_PAGE_SIZE", 4)
    statuses = ["ACTIVE", "LIMITED", "ACTIVE", "EXPIRED", "DISABLED"]
    users = [user(n, status=statuses[n % len(statuses)]) for n in range(1, 26)]
    server, _ = make_server(panel(users))
    expected = [int(u.id) for u in users if u.status.value == "ACTIVE"]

    seen, cursor, cursors = [], None, []
    while True:
        kwargs = {"size": 3, "status": proto.UserStatus.ACTIVE}
        if cursor is not None:
            kwargs["cursor"] = cursor
        reply, context = stream(server, **kwargs)
        context.set_code.assert_not_called()
        seen.extend(ids(reply))
        if not reply.has_more:
            break
        cursors.append(reply.next_cursor)
        cursor = reply.next_cursor

    assert seen == expected
    assert cursors == sorted(set(cursors))


def test_status_change_between_pages_does_not_skip_users():
    """Keyset по id: если пользователь с уже отданной страницы сменил статус,
    следующая страница не сдвигается (при offset один пропал бы)."""
    users = {n: user(n, status="ACTIVE") for n in range(1, 6)}
    server, sdk = make_server(panel(list(users.values())))

    first, _ = stream(server, size=2, status=proto.UserStatus.ACTIVE)
    assert ids(first) == [1, 2]

    users[1] = user(1, status="EXPIRED")
    sdk.users.get_all_users = panel(list(users.values()))
    second, _ = stream(server, size=2, cursor=first.next_cursor, status=proto.UserStatus.ACTIVE)

    assert ids(second) == [3, 4]


def test_stream_logs_no_secrets(caplog):
    users = [user(n, tag="FREE") for n in range(1, 4)]
    server, _ = make_server(panel(users))
    with caplog.at_level(logging.DEBUG):
        stream(server, size=2, tag="FREE")
    assert "stream users" in caplog.text
    for u in users:
        assert u.short_uuid not in caplog.text
        assert u.trojan_password not in caplog.text
        assert u.ss_password not in caplog.text
        assert str(u.vless_uuid) not in caplog.text
    assert "test-token-secret" not in caplog.text


def test_response_carries_tag_and_external_squad():
    reply = dto_to_proto_user(user(1, tag="FREE", externalSquadUuid=FREE_SQUAD))
    assert reply.tag == "FREE"
    assert reply.external_squad_uuid == FREE_SQUAD
    plain = dto_to_proto_user(user(2))
    assert not plain.HasField("tag")
    assert not plain.HasField("external_squad_uuid")
