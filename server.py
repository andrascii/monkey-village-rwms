import os
import re
import grpc
import httpx
import orjson
import logging

import rwmanager_pb2 as proto
import rwmanager_pb2_grpc

from typing import Optional
from datetime import datetime, timezone
from google.protobuf.timestamp_pb2 import Timestamp
from pydantic import ValidationError

from remnawave import RemnawaveSDK
from remnawave.models import UserResponseDto

from remnawave.enums import UserStatus, TrafficLimitStrategy
from remnawave.exceptions import ApiError, NetworkError, NotFoundError
from remnawave.models import (
    CreateUserRequestDto,
    UpdateUserRequestDto,
    UserResponseDto,
    ActiveInternalSquadDto,
    HappCrypto,
    CreateNodeRequestDto,
    NodeConfigProfileRequestDto,
)

from config import Config

# Прод-панель не включает userUuid в элементы ответа
# /api/hwid/devices/{userUuid} (запрос и так сделан по uuid пользователя),
# а модель SDK 2.7.1 требует это поле строго — pydantic падал с
# ValidationError на каждом списке устройств. Поле нам не нужно, делаем
# его опциональным прямо в модели SDK (версия запинена в requirements).
from uuid import UUID as _UUID
from remnawave.models.hwid import (
    HwidDeviceDto as _HwidDeviceDto,
    GetUserHwidDevicesResponseDto as _GetHwidResp,
    DeleteUserHwidDeviceResponseDto as _DelHwidResp,
    CreateUserHwidDeviceResponseDto as _CreateHwidResp,
)

_HwidDeviceDto.model_fields["user_uuid"].default = None
_HwidDeviceDto.model_fields["user_uuid"].annotation = Optional[_UUID]
_HwidDeviceDto.model_rebuild(force=True)
# Родительские модели держат встроенную схему ребёнка — пересобираем и их
_GetHwidResp.model_rebuild(force=True)
_DelHwidResp.model_rebuild(force=True)
_CreateHwidResp.model_rebuild(force=True)

# Формат дат, который принимают эндпоинты /api/bandwidth-stats/* панели
STATS_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"
# GetUserDailyUsage: посуточная статистика пользователя (см. __user_usage_stats).
USER_USAGE_DATE_FORMAT = "%Y-%m-%d"
USER_USAGE_TOP_NODES = 20

# StreamUsers: размер страницы — как у /api/users/stream панели 3.x (на
# острове): не больше 1000, 0 — 250.
STREAM_MAX_SIZE = 1000
STREAM_DEFAULT_SIZE = 250
# GET /api/users панели 2.x отдаёт не больше 1000 пользователей за запрос.
PANEL_PAGE_SIZE = 1000


def from_proto_timestamp(ts: Timestamp) -> datetime:
    return ts.ToDatetime()


def to_ts(dt: Optional[datetime]) -> Optional[Timestamp]:
    if dt is None:
        return None

    dt = dt.replace(tzinfo=timezone.utc)
    ts = Timestamp()
    ts.FromDatetime(dt)
    return ts


def RemnawaveUserStatusToProto(status: UserStatus) -> proto.UserStatus:
    """
    Converts a Remnawave UserStatus to a UserStatus protobuf enum.
    """
    if status == UserStatus.ACTIVE:
        return proto.UserStatus.ACTIVE
    elif status == UserStatus.DISABLED:
        return proto.UserStatus.DISABLED
    elif status == UserStatus.LIMITED:
        return proto.UserStatus.LIMITED
    elif status == UserStatus.EXPIRED:
        return proto.UserStatus.EXPIRED
    else:
        raise ValueError(f"Invalid user status: {status}")


def RemnawaveTrafficLimitStrategyToProto(
    strategy: TrafficLimitStrategy,
) -> proto.TrafficLimitStrategy:
    """
    Converts a Remnawave TrafficLimitStrategy to a TrafficLimitStrategy protobuf enum.
    """
    if strategy == TrafficLimitStrategy.NO_RESET:
        return proto.TrafficLimitStrategy.NO_RESET
    elif strategy == TrafficLimitStrategy.DAY:
        return proto.TrafficLimitStrategy.DAY
    elif strategy == TrafficLimitStrategy.WEEK:
        return proto.TrafficLimitStrategy.WEEK
    elif strategy == TrafficLimitStrategy.MONTH:
        return proto.TrafficLimitStrategy.MONTH
    elif strategy == TrafficLimitStrategy.MONTH_ROLLING:
        # Без этой ветки любой Get*/GetAllUsers по пользователю со
        # стратегией MONTH_ROLLING в панели падал с ValueError -> INTERNAL.
        return proto.TrafficLimitStrategy.MONTH_ROLLING
    else:
        raise ValueError(f"Invalid traffic limit strategy: {strategy}")


def ProtoTrafficLimitStrategyToRemnawave(
    strategy: proto.TrafficLimitStrategy,
) -> TrafficLimitStrategy:
    """
    Обратный маппинг: proto TrafficLimitStrategy -> enum SDK Remnawave.
    Неизвестное значение (например, от клиента с более новым proto)
    даёт ValueError, хендлеры переводят его в INVALID_ARGUMENT.
    """
    if strategy == proto.TrafficLimitStrategy.NO_RESET:
        return TrafficLimitStrategy.NO_RESET
    elif strategy == proto.TrafficLimitStrategy.DAY:
        return TrafficLimitStrategy.DAY
    elif strategy == proto.TrafficLimitStrategy.WEEK:
        return TrafficLimitStrategy.WEEK
    elif strategy == proto.TrafficLimitStrategy.MONTH:
        return TrafficLimitStrategy.MONTH
    elif strategy == proto.TrafficLimitStrategy.MONTH_ROLLING:
        return TrafficLimitStrategy.MONTH_ROLLING
    else:
        raise ValueError(f"Invalid traffic limit strategy: {strategy}")


