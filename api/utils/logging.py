import logging
import sys
import time

from .config import config


def setup_logging():
    """Unified logging configuration for WineBot."""
    level = getattr(logging, config.WINEBOT_LOG_LEVEL.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    formatter = logging.Formatter(
        "[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s", "%Y-%m-%dT%H:%M:%SZ"
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)

    # Root logger configuration
    logging.basicConfig(
        level=level,
        handlers=[handler],
    )

    # Silence noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    logger = logging.getLogger("winebot")
    logger.setLevel(level)
    logger.info(f"Logging initialized at level: {config.WINEBOT_LOG_LEVEL}")
    return logger

# Global logger for the project
logger = setup_logging()
