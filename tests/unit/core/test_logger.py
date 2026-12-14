"""
Unit tests for logging configuration (src/core/logger.py).
"""
import logging
import os

import pytest

from src.core.logger import configure_logging, get_logger, setup_logging


def test_setup_logging_creates_parent_directory(tmp_path):
    """setup_logging creates missing parent directories for log_file."""
    log_path = tmp_path / "nested" / "logs" / "test.log"
    setup_logging(level="INFO", log_file=str(log_path), force=True)

    assert os.path.isdir(log_path.parent)
    logger = get_logger("test_setup_logging")
    logger.info("hello log")

    # Close file handlers so tmp_path cleanup succeeds on Windows
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        handler.close()
        root_logger.removeHandler(handler)

    assert log_path.exists()


def test_setup_logging_invalid_level_raises():
    """Invalid log level raises ValueError."""
    with pytest.raises(ValueError):
        setup_logging(level="NOT_A_LEVEL")


def test_configure_logging_handles_invalid_configs_safely():
    """configure_logging falls back safely on None, empty, or malformed dicts."""
    configure_logging(None)
    configure_logging({})
    configure_logging({"not_version": 1})
    configure_logging({"version": 1, "handlers": {"bad": {"class": "nonexistent.Handler"}}})


def test_configure_logging_valid_dict_creates_log_dir(tmp_path):
    """Valid dictConfig creates handler parent directory and configures root logger."""
    log_file = tmp_path / "app_logs" / "app.log"
    cfg = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "level": "INFO",
                "filename": str(log_file),
            }
        },
        "root": {"level": "INFO", "handlers": ["file"]},
    }
    configure_logging(cfg)
    assert os.path.isdir(log_file.parent)

    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        handler.close()
        root_logger.removeHandler(handler)