def dto_to_proto_active_squad(
    squad: ActiveInternalSquadDto,
) -> proto.ActiveInternalSquad:
    return proto.ActiveInternalSquad(
        uuid=str(squad.uuid),
        name=squad.name,
    )


def dto_to_proto_happ(h: HappCrypto) -> proto.HappCrypto:
    return proto.HappCrypto(crypto_link=h.crypto_link)


def validation_summary(error: ValidationError) -> str:
    """Поля и типы ошибок pydantic без значений (input_value может быть
    паролем подписки)."""
    return "; ".join(
        f"{'.'.join(str(part) for part in item.get('loc', ()))}: {item.get('type')}"
        for item in error.errors(include_input=False, include_url=False)
    )


def safe_error_text(error: Exception) -> str:
    """Текст ошибки для лога и gRPC-деталей без значений полей: ошибка разбора
    pydantic (запроса или ОТВЕТА панели — там ключи подписки, short_uuid)
    сводится к полям и типам ошибок. Остальные исключения — как раньше (repr)."""
    if isinstance(error, ValidationError):
        return f"{type(error).__name__}: {validation_summary(error)}"
    return repr(error)


def _non_empty(request, field: str):
    """Значение optional-строки запроса или None: и не заданное, и пустое поле
    в панель не уходят (пустой short_uuid / внешний отряд панель приняла бы
    как значение)."""
    if not request.HasField(field):
        return None
    value = getattr(request, field)
    return value or None


PROTO_TO_SDK_USER_STATUS = {
    proto.UserStatus.ACTIVE: UserStatus.ACTIVE,
    proto.UserStatus.DISABLED: UserStatus.DISABLED,
    proto.UserStatus.LIMITED: UserStatus.LIMITED,
    proto.UserStatus.EXPIRED: UserStatus.EXPIRED,
}


def stream_page(
    users: list[UserResponseDto],
    *,
    size: int,
    cursor: int | None,
    status: UserStatus | None,
    tag: str | None,
    external_squad_uuid: _UUID | None,
) -> tuple[list[UserResponseDto], bool]:
    """Страница StreamUsers из полного списка панели: подходящие под фильтры
    пользователи с id > cursor по возрастанию id, не больше size. Второе
    значение — есть ли подходящие после страницы (has_more)."""
    matched = sorted(
        (
            user
            for user in users
            if (cursor is None or user.id > cursor)
            and (status is None or user.status == status)
            and (tag is None or user.tag == tag)
            and (
                external_squad_uuid is None
                or user.external_squad_uuid == external_squad_uuid
            )
        ),
        key=lambda user: user.id,
    )
    return matched[:size], len(matched) > size


def dto_to_proto_user(user: UserResponseDto) -> proto.UserResponse:
    """
    Converts a UserResponseDto to a UserResponse protobuf message.
    """

    response = proto.UserResponse(
        uuid=str(user.uuid),
        short_uuid=user.short_uuid,
        username=user.username,
        used_traffic_bytes=user.used_traffic_bytes,
        lifetime_used_traffic_bytes=user.lifetime_used_traffic_bytes,
        # В remnawave SDK >=2.8.0 traffic_limit_bytes стал float, а в proto это
        # int64 — без явного int() присвоение падает с TypeError (инцидент
        # 2026-07-07). Каст корректен и для int из SDK <=2.7.x.
        traffic_limit_bytes=(
            int(user.traffic_limit_bytes)
            if user.traffic_limit_bytes is not None
            else None
        ),
        sub_last_user_agent=(
            user.sub_last_user_agent if user.sub_last_user_agent else None
        ),
        sub_last_opened_at=to_ts(user.sub_last_opened_at),
        expire_at=to_ts(user.expire_at),
        online_at=to_ts(user.online_at),
        sub_revoked_at=to_ts(user.sub_revoked_at),
        last_traffic_reset_at=to_ts(user.last_traffic_reset_at),
        trojan_password=user.trojan_password,
        vless_uuid=str(user.vless_uuid),
        ss_password=user.ss_password,
        description=user.description if user.description else None,
        telegram_id=user.telegram_id if user.telegram_id else None,
        email=user.email if user.email else None,
        hwid_device_limit=(
            user.hwid_device_limit if user.hwid_device_limit is not None else None
        ),
        subscription_url=user.subscription_url,
        first_connected=to_ts(user.first_connected),
        last_trigger_threshold=(
            user.last_trigger_threshold if user.last_trigger_threshold else None
        ),
        active_internal_squads=[
            dto_to_proto_active_squad(s) for s in user.active_internal_squads
        ],
        happ=dto_to_proto_happ(user.happ),
        created_at=to_ts(user.created_at),
        updated_at=to_ts(user.updated_at),
    )

    if user.status is not None:
        response.status = RemnawaveUserStatusToProto(user.status)

    if user.traffic_limit_strategy is not None:
        response.traffic_limit_strategy = RemnawaveTrafficLimitStrategyToProto(
            user.traffic_limit_strategy
        )

    if user.tag:
        response.tag = user.tag
    if user.external_squad_uuid:
        response.external_squad_uuid = str(user.external_squad_uuid)

    return response



# Формат short_uuid ссылки подписки Remnawave: base64url-алфавит. Длину
# держим свободной (панель позволяет задать свой), но разумной.
SHORT_UUID_RE = re.compile(r"[A-Za-z0-9_-]{6,64}")


def mask_short_uuid(short_uuid: str) -> str:
    """short_uuid — секрет подписки: в лог только первые 3 символа."""
    return (short_uuid[:3] + "…") if short_uuid else ""


