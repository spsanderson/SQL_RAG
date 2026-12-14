"""
Logging Configuration Module.
"""
import logging
import logging.config
import os
import sys
from typing import Any, Dict, List, Optional


def setup_logging(
    level: str = "INFO",
    log_file: Optional[str] = None,
    force: bool = False,
) -> None:
    """
    Configure the root logger.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        log_file: Optional path to a log file. Parent directories are created automatically.
        force: If True, remove and close existing root handlers before reconfiguring.
    """
    numeric_level = getattr(logging, level.upper(), None)
    if not isinstance(numeric_level, int):
        raise ValueError(f"Invalid log level: {level}")

    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers,
        force=force,
    )


def configure_logging(config: Optional[Dict[str, Any]]) -> None:
    """
    Configure logging using a dictionary configuration.

    Falls back safely to default logging if configuration is missing or invalid.

    Args:
        config: Dictionary containing logging configuration.
    """
    if not isinstance(config, dict) or not config or "version" not in config:
        setup_logging()
        logging.getLogger(__name__).warning(
            "Invalid or empty logging configuration provided; using default logging."
        )
        return

    handlers = config.get("handlers")
    if isinstance(handlers, dict):
        for handler in handlers.values():
            if isinstance(handler, dict) and isinstance(handler.get("filename"), str):
                log_dir = os.path.dirname(handler["filename"])
                if log_dir:
                    os.makedirs(log_dir, exist_ok=True)

    try:
        logging.config.dictConfig(config)
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        setup_logging()
        logging.getLogger(__name__).warning(
            "Failed to apply logging dictConfig (%s); using default logging.",
            exc,
        )


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger instance with the specified name.

    Args:
        name: Name of the logger (usually __name__).

    Returns:
        Configured logger instance.
    """
    return logging.getLogger(name)
