"""Chobits-ASR 命名迁移兼容层。

2026-11 仓库由 Chobits-Chii-ASR 更名为 Chobits-ASR：新配置前缀为
``CHOBITS_ASR_``，旧前缀 ``CHII_ASR_`` 继续读取（新名优先），便于生产环境
分批迁移。所有读取 env 的入口都应在读取配置前调用 :func:`migrate_legacy_env`。
"""

from __future__ import annotations

import os
from typing import MutableMapping, Optional

NEW_PREFIX = "CHOBITS_ASR_"
LEGACY_PREFIX = "CHII_ASR_"


def migrate_legacy_env(environ: Optional[MutableMapping[str, str]] = None) -> list[str]:
    """把旧前缀变量复制到新前缀（不覆盖已设置的新名），返回迁移的旧键。"""
    env = os.environ if environ is None else environ
    migrated = []
    for key in list(env):
        if not key.startswith(LEGACY_PREFIX):
            continue
        new_key = NEW_PREFIX + key[len(LEGACY_PREFIX):]
        if new_key not in env:
            env[new_key] = env[key]
            migrated.append(key)
    return migrated


def getenv(suffix: str, default: str = "") -> str:
    """读取新前缀变量，未设置时回退旧前缀，最后回退 default。"""
    for prefix in (NEW_PREFIX, LEGACY_PREFIX):
        key = prefix + suffix
        if key in os.environ:
            return os.environ[key]
    return default
