"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import logging
import time
from typing import Any, Dict, Optional, Tuple

from .. import http_util
from .base import ServiceAdapter

logger = logging.getLogger("lazy-gate.governor")


def probe_irodori(cfg: dict) -> dict:
    out: Dict[str, Any] = {"reachable": False}
    try:
        _, health = http_util.http_json("GET", cfg["health_url"], timeout=2.0)
        runtime = health.get("runtime", {}) if isinstance(health, dict) else {}
        out.update(
            reachable=True,
            loaded=runtime.get("loaded"),
            loading=runtime.get("loading"),
            idle_unload_timeout=runtime.get("idle_unload_timeout"),
        )
    except Exception as e:
        out["error"] = str(e)
    return out

class IrodoriAdapter(ServiceAdapter):
    name = "irodori"

    def probe_raw(self) -> dict:
        return probe_irodori(self.cfg)

    def detect_demand(self, prev, cur) -> bool:
        from . import detect_demand
        return detect_demand("irodori", prev, cur)

    async def evict(self, reason: str = ""):
        # Irodori は内部アイドル 20 秒で自らアンロードする。外部から
        # 降ろす手段は持たせない (暖機が短く、合成中と区別できない)。
        return False, "irodori self-unloads on idle; no evict actuator"
