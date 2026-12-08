import logging
import logging.config
import os
import sys
from importlib.resources import as_file, files
from typing import Any

import yaml
from uvicorn.logging import ColourizedFormatter

from isar.config.settings import settings

from .settings import Settings


def setup_loggers() -> None:
    log_config = load_log_config()

    logging.config.dictConfig(log_config)

    env_log_levels = {}
    for env_var, value in os.environ.items():
        if env_var.endswith("_LOG_LEVEL"):
            log_name = env_var.split("_LOG_LEVEL")[0].lower()
            env_log_levels[log_name] = value.upper()

    console_handler = None
    if settings.LOG_HANDLER_LOCAL_ENABLED:
        console_handler = configure_console_handler(
            log_config=log_config, settings=settings
        )
        logging.getLogger().addHandler(console_handler)

    for logger_name in log_config["loggers"]:
        logger = logging.getLogger(logger_name)
        if logger_name in env_log_levels:
            logger.setLevel(env_log_levels[logger_name])
        if console_handler is not None:
            logger.addHandler(console_handler)


def load_log_config() -> dict[str, Any]:
    source = files("isar").joinpath("config").joinpath("logging.conf")
    with as_file(source) as file_path, open(file_path) as f:
        log_config = yaml.safe_load(f)
    log_config["loggers"].setdefault(
        settings.ROBOT_PACKAGE, {"level": "INFO", "handlers": [], "propagate": False}
    )
    return log_config


def configure_console_handler(log_config: dict, settings: Settings) -> logging.Handler:
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(log_config["root"]["level"])
    if settings.DEBUG_LOG_FORMATTER:
        handler.setFormatter(
            ColourizedFormatter(
                log_config["formatters"]["debug-formatter"]["format"],
                style="{",
                use_colors=True,
            )
        )
    else:
        handler.setFormatter(
            ColourizedFormatter(
                log_config["formatters"]["colourized"]["format"],
                style="{",
                use_colors=True,
            )
        )
    return handler
