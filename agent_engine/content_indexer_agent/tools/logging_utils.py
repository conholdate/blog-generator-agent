from __future__ import annotations

import logging

from agent_engine.common.logging_utils import get_logger as _get_logger


def get_logger(name: str = "cg-index") -> logging.Logger:
    return _get_logger(name)
