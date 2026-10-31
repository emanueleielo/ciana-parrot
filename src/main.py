"""CianaParrot entry point - wires channels, agent, and scheduler."""

import asyncio
import logging
import signal

from .avatar import AvatarBridge
from .gateway.bridges.claude_code import setup_bridge
from .config import load_config
from .agent import create_cianaparrot_agent
from .middleware import init_middleware_bridges
from .router import MessageRouter
from .scheduler import Scheduler
from .channels.telegram import TelegramChannel

logger = logging.getLogger(__name__)

# Third-party loggers that log full request URLs at INFO. The Telegram Bot
# API puts the bot token in the URL path (https://api.telegram.org/bot<TOKEN>/...),
# so at INFO these would write the token to the logs on every poll.
_NOISY_URL_LOGGERS = ("httpx", "httpcore")


def configure_logging(level: str) -> None:
    """Configure root logging and keep secret-bearing URLs out of the logs."""
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for name in _NOISY_URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


async def main() -> None:
    # Load config
    config = load_config()

    # Logging
    configure_logging(config.logging.level)
    logger.info("CianaParrot starting...")

    # Initialize bridge availability for skill filtering
    if config.gateway.enabled:
        init_middleware_bridges(config.gateway)

    # Create agent
    agent, checkpointer, mcp_client = await create_cianaparrot_agent(config)
    logger.info("Agent ready")

    # Avatar emotion system (relays via gateway SSE)
    pre_hook = None
    post_hook = None
    if config.avatar.enabled:
        avatar = AvatarBridge(config.avatar, config.gateway)
        avatar.init_llm()
        pre_hook = avatar.on_user_message
        post_hook = avatar.on_agent_response
        logger.info("Avatar emotion system enabled (tier: %s)", config.avatar.tier)

    # Router
    router = MessageRouter(
        agent, config, checkpointer=checkpointer,
        pre_hook=pre_hook, post_hook=post_hook,
    )

    # Channels
    channels = []

    if config.channels.telegram.enabled:
        tg_config = config.channels.telegram
        tg = TelegramChannel(tg_config)

        await setup_bridge(config, tg)

        async def tg_callback(msg):
            return await router.handle_message(msg, tg_config)

        tg.on_message(tg_callback)
        channels.append(tg)
        logger.info("Telegram channel configured")

    # Start channels
    for ch in channels:
        await ch.start()
        logger.info("Channel started: %s", ch.name)

    # Scheduler (with channel references for sending results)
    scheduler = None
    if config.scheduler.enabled:
        channels_map = {ch.name: ch for ch in channels}
        scheduler = Scheduler(agent, config, channels=channels_map)
        await scheduler.start()

    logger.info("CianaParrot is running. Press Ctrl+C to stop.")

    # Graceful shutdown
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    # Wait for shutdown
    await stop_event.wait()

    # Cleanup
    logger.info("Shutting down...")
    if scheduler:
        await scheduler.stop()
    for ch in channels:
        await ch.stop()
    if mcp_client:
        try:
            await mcp_client.close()
        except (OSError, RuntimeError):
            logger.debug("MCP client close failed (already closed or loop shutdown)")
    if checkpointer:
        try:
            await checkpointer.conn.close()
        except Exception:
            logger.debug("Checkpointer close failed (already closed)")

    logger.info("CianaParrot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
