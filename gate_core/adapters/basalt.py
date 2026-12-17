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


def probe_basalt(cfg: dict) -> dict:
    out: Dict[str, Any] = {"reachable": False}
    try:
        _, health = http_util.http_json("GET", cfg["health_url"], timeout=2.0)
        out.update(
            reachable=True,
            loaded=health.get("loaded"),
            loading=health.get("loading"),
            model=health.get("model"),
        )
    except Exception as e:
        out["error"] = str(e)
        return out
    status_url = cfg.get("status_url")
    if status_url:
        try:
            _, st = http_util.http_json("GET", status_url, timeout=2.0)
            # 実物の /v1/status は concurrency / activity にネストしている
            concurrency = st.get("concurrency", {}) if isinstance(st, dict) else {}
            activity = st.get("activity", {}) if isinstance(st, dict) else {}
            last_timings = st.get("last_timings", {}) if isinstance(st, dict) else {}
            out["running"] = concurrency.get("running")
            out["queued"] = concurrency.get("queued")
            out["requests"] = activity.get("requests")
            out["in_flight"] = activity.get("in_flight")
            out["last_request_at"] = activity.get("last_request_at")
            if isinstance(last_timings, dict) and last_timings.get("at"):
                out["last_timings_at"] = last_timings.get("at")
            if "loaded" in st:
                out["loaded"] = st["loaded"]
            if "loading" in st:
                out["loading"] = st["loading"]
        except Exception:
            pass
    return out

class BasaltAdapter(ServiceAdapter):
    name = "basalt"

    def probe_raw(self) -> dict:
        return probe_basalt(self.cfg)

    def detect_demand(self, prev, cur) -> bool:
        from . import detect_demand
        return detect_demand("basalt", prev, cur)

    async def evict(self, reason: str = ""):
        """ロード済み・静寂確定の Basalt を /unload し、解放まで待つ。

        (成功可否, 詳細) を返す。失敗時は呼び出し側が従来通り
        granted + warning で生成を通す (圧力ガードが緊急安全弁)。
        """
        unload_url = self.cfg.get("unload_url", "http://127.0.0.1:8089/unload")
        try:
            await asyncio.to_thread(http_util.http_json, "POST", unload_url, {}, 25.0)
        except Exception as e:
            return False, str(e)
        deadline = time.time() + 25.0
        while time.time() < deadline:
            state = await asyncio.to_thread(probe_basalt, self.cfg)
            if not state.get("loaded"):
                break
            await asyncio.sleep(1.0)
        return True, "unloaded"
