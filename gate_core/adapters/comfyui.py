"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import logging
import time
from typing import Optional

from .. import http_util
from .base import ServiceAdapter

logger = logging.getLogger("lazy-gate.governor")


def _ram_available_gib() -> Optional[float]:
    try:
        import psutil
        return psutil.virtual_memory().available / (1024 ** 3)
    except Exception:
        return None


class ComfyUIAdapter(ServiceAdapter):
    """ComfyUI 退避: キュー二重確認 (fail-closed) → /free → 停止。

    2段階退避 (計画書 7.1、既定 OFF):
    - comfy_soft_evict=False (既定): 従来通り /free 直後にプロセス停止。
    - True: /free 成功かつ物理 RAM 空きが閾値以上ならプロセスを生かし
      soft_evicted=True とする。次回 POST /prompt は初期化待ちなし。
      ハード退避条件は (1) main.py の idle_timeout 到達 (2) RAM 空き
      閾値未満 (3) /free 失敗。
    - Fizgig 理由との関係: soft_evicted 中はモデル解放済みとして
      Fizgig pause 理由 "comfyui" を付けない (学習を再開させる)。
      生成需要 (acquire_comfy_demand / ensure_fizgig_paused) が来たら
      Governor が soft_evicted を解除し、常駐理由へ引き継ぐ。
    """
    name = "comfyui"

    def __init__(self, service=None, cfg=None, *, soft_evict=False,
                 soft_evict_min_ram_gib=8.0, suppress_seconds=300.0):
        super().__init__(cfg)
        self.service = service
        self.soft_evict = bool(soft_evict)
        self.soft_evict_min_ram_gib = float(soft_evict_min_ram_gib)
        self.suppress_seconds = float(suppress_seconds)
        self.soft_evicted = False

    def probe_raw(self) -> dict:
        svc = self.service
        return {"reachable": bool(svc is not None and svc.is_target_open()),
                "loaded": bool(svc is not None and svc.is_target_open()),
                "soft_evicted": self.soft_evicted}

    async def evict(self, reason: str = "") -> dict:
        """アイドル確認から退避まで。結果 dict の kind で呼び出し側が応答を組む。

        kind: granted (evicted=[comfyui], soft=bool) / busy / unknown /
              evict_failed。busy・unknown では絶対に落とさない。
        """
        comfy = self.service
        for attempt in (1, 2):
            try:
                _, queue = await asyncio.to_thread(
                    http_util.http_json, "GET",
                    f"http://127.0.0.1:{comfy.target_port}/queue", None, 2.0)
            except Exception as e:
                return {"kind": "unknown", "detail": f"queue check failed: {e}"}
            running = len(queue.get("queue_running", []))
            pending = len(queue.get("queue_pending", []))
            if running or pending:
                return {"kind": "busy", "running": running, "pending": pending}
            if attempt == 1:
                # 申告直後に生成が投入される競合を避けるため二重確認する
                await asyncio.sleep(0.5)

        free_ok = True
        try:
            await asyncio.to_thread(
                http_util.http_json, "POST",
                f"http://127.0.0.1:{comfy.target_port}/free",
                {"unload_models": True, "free_memory": True}, 10.0)
        except Exception as e:
            free_ok = False
            logger.warning(f"[governor] ComfyUI /free 失敗 (プロセス停止は続行): {e}")

        if self.soft_evict and free_ok:
            ram = _ram_available_gib()
            if ram is not None and ram >= self.soft_evict_min_ram_gib:
                self.soft_evicted = True
                return {"kind": "granted", "soft": True,
                        "detail": f"soft-evicted (/free only, RAM free {ram:.1f} GiB)"}
            logger.info(
                f"[governor] soft evict 見送り (RAM 空き {ram} GiB < "
                f"{self.soft_evict_min_ram_gib} GiB)、ハード退避します")

        self.soft_evicted = False
        await asyncio.to_thread(comfy.stop_service, reason)
        still_open = comfy.is_target_open()
        if not still_open:
            # ブラウザ再接続等による即時ゾンビ復活を抑止する。
            # 明示的な POST /prompt は抑止を解除して起動できる。
            comfy.suppress_until = time.time() + self.suppress_seconds
        if still_open:
            return {"kind": "evict_failed", "soft": False}
        return {"kind": "granted", "soft": False}
