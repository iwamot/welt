"""The levels the logs are written at."""

from __future__ import annotations

import logging

from app.env_logic import Env


def use_log_level(env: Env, entry_point: str) -> None:
    """
    Have Welt's own loggers write at LOG_LEVEL.

    cobito's is among them, as it holds Welt's Slack side. The root level
    (DEPS_LOG_LEVEL) covers the dependencies. See `Env.deps_log_level`.

    Args:
        env (Env): The validated configuration.
        entry_point (str): The name of the entry point's logger.
    """
    for name in ("app", "cobito", entry_point):
        logging.getLogger(name).setLevel(env.log_level)