def map_exception_to_grpc_code(e: Exception) -> grpc.StatusCode:
    """
    Единый маппинг исключений SDK Remnawave / httpx в gRPC-статусы.

    Ключевое требование: «панель временно недоступна» должна быть отличима
    от «ресурса не существует», иначе клиенты (бот, notifier, сайт)
    показывают «подписка закончилась» при живой подписке.

    - NOT_FOUND — только достоверный 404 от панели (ресурс действительно
      отсутствует).
    - UNAVAILABLE — транспортные сбои httpx (обрыв соединения, DNS,
      таймауты, TLS, обрыв протокола): SDK не оборачивает исключения
      httpx.AsyncClient.send(), они долетают сюда как есть. Сюда же —
      remnawave NetworkError / ApiError(status_code=0, NETWORK_ERROR),
      которым SDK оборачивает httpx.RequestError в _handle_response.
    - INVALID_ARGUMENT — ставится ЯВНО в хендлерах (невалидный статус,
      стратегия, отрицательный лимит, а также pydantic ValidationError при
      сборке DTO запроса — см. build_request_dto). Здесь его нет намеренно:
      SDK валидирует через pydantic и ОТВЕТЫ панели тоже, поэтому общая
      ветка по типу исключения выдавала бы «запрос невалиден, повтор не
      поможет» на уже применённую мутацию, ответ которой не разобрался.
    - INTERNAL — остальные ответы панели (500/502/429/401/409 и т.д.)
      и любые неожиданные исключения.
    """
    if isinstance(e, ApiError):
        # getattr — защита от неполно сконструированных ApiError
        # (например, в тестах через ApiError.__new__).
        status_code = getattr(e, "status_code", None)
        if status_code == 404 or isinstance(e, NotFoundError):
            return grpc.StatusCode.NOT_FOUND
        if isinstance(e, NetworkError) or status_code == 0:
            return grpc.StatusCode.UNAVAILABLE
        return grpc.StatusCode.INTERNAL
    # TimeoutException — подкласс TransportError, указан явно для ясности.
    if isinstance(e, (httpx.TransportError, httpx.TimeoutException)):
        return grpc.StatusCode.UNAVAILABLE
    return grpc.StatusCode.INTERNAL


def user_daily_usage_to_proto(stats) -> proto.GetUserDailyUsageResponse:
    """Ответ GET /api/bandwidth-stats/users/{id} → дни, сумма за день, ноды.

    categories — даты, sparkline_data — трафик за каждую дату по всем нодам,
    series — по ноде массив data той же длины. Ряд, длина которого не
    совпадает с датами, пропускается: сдвинутые дни дали бы неверный отчёт.
    """
    data = getattr(stats, "root", stats)
    dates = [str(d) for d in (getattr(data, "categories", None) or [])]
    totals = [int(v) for v in (getattr(data, "sparkline_data", None) or [])]
    response = proto.GetUserDailyUsageResponse()
    if len(totals) != len(dates):
        return response
    response.dates.extend(dates)
    response.daily_bytes.extend(totals)
    for series in getattr(data, "series", None) or []:
        values = [int(v) for v in (getattr(series, "data", None) or [])]
        if len(values) != len(dates):
            continue
        response.nodes.append(
            proto.UserNodeDailyUsage(node_name=str(series.name), daily_bytes=values)
        )
    return response


def dto_to_proto_hwid_device(d) -> proto.HwidDevice:
    dev = proto.HwidDevice(hwid=d.hwid)
    if d.platform is not None:
        dev.platform = d.platform
    if d.os_version is not None:
        dev.os_version = d.os_version
    if d.device_model is not None:
        dev.device_model = d.device_model
    if d.user_agent is not None:
        dev.user_agent = d.user_agent
    if d.created_at is not None:
        dev.created_at.CopyFrom(to_ts(d.created_at.replace(tzinfo=None)))
    if d.updated_at is not None:
        dev.updated_at.CopyFrom(to_ts(d.updated_at.replace(tzinfo=None)))
    return dev


