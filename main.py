import grpc
import asyncio
import logging
import rwmanager_pb2_grpc

from config import Config
from server import Server
from common.setup_logger import setup_logger

logger = logging.getLogger(__name__)


# httpx/httpcore на INFO пишут полный URL каждого запроса к панели, в том
# числе GET /api/users/by-short-uuid/<полный short_uuid> — а short_uuid
# секрет подписки (перенос с острова 2026-11-18). Ошибки (WARNING+) остаются.
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def quiet_http_client_loggers() -> None:
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


async def main(config: Config):
    try:
        listen_addr = f"[::]:{config.grpc_port}"

        options = [("grpc.max_message_length", 300 * 1024 * 1024)]
        server = grpc.aio.server(options=options)
        server.add_insecure_port(listen_addr)
        rwmanager_pb2_grpc.add_RwManagerServicer_to_server(
            Server(config=config), server
        )

        logging.info(f"server will listen on {listen_addr}")

        await server.start()
        await server.wait_for_termination()
    except (asyncio.CancelledError, KeyboardInterrupt):
        logging.info("received shutdown signal")
        await server.stop(0)

    except Exception as e:
        logging.info(f"error occurred during processing: {e}")
        await server.stop(0)


if __name__ == "__main__":
    config = Config()

    log_level = logging.INFO

    if config.log_level.lower() == "debug":
        log_level = logging.DEBUG
    if config.log_level.lower() == "info":
        log_level = logging.INFO
    if config.log_level.lower() == "warning":
        log_level = logging.WARN
    if config.log_level.lower() == "error":
        log_level = logging.ERROR
    if config.log_level.lower() == "critical":
        log_level = logging.CRITICAL

    setup_logger(filename="rwms.log", level=log_level)
    quiet_http_client_loggers()

    try:
        asyncio.run(main(config=config))
    except KeyboardInterrupt:
        logging.info("program interrupted by user")
