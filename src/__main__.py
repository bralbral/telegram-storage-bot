from __future__ import annotations

import asyncio
import signal
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import TelegramAPIServer
from aiogram.filters import Command

from src.db.database import Database
from src.handlers import apt, docker, files, github, links, pip, user
from src.handlers.admin import create_admin_handlers
from src.health import HealthServer
from src.logging_config import configure_logging, get_logger
from src.middlewares.access import AccessMiddleware
from src.middlewares.prefix_validation import PrefixValidationMiddleware
from src.middlewares.service_injection import ServiceInjectionMiddleware
from src.middlewares.throttle import ThrottleMiddleware
from src.models.config import Config
from src.services.apt_service import AptService
from src.services.compression_service import CompressionService
from src.services.docker_service import DockerService
from src.services.file_service import FileService
from src.services.github_service import GitHubService
from src.services.pip_service import PipService
from src.services.user_service import UserService
from src.services.web_snapshot_service import WebSnapshotService

# Configure structlog
configure_logging()
logger = get_logger(__name__)


async def setup_bot() -> tuple[
    Bot,
    Dispatcher,
    HealthServer,
    Database,
    DockerService,
    FileService,
    PipService,
    AptService,
    WebSnapshotService,
    GitHubService,
]:
    """Create and configure bot and dispatcher."""
    config = Config()
    configure_logging(log_level=config.log_level)

    # Create services directly
    database = Database(path=config.db_path)
    compression_service = CompressionService()
    download_dir = Path(config.download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    config.snapshot_dir.mkdir(parents=True, exist_ok=True)

    user_service = UserService(database)
    file_service = FileService(
        compression_service=compression_service,
        download_dir=download_dir,
        database=database,
        max_buffer_files=config.max_buffer_files,
        max_buffer_size=config.max_buffer_size,
        max_text_collection_size=config.max_text_collection_size,
        telegram_file_timeout=config.telegram_file_timeout,
        snapshot_dir=config.snapshot_dir,
    )
    web_snapshot_service = WebSnapshotService(
        playwright_url=config.playwright_url,
        snapshot_dir=config.snapshot_dir,
        timeout=config.playwright_timeout,
    )
    docker_service = DockerService(
        docker_host=config.docker_host,
        download_dir=download_dir,
        max_concurrent_operations=config.max_docker_operations,
        download_timeout=config.docker_download_timeout,
    )
    apt_service = AptService(
        docker_host=config.docker_host,
        download_dir=download_dir,
        max_concurrent_operations=config.max_apt_operations,
        download_timeout=config.apt_download_timeout,
    )
    pip_service = PipService(
        docker_host=config.docker_host,
        download_dir=download_dir,
        max_concurrent_operations=config.max_pip_operations,
        download_timeout=config.pip_download_timeout,
        network_timeout=config.pip_network_timeout,
    )
    github_service = GitHubService(
        download_dir=download_dir,
        max_concurrent_operations=config.max_github_operations,
        download_timeout=config.github_download_timeout,
        max_archive_size=config.github_max_archive_size,
    )

    bot_token = config.bot_token
    admin_ids = config.admin_ids_list

    if not bot_token:
        logger.error("Bot token is not configured")
        raise ValueError("Bot token is required")

    if config.use_local_api:
        bot = Bot(
            token=bot_token,
            session=AiohttpSession(
                api=TelegramAPIServer.from_base(config.local_api_url, is_local=True)
            ),
        )
        logger.info("Using local Bot API server")
    else:
        bot = Bot(token=bot_token)
        logger.info("Using standard Telegram Bot API")

    bot_info = await bot.get_me()
    logger.info(
        "Bot identity retrieved",
        username=f"@{bot_info.username}" if bot_info.username else None,
        bot_id=bot_info.id,
    )

    dp = Dispatcher()

    # Initialize database
    await database.init()
    await user.set_commands(bot, admin_ids)

    # Access runs first so throttling can use its registration result.
    dp.message.outer_middleware(AccessMiddleware(database, admin_ids))
    dp.message.outer_middleware(ThrottleMiddleware(config.throttle_rate))
    dp.message.outer_middleware(
        ServiceInjectionMiddleware(
            bot,
            admin_ids,
            download_dir,
            file_service,
            apt_service,
            docker_service,
            pip_service,
            user_service,
            web_snapshot_service,
        )
    )
    dp.message.outer_middleware(PrefixValidationMiddleware())

    # Register user commands (services injected via middleware)
    dp.message.register(user.cmd_start, Command("start"))
    dp.message.register(user.cmd_start, Command("help"))
    dp.message.register(user.cmd_my_prefix, Command("my_prefix"))
    dp.message.register(user.cmd_set_prefix, Command("set_prefix"))
    dp.message.register(user.cmd_buffer, Command("buffer"))
    dp.message.register(user.cmd_clear, Command("clear"))
    dp.message.register(user.cmd_drop, Command("drop"))
    dp.message.register(user.cmd_text, Command("text"))
    dp.message.register(user.cmd_endtext, Command("endtext"))
    dp.message.register(user.cmd_canceltext, Command("canceltext"))

    # Register admin commands
    cmd_add_user, cmd_remove_user, cmd_list_users, cmd_status = create_admin_handlers(
        admin_ids, config
    )
    dp.message.register(cmd_add_user, Command("add_user"))
    dp.message.register(cmd_remove_user, Command("remove_user"))
    dp.message.register(cmd_list_users, Command("list_users"))
    dp.message.register(cmd_status, Command("status"))

    # Match the explicit GitHub command before the generic text handler.
    github.register_github_handlers(dp, github_service)
    files.register_file_handlers(dp, file_service, config.max_file_size)
    links.register_link_handlers(dp)
    docker.register_text_handlers(dp, docker_service)
    pip.register_pip_handlers(dp, pip_service)
    apt.register_apt_handlers(dp, apt_service)

    # Health check server
    health_server = HealthServer(port=config.health_port)

    logger.info(f"Bot configured with {len(admin_ids)} admin(s)")
    return (
        bot,
        dp,
        health_server,
        database,
        docker_service,
        file_service,
        pip_service,
        apt_service,
        web_snapshot_service,
        github_service,
    )


async def run_bot() -> None:
    """Run the bot with graceful shutdown."""
    (
        bot,
        dp,
        health_server,
        database,
        docker_service,
        file_service,
        pip_service,
        apt_service,
        web_snapshot_service,
        github_service,
    ) = (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    shutdown_event = asyncio.Event()

    def signal_handler(signum, frame):
        """Handle shutdown signals."""
        logger.info(f"Received signal {signum}, initiating graceful shutdown...")
        shutdown_event.set()

    # Register signal handlers
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    try:
        (
            bot,
            dp,
            health_server,
            database,
            docker_service,
            file_service,
            pip_service,
            apt_service,
            web_snapshot_service,
            github_service,
        ) = await setup_bot()

        # Start health check server
        await health_server.start()

        logger.info("Starting bot polling...")

        # Create tasks
        polling_task = asyncio.create_task(dp.start_polling(bot, skip_updates=True))
        shutdown_task = asyncio.create_task(shutdown_event.wait())

        # Wait for either polling to complete or shutdown signal
        done, pending = await asyncio.wait(
            [polling_task, shutdown_task], return_when=asyncio.FIRST_COMPLETED
        )

        # Cancel pending tasks
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        # Stop polling if shutdown was triggered
        if shutdown_event.is_set():
            logger.info("Stopping bot polling...")
            await dp.stop_polling()
            logger.info("Bot polling stopped")

    except Exception as e:
        logger.error(f"Bot runtime error: {e}")
        raise
    finally:
        logger.info("Initiating cleanup...")
        try:
            # Cancel Docker operations
            if docker_service:
                await docker_service.cancel_all_operations()

            if pip_service:
                await pip_service.cancel_all_operations()

            if apt_service:
                await apt_service.cancel_all_operations()

            if github_service:
                await github_service.cancel_all_operations()

            # Cancel archive operations
            if file_service:
                await file_service.cancel_all_operations()

            # Close database
            if database:
                await database.close()
            if health_server:
                await health_server.stop()

            logger.info("Cleanup completed successfully")
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")
        finally:
            logger.info("Bot stopped")


if __name__ == "__main__":
    asyncio.run(run_bot())