class Server(rwmanager_pb2_grpc.RwManager):
    def __init__(self, config: Config):
        super().__init__()
        self.__config = config
        self.__logger = logging.getLogger(self.__class__.__name__)

        # Токен панели в лог не пишем: это секрет с полным доступом
        # к подпискам (Remnawave Safety Rules / Logging).
        self.__logger.info("remnawave base url: %s", self.__config.base_url)

        self.__remnawave = RemnawaveSDK(
            base_url=self.__config.base_url, token=self.__config.token
        )

    def _fail(
        self,
        context: grpc.aio.ServicerContext,
        operation: str,
        e: Exception,
        *,
        not_found_expected: bool = False,
    ):
        """
        Единообразно завершает RPC при ошибке: логирует, ставит gRPC-статус
        по map_exception_to_grpc_code и детали без секретов.

        not_found_expected=True — для поисковых RPC (GetUserBy*): отсутствие
        подписки в панели там штатный исход (по нему бот/сайт создают новую
        подписку), поэтому NOT_FOUND пишется в INFO, а не в ERROR и не
        поднимает алерты в Grafana. GRPC-статус при этом не меняется.
        """
        code = map_exception_to_grpc_code(e)
        # Ошибка разбора ответа панели SDK (pydantic) несёт значения полей —
        # shortUuid, пароли: в лог и детали только поля и типы ошибок.
        text = safe_error_text(e)
        if not_found_expected and code == grpc.StatusCode.NOT_FOUND:
            self.__logger.info("%s: %s: %s", operation, code.name, text)
        else:
            self.__logger.error("%s: %s: %s", operation, code.name, text)
        context.set_code(code)
        context.set_details(f"{operation}: {text}")

    async def GetUserByUuid(
        self, request: proto.GetUserByUuidRequest, context: grpc.aio.ServicerContext
    ) -> proto.UserResponse:
        try:
            user = await self.__remnawave.users.get_user_by_uuid(request.uuid)
            return dto_to_proto_user(user)
        except Exception as e:
            self._fail(context, "failed to get user by uuid", e, not_found_expected=True)
            return proto.UserResponse()

    async def GetUserByShortUuid(
        self, request: proto.GetUserByShortUuidRequest, context: grpc.aio.ServicerContext
    ) -> proto.UserResponse:
        """Только чтение: GET /api/users/by-short-uuid/{shortUuid}. short_uuid —
        секрет подписки: в логах и gRPC-деталях он замаскирован."""
        short_uuid = (request.short_uuid or "").strip()
        operation = "failed to get user by short uuid"
        if not SHORT_UUID_RE.fullmatch(short_uuid):
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(f"{operation}: invalid short_uuid")
            return proto.UserResponse()
        try:
            user = await self.__remnawave.users.get_user_by_short_uuid(short_uuid)
            return dto_to_proto_user(user)
        except Exception as e:
            code = map_exception_to_grpc_code(e)
            text = repr(e).replace(short_uuid, mask_short_uuid(short_uuid))
            if code == grpc.StatusCode.NOT_FOUND:
                self.__logger.info("%s: %s: %s", operation, code.name, text)
            else:
                self.__logger.error("%s: %s: %s", operation, code.name, text)
            context.set_code(code)
            context.set_details(f"{operation}: {text}")
            return proto.UserResponse()

    async def GetUserByUsername(
        self, request: proto.GetUserByUsernameRequest, context: grpc.aio.ServicerContext
    ) -> proto.UserResponse:
        try:
            user = await self.__remnawave.users.get_user_by_username(request.username)
            return dto_to_proto_user(user)
        except Exception as e:
            self._fail(context, "failed to get user by username", e, not_found_expected=True)
            return proto.UserResponse()

    async def GetUserById(
        self, request: proto.GetUserByIdRequest, context: grpc.aio.ServicerContext
    ) -> proto.UserResponse:
        try:
            user = await self.__remnawave.users.get_user_by_id(str(request.id))
            return dto_to_proto_user(user)
        except Exception as e:
            self._fail(context, "failed to get user by id", e, not_found_expected=True)
            return proto.UserResponse()

    async def AddUser(
        self, request: proto.AddUserRequest, context: grpc.aio.ServicerContext
    ) -> proto.UserResponse:
        try:
            self.__logger.info(f"adding user {request.username}")

            if request.status == proto.UserStatus.ACTIVE:
                status = UserStatus.ACTIVE
            elif request.status == proto.UserStatus.DISABLED:
                status = UserStatus.DISABLED
            elif request.status == proto.UserStatus.LIMITED:
                status = UserStatus.LIMITED
            elif request.status == proto.UserStatus.EXPIRED:
                status = UserStatus.EXPIRED
            else:
                self.__logger.error(f"invalid user status: {request.status}")
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(f"invalid user status: {request.status}")
                return proto.UserResponse()

            # Незаданная стратегия в proto3 читается как 0 = NO_RESET — при
            # создании это допустимо и совпадает с дефолтом DTO SDK.
            try:
                traffic_limit_strategy = ProtoTrafficLimitStrategyToRemnawave(
                    request.traffic_limit_strategy
                )
            except ValueError:
                self.__logger.error(
                    f"invalid traffic limit strategy: {request.traffic_limit_strategy}"
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(
                    f"invalid traffic limit strategy: {request.traffic_limit_strategy}"
                )
                return proto.UserResponse()

            if (
                request.HasField("traffic_limit_bytes")
                and request.traffic_limit_bytes < 0
            ):
                self.__logger.error(
                    f"invalid traffic limit bytes: {request.traffic_limit_bytes}"
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(
                    f"invalid traffic limit bytes: {request.traffic_limit_bytes}"
                )
                return proto.UserResponse()

            try:
                create_dto = CreateUserRequestDto(
                    username=request.username,
                    email=request.email if request.HasField("email") else None,
                    telegram_id=(
                        request.telegram_id if request.HasField("telegram_id") else None
                    ),
                    expire_at=from_proto_timestamp(request.expire_at),
                    # Message-поля proto3 всегда truthy, поэтому проверка
                    # `if request.created_at` истинна и для незаданного поля,
                    # а ToDatetime() тогда даёт 1970-01-01. Только HasField
                    # отличает «не передано» от «передано».
                    created_at=(
                        from_proto_timestamp(request.created_at)
                        if request.HasField("created_at")
                        else None
                    ),
                    status=status,
                    traffic_limit_strategy=traffic_limit_strategy,
                    # Лимит трафика при создании (антиабьюз пробных подписок):
                    # только при явно заданном поле, иначе панель создаёт
                    # подписку без лимита, как раньше.
                    traffic_limit_bytes=(
                        request.traffic_limit_bytes
                        if request.HasField("traffic_limit_bytes")
                        else None
                    ),
                    description=(
                        request.description if request.HasField("description") else None
                    ),
                    tag=request.tag if request.HasField("tag") else None,
                    # Именно snake_case имя поля DTO: у SDK на поле навешан
                    # serialization_alias="hwidDeviceLimit", который работает
                    # только при сериализации; kwarg hwidDeviceLimit пайдантик
                    # молча игнорирует (extra='ignore') и лимит терялся.
                    hwid_device_limit=(
                        request.hwid_device_limit
                        if request.HasField("hwid_device_limit")
                        else None
                    ),
                    last_traffic_reset_at=(
                        from_proto_timestamp(request.last_traffic_reset_at)
                        if request.HasField("last_traffic_reset_at")
                        else None
                    ),
                    active_internal_squads=list(request.active_internal_squads),
                    # Восстановление из архива: та же ссылка и те же ключи.
                    # Не заданы — панель генерирует новые, как раньше.
                    short_uuid=_non_empty(request, "short_uuid"),
                    vless_uuid=_non_empty(request, "vless_uuid"),
                    trojan_password=_non_empty(request, "trojan_password"),
                    ss_password=_non_empty(request, "ss_password"),
                    external_squad_uuid=_non_empty(request, "external_squad_uuid"),
                )
            except ValidationError as e:
                # Запрос собран вызывающим кодом неверно (например, email не
                # проходит EmailStr): панели он НЕ отправлялся, повтор с тем же
                # запросом не пройдёт никогда. Отвечаем INVALID_ARGUMENT, чтобы
                # клиент мог отличить это от «панель временно недоступна».
                # Ветка стоит только вокруг сборки DTO ЗАПРОСА: SDK валидирует
                # через pydantic и ОТВЕТЫ панели, а там та же ошибка означала бы
                # уже применённую мутацию — её хоронить нельзя.
                # Без значений полей: pydantic кладёт input_value в текст ошибки,
                # а в запросе могут быть ключи подписки (восстановление из архива).
                self.__logger.error(
                    "add user request is invalid: %s", validation_summary(e)
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(
                    f"add user request is invalid: {validation_summary(e)}"
                )
                return proto.UserResponse()

            created_user = await self.__remnawave.users.create_user(create_dto)

            # Полный дамп юзера в лог запрещён: он содержит trojanPassword,
            # ssPassword и vlessUuid — рабочие ключи подписки. Пишем только
            # факт восстановления прежней ссылки, без значений.
            self.__logger.info(
                "user created: username=%s uuid=%s expire_at=%s status=%s "
                "traffic_limit_bytes=%s traffic_limit_strategy=%s "
                "restored_credentials=%s",
                created_user.username,
                created_user.uuid,
                created_user.expire_at,
                created_user.status,
                created_user.traffic_limit_bytes,
                created_user.traffic_limit_strategy,
                _non_empty(request, "short_uuid") is not None,
            )
            return dto_to_proto_user(created_user)
        except Exception as e:
            self._fail(context, "add user operation failed", e)
            return proto.UserResponse()

    async def DeleteUser(
        self,
        request: proto.DeleteUserRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.DeleteUserResponse:
        try:
            self.__logger.info(f"delete user {request.uuid}")
            response = await self.__remnawave.users.delete_user(request.uuid)
            return proto.DeleteUserResponse(is_deleted=response.is_deleted)
        except Exception as e:
            self._fail(context, "delete user operation failed", e)
            return proto.DeleteUserResponse(is_deleted=False)

    async def UpdateUser(
        self,
        request: proto.UpdateUserRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.UserResponse:
        try:
            self.__logger.info(f"update user {request.uuid}")

            if request.status == proto.UserStatus.ACTIVE:
                status = UserStatus.ACTIVE
            elif request.status == proto.UserStatus.DISABLED:
                status = UserStatus.DISABLED
            elif request.status == proto.UserStatus.LIMITED:
                status = UserStatus.LIMITED
            elif request.status == proto.UserStatus.EXPIRED:
                status = UserStatus.EXPIRED
            else:
                self.__logger.error(f"invalid user status: {request.status}")
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(f"invalid user status: {request.status}")
                return proto.UserResponse()

            # Стратегия сброса — только если поле явно задано. Раньше она
            # передавалась всегда, и незаданное поле (0 = NO_RESET в proto3)
            # перезаписывало стратегию в панели при каждом продлении.
            traffic_limit_strategy = None
            if request.HasField("traffic_limit_strategy"):
                try:
                    traffic_limit_strategy = ProtoTrafficLimitStrategyToRemnawave(
                        request.traffic_limit_strategy
                    )
                except ValueError:
                    self.__logger.error(
                        f"invalid traffic limit strategy: {request.traffic_limit_strategy}"
                    )
                    context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                    context.set_details(
                        f"invalid traffic limit strategy: {request.traffic_limit_strategy}"
                    )
                    return proto.UserResponse()

            if (
                request.HasField("traffic_limit_bytes")
                and request.traffic_limit_bytes < 0
            ):
                self.__logger.error(
                    f"invalid traffic limit bytes: {request.traffic_limit_bytes}"
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(
                    f"invalid traffic limit bytes: {request.traffic_limit_bytes}"
                )
                return proto.UserResponse()

            try:
                update_dto = UpdateUserRequestDto(
                    uuid=request.uuid,
                    status=status if request.HasField("status") else None,
                    traffic_limit_bytes=(
                        request.traffic_limit_bytes
                        if request.HasField("traffic_limit_bytes")
                        else None
                    ),
                    # None (поле не задано) exclude_none убирает из PATCH,
                    # стратегия в панели остаётся прежней.
                    traffic_limit_strategy=traffic_limit_strategy,
                    expire_at=(
                        from_proto_timestamp(request.expire_at)
                        if request.HasField("expire_at")
                        else None
                    ),
                    last_traffic_reset_at=(
                        from_proto_timestamp(request.last_traffic_reset_at)
                        if request.HasField("last_traffic_reset_at")
                        else None
                    ),
                    description=(
                        request.description if request.HasField("description") else None
                    ),
                    tag=request.tag if request.HasField("tag") else None,
                    telegram_id=(
                        request.telegram_id if request.HasField("telegram_id") else None
                    ),
                    email=request.email if request.HasField("email") else None,
                    hwid_device_limit=(
                        request.hwid_device_limit
                        if request.HasField("hwid_device_limit")
                        else None
                    ),
                    # У repeated-полей proto3 нет признака "не задано": пустой список
                    # означает, что вызывающий сквады не передал. Передаём None, чтобы
                    # exclude_none убрал поле из PATCH и панель не стёрла сквады.
                    # Стереть все сквады через UpdateUser нельзя (и не требуется).
                    active_internal_squads=(
                        list(request.active_internal_squads)
                        if request.active_internal_squads
                        else None
                    ),
                    # Внешний отряд (бесплатный тариф ↔ платный). Не задан или
                    # пустой — поле не уходит в PATCH, отряд не меняется.
                    external_squad_uuid=_non_empty(request, "external_squad_uuid"),
                )
            except ValidationError as e:
                # Запрос собран вызывающим кодом неверно (например, email не
                # проходит EmailStr): панели он НЕ отправлялся, повтор с тем же
                # запросом не пройдёт никогда. Отвечаем INVALID_ARGUMENT, чтобы
                # клиент мог отличить это от «панель временно недоступна».
                # Ветка стоит только вокруг сборки DTO ЗАПРОСА: SDK валидирует
                # через pydantic и ОТВЕТЫ панели, а там та же ошибка означала бы
                # уже применённую мутацию — её хоронить нельзя.
                # Без значений полей: pydantic кладёт input_value в текст ошибки.
                self.__logger.error(
                    "update user request is invalid: %s", validation_summary(e)
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(
                    f"update user request is invalid: {validation_summary(e)}"
                )
                return proto.UserResponse()

            updated_user = await self.__remnawave.users.update_user(update_dto)

            # Полный дамп юзера в лог запрещён: он содержит trojanPassword,
            # ssPassword и vlessUuid — рабочие ключи подписки.
            self.__logger.info(
                "user updated: username=%s uuid=%s expire_at=%s status=%s "
                "traffic_limit_bytes=%s traffic_limit_strategy=%s",
                updated_user.username,
                updated_user.uuid,
                updated_user.expire_at,
                updated_user.status,
                updated_user.traffic_limit_bytes,
                updated_user.traffic_limit_strategy,
            )
            return dto_to_proto_user(updated_user)
        except Exception as e:
            self._fail(context, "update user operation failed", e)
            return proto.UserResponse()

    async def GetAllUsers(
        self, request: proto.GetAllUsersRequest, context: grpc.aio.ServicerContext
    ) -> proto.GetAllUsersReply:
        try:
            all_users = await self.__remnawave.users.get_all_users(
                request.offset, request.count
            )
            response = proto.GetAllUsersReply(total=all_users.total)

            proto_user_list: list[proto.UserResponse] = [
                dto_to_proto_user(user) for user in all_users.users
            ]

            response.users.extend(proto_user_list)
            return response
        except Exception as e:
            self._fail(context, "failed to get all users", e)
            return proto.GetAllUsersReply()

    async def StreamUsers(
        self, request: proto.StreamUsersRequest, context: grpc.aio.ServicerContext
    ) -> proto.StreamUsersReply:
        """Страница пользователей по курсору (keyset по id): только с нужным
        статусом / тегом / внешним отрядом. Следующая страница — с
        cursor=next_cursor, пока has_more.

        Контракт тот же, что на острове, но у панели 2.x нет
        GET /api/users/stream (в 2.8 он появился, но без фильтров), а SDK
        2.7.1 его не оборачивает. Поэтому каждый вызов читает всех
        пользователей панели через GET /api/users (как GetAllUsers, страницами
        по 1000), фильтрует и сортирует по id здесь (stream_page). Курсор —
        id, поэтому смена статуса или новые пользователи между вызовами
        следующую страницу не сдвигают."""
        status = None
        if request.HasField("status"):
            status = PROTO_TO_SDK_USER_STATUS.get(request.status)
            if status is None:
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(f"invalid user status: {request.status}")
                return proto.StreamUsersReply()
        if request.size < 0 or request.size > STREAM_MAX_SIZE:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(f"invalid page size: {request.size}")
            return proto.StreamUsersReply()
        external_squad_uuid = _non_empty(request, "external_squad_uuid")
        if external_squad_uuid is not None:
            try:
                external_squad_uuid = _UUID(external_squad_uuid)
            except ValueError:
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details("invalid external_squad_uuid")
                return proto.StreamUsersReply()
        size = request.size or STREAM_DEFAULT_SIZE
        cursor = request.cursor if request.HasField("cursor") else None
        tag = request.tag if request.HasField("tag") else None

        try:
            users = await self.__all_panel_users()
            page, has_more = stream_page(
                users,
                size=size,
                cursor=cursor,
                status=status,
                tag=tag,
                external_squad_uuid=external_squad_uuid,
            )
            response = proto.StreamUsersReply(has_more=has_more)
            if has_more:
                response.next_cursor = int(page[-1].id)
            response.users.extend(dto_to_proto_user(user) for user in page)
            self.__logger.info(
                "stream users: size=%s cursor=%s status=%s tag=%s "
                "external_squad=%s panel_users=%s returned=%s has_more=%s",
                size,
                cursor,
                status,
                tag,
                external_squad_uuid,
                len(users),
                len(page),
                has_more,
            )
            return response
        except Exception as e:  # noqa: BLE001 - любой сбой → gRPC-статус через _fail
            self._fail(context, "failed to stream users", e)
            return proto.StreamUsersReply()

    async def __all_panel_users(self) -> list[UserResponseDto]:
        """Все пользователи панели: GET /api/users страницами по PANEL_PAGE_SIZE
        (offset). Если между запросами страниц создали пользователя, offset
        сдвигается и пользователь с края страницы приходит дважды — повтор по
        id отбрасывается. Ошибка любой страницы — исключение, а не неполный
        список."""
        by_id: dict[int, UserResponseDto] = {}
        start = 0
        while True:
            page = await self.__remnawave.users.get_all_users(
                start=start, size=PANEL_PAGE_SIZE
            )
            for user in page.users:
                by_id[user.id] = user
            start += len(page.users)
            if not page.users or start >= page.total:
                return list(by_id.values())

    async def GetInbounds(
        self, request: proto.Empty, context: grpc.aio.ServicerContext
    ) -> proto.GetInboundsResponse:
        try:
            inbounds = await self.__remnawave.inbounds.get_inbounds()
            return proto.GetInboundsResponse(inbounds=inbounds)
        except Exception as e:
            self._fail(context, "failed to get inbounds", e)
            return proto.GetInboundsResponse()

    @staticmethod
    def _dto_to_proto_node(node) -> proto.Node:
        # config_profile обязателен в DTO панели, но getattr оставлен для
        # обратной совместимости тестов и старых версий SDK.
        config_profile = getattr(node, "config_profile", None)
        profile_uuid = (
            str(config_profile.active_config_profile_uuid)
            if config_profile is not None
            and config_profile.active_config_profile_uuid is not None
            else None
        )
        inbound_uuids = (
            [str(inbound.uuid) for inbound in config_profile.active_inbounds]
            if config_profile is not None
            else []
        )
        return proto.Node(
            uuid=str(node.uuid),
            name=node.name,
            address=node.address,
            is_connected=node.is_connected,
            is_disabled=node.is_disabled,
            country_code=node.country_code,
            config_profile_uuid=profile_uuid,
            active_inbound_uuids=inbound_uuids,
        )

    async def GetNodes(
        self, request: proto.Empty, context: grpc.aio.ServicerContext
    ) -> proto.GetNodesResponse:
        try:
            nodes = await self.__remnawave.nodes.get_all_nodes()
            return proto.GetNodesResponse(
                nodes=[self._dto_to_proto_node(node) for node in nodes]
            )
        except Exception as e:
            self._fail(context, "failed to get nodes", e)
            return proto.GetNodesResponse()


    async def GetUserHwidDevices(
        self,
        request: proto.GetUserHwidDevicesRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.GetUserHwidDevicesResponse:
        try:
            resp = await self.__remnawave.hwid.get_hwid_user(request.user_uuid)
            self.__logger.info(
                "hwid devices listed: user=%s total=%s",
                request.user_uuid,
                int(resp.total),
            )
            return proto.GetUserHwidDevicesResponse(
                total=int(resp.total),
                devices=[dto_to_proto_hwid_device(d) for d in resp.devices],
            )
        except Exception as e:
            self._fail(
                context, f"failed to get hwid devices for {request.user_uuid}", e
            )
            return proto.GetUserHwidDevicesResponse()

    async def DeleteUserHwidDevice(
        self,
        request: proto.DeleteUserHwidDeviceRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.DeleteUserHwidDeviceResponse:
        try:
            from remnawave.models import HWIDDeleteRequest

            resp = await self.__remnawave.hwid.delete_hwid_to_user(
                HWIDDeleteRequest(user_uuid=request.user_uuid, hwid=request.hwid)
            )
            self.__logger.info(
                "hwid device deleted: user=%s hwid=%s left=%s",
                request.user_uuid,
                request.hwid,
                int(resp.total),
            )
            return proto.DeleteUserHwidDeviceResponse(
                total=int(resp.total),
                devices=[dto_to_proto_hwid_device(d) for d in resp.devices],
            )
        except Exception as e:
            self._fail(
                context,
                f"failed to delete hwid device {request.hwid} "
                f"for {request.user_uuid}",
                e,
            )
            return proto.DeleteUserHwidDeviceResponse()

    async def RevokeUserSubscription(
        self,
        request: proto.RevokeUserSubscriptionRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.UserResponse:
        """Перевыпуск подписки по явному действию владельца в кабинете.

        Тело запроса к панели пустое: она сама генерирует новый short_uuid и
        новые credentials (vless uuid / trojan / ss). Срок, статус, сквады и
        лимиты не меняются. Логируем uuid и смену short_uuid — без ссылок.
        """
        if not request.uuid:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("uuid is required")
            return proto.UserResponse()
        try:
            user = await self.__remnawave.users.revoke_user_subscription(
                request.uuid
            )
            self.__logger.info(
                "subscription revoked by owner: uuid=%s short_uuid=%s revoked_at=%s",
                request.uuid,
                user.short_uuid,
                user.sub_revoked_at,
            )
            return dto_to_proto_user(user)
        except Exception as e:
            self._fail(context, f"failed to revoke subscription {request.uuid}", e)
            return proto.UserResponse()

    async def ResetUserTraffic(
        self,
        request: proto.ResetUserTrafficRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.UserResponse:
        """Сброс использованного трафика (переход на бесплатный тариф):
        POST /api/users/{uuid}/actions/reset-traffic панели. Срок, статус
        (кроме LIMITED → ACTIVE), отряды, лимит и ключи панель не меняет.
        Логируем uuid, username и статус — без ссылок и ключей."""
        if not request.uuid:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("uuid is required")
            return proto.UserResponse()
        try:
            user = await self.__remnawave.users.reset_user_traffic(request.uuid)
            self.__logger.info(
                "user traffic reset: uuid=%s username=%s status=%s",
                request.uuid,
                user.username,
                user.status,
            )
            return dto_to_proto_user(user)
        except Exception as e:  # noqa: BLE001 - любой сбой → gRPC-статус через _fail
            self._fail(context, f"failed to reset traffic of {request.uuid}", e)
            return proto.UserResponse()

    async def GetHwidSettings(
        self, request: proto.Empty, context: grpc.aio.ServicerContext
    ) -> proto.GetHwidSettingsResponse:
        try:
            settings = await self.__remnawave.subscriptions_settings.get_settings()
            hwid = settings.hwid_settings
            if hwid is None:
                self.__logger.info("hwid settings requested: panel has none")
                return proto.GetHwidSettingsResponse(enabled=False)
            self.__logger.info(
                "hwid settings requested: enabled=%s fallback_limit=%s",
                hwid.enabled,
                hwid.fallback_device_limit,
            )
            return proto.GetHwidSettingsResponse(
                enabled=hwid.enabled,
                fallback_device_limit=hwid.fallback_device_limit,
            )
        except Exception as e:
            self._fail(context, "failed to get hwid settings", e)
            return proto.GetHwidSettingsResponse()

    async def GetNodeSecret(
        self, request: proto.Empty, context: grpc.aio.ServicerContext
    ) -> proto.GetNodeSecretResponse:
        try:
            key = await self.__remnawave.keygen.generate_key()
            # Сам ключ в лог не пишем: это секрет, которым нода
            # аутентифицируется в панели.
            self.__logger.info("node secret key issued")
            return proto.GetNodeSecretResponse(secret_key=key.pub_key)
        except Exception as e:
            self._fail(context, "failed to get node secret", e)
            return proto.GetNodeSecretResponse()

    async def CreateNode(
        self, request: proto.CreateNodeRequest, context: grpc.aio.ServicerContext
    ) -> proto.Node:
        try:
            self.__logger.info(
                "create node: name=%s address=%s port=%s profile=%s",
                request.name,
                request.address,
                request.port,
                request.config_profile_uuid,
            )
            # Идемпотентность: повтор запроса (ретрай сайта после сбоя) не
            # должен плодить дубликаты — существующая нода возвращается как
            # есть и никогда не пересоздаётся (Remnawave Safety Rules).
            existing_nodes = await self.__remnawave.nodes.get_all_nodes()
            for node in existing_nodes:
                if node.name == request.name or node.address == request.address:
                    self.__logger.info(
                        "create node: already exists uuid=%s name=%s address=%s",
                        node.uuid,
                        node.name,
                        node.address,
                    )
                    return self._dto_to_proto_node(node)

            created = await self.__remnawave.nodes.create_node(
                CreateNodeRequestDto(
                    name=request.name,
                    address=request.address,
                    port=request.port,
                    country_code=(
                        request.country_code
                        if request.HasField("country_code")
                        else "XX"
                    ),
                    config_profile=NodeConfigProfileRequestDto(
                        activeConfigProfileUuid=request.config_profile_uuid,
                        activeInbounds=list(request.inbound_uuids),
                    ),
                )
            )
            self.__logger.info(
                "node created: uuid=%s name=%s address=%s",
                created.uuid,
                created.name,
                created.address,
            )
            return self._dto_to_proto_node(created)
        except Exception as e:
            self._fail(context, "failed to create node", e)
            return proto.Node()

    async def GetNodeUsersUsage(
        self,
        request: proto.GetNodeUsersUsageRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.GetNodeUsersUsageResponse:
        try:
            self.__logger.info(
                "get node users usage: node=%s start=%s end=%s",
                request.node_uuid,
                request.start.ToDatetime(),
                request.end.ToDatetime(),
            )
            rows = (
                await self.__remnawave.bandwidthstats.get_node_users_usage_legacy_stats(
                    uuid=request.node_uuid,
                    start=request.start.ToDatetime().strftime(STATS_DATE_FORMAT),
                    end=request.end.ToDatetime().strftime(STATS_DATE_FORMAT),
                )
            )
            return proto.GetNodeUsersUsageResponse(
                items=[
                    proto.NodeUserUsage(
                        user_uuid=str(row.user_uuid),
                        username=row.username,
                        total_bytes=row.total,
                        date=row.date,
                    )
                    for row in rows
                ]
            )
        except Exception as e:
            self._fail(context, "failed to get node users usage", e)
            return proto.GetNodeUsersUsageResponse()

    async def GetUserDailyUsage(
        self,
        request: proto.GetUserDailyUsageRequest,
        context: grpc.aio.ServicerContext,
    ) -> proto.GetUserDailyUsageResponse:
        try:
            start = request.start.ToDatetime()
            end = request.end.ToDatetime()
            self.__logger.info(
                "get user daily usage: username=%s start=%s end=%s",
                request.username,
                start,
                end,
            )
            # Панель 2.x: эндпоинт по uuid пользователя, поэтому сначала карточка.
            user = await self.__remnawave.users.get_user_by_username(request.username)
            stats = await self.__user_usage_stats(str(user.uuid), start, end)
            return user_daily_usage_to_proto(stats)
        except Exception as e:
            self._fail(context, "failed to get user daily usage", e, not_found_expected=True)
            return proto.GetUserDailyUsageResponse()

    async def __user_usage_stats(self, user_uuid: str, start: datetime, end: datetime):
        """GET /api/bandwidth-stats/users/{uuid}. Даты сначала как YYYY-MM-DD
        (статистика посуточная, так их принимает панель 3.x); если панель
        2.x отвергнет формат (ApiError), второй раз — ISO-datetime, как у
        legacy-эндпоинтов (STATS_DATE_FORMAT)."""
        stats_api = self.__remnawave.bandwidthstats
        try:
            return await stats_api.get_stats_user_usage(
                uuid=user_uuid,
                top_nodes_limit=USER_USAGE_TOP_NODES,
                start=start.strftime(USER_USAGE_DATE_FORMAT),
                end=end.strftime(USER_USAGE_DATE_FORMAT),
            )
        except ApiError:
            return await stats_api.get_stats_user_usage(
                uuid=user_uuid,
                top_nodes_limit=USER_USAGE_TOP_NODES,
                start=start.strftime(STATS_DATE_FORMAT),
                end=end.strftime(STATS_DATE_FORMAT),
            )
