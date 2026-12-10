"""Shared retry policy for the active Rust style-review pipeline."""
from __future__ import annotations

import os

DEFAULT_MAX_RETRIES = 3
RETRY_LIMIT_ENV = 'RUST_STYLE_REVIEW_MAX_RETRIES'


def max_retries() -> int:
    """Return retries after the initial attempt; zero disables retries."""
    raw = os.environ.get(RETRY_LIMIT_ENV, str(DEFAULT_MAX_RETRIES))
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f'{RETRY_LIMIT_ENV} 必须为非负整数：{raw!r}') from error
    if value < 0:
        raise ValueError(f'{RETRY_LIMIT_ENV} 必须为非负整数：{raw!r}')
    return value
