"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import logging
import os
import subprocess
import time
from typing import Any, Dict, Optional

from .. import http_util
from .base import ServiceAdapter

logger = logging.getLogger("lazy-gate.governor")


def probe_acemusic(cfg: dict) -> dict:
    """ACE Music の GET /api/info を governor 共通形へ正規化する。

    公式 API (docs/API.md): readiness は warming/ready/failed/cold、
    busy は生成中、running/queued は曲 ID のリスト。
    形が想定と違う応答 (別プログラムがポートを掴んでいる等) は
    reachable=False として扱い、需要・理由のどちらにも使わない。
    """
    out: Dict[str, Any] = {"reachable": False}
    try:
        _, info = http_util.http_json("GET", cfg["health_url"], timeout=2.0)
    except Exception as e:
        out["error"] = str(e)
        return out
    if not isinstance(info, dict) or info.get("readiness") not in (
        "warming", "ready", "failed", "cold",
    ):
        out["error"] = f"unexpected /api/info shape: {info!r:.200}"
        return out
    running = info.get("running") if isinstance(info.get("running"), list) else []
    queued = info.get("queued") if isinstance(info.get("queued"), list) else []
    out.update(
        reachable=True,
        readiness=info["readiness"],
        loaded=info["readiness"] == "ready",
        loading=info["readiness"] == "warming",
        busy=bool(info.get("busy")) or bool(running),
        running=len(running),
        queued=len(queued),
        current=info.get("current"),
    )
    return out


class AceMusicAdapter(ServiceAdapter):
    """ACE Music: probe / shutdown / idle scale-to-zero / 起動タスク。

    idle shutdown の不変条件は idle_tick の docstring 参照。
    リース集合は Governor と同一 dict を共有する (需要申告中は落とさない)。
    """
    name = "acemusic"

    def __init__(self, cfg=None, *, record_cb=None, leases=None,
                 idle_enabled=False, idle_shutdown_seconds=300.0,
                 start_task_name="AceMusicService", start_wait_seconds=240.0,
                 poll_seconds=2.0):
        super().__init__(cfg)
        self._record_cb = record_cb or (lambda *a: None)
        self._leases = leases if leases is not None else {}
        self.idle_enabled = idle_enabled
        self.idle_shutdown_seconds = idle_shutdown_seconds
        self.start_task_name = start_task_name
        self.start_wait_seconds = start_wait_seconds
        self.poll_seconds = poll_seconds
        self.idle_since: Optional[float] = None

    def probe_raw(self) -> dict:
        return probe_acemusic(self.cfg)

    def detect_demand(self, prev, cur) -> bool:
        from . import detect_demand
        return detect_demand("acemusic", prev, cur)

    async def evict(self, reason: str = ""):
        ok = await self.shutdown(reason or "evict")
        return ok, "shutdown" if ok else "shutdown failed"

    async def wake(self, wait_ready: bool = False) -> dict:
        return await self.ensure_started(wait_ready)

    async def shutdown(self, reason: str) -> bool:
        """アイドル確認済みの ACE Music を POST /api/shutdown で解放する。

        202 受理は終了完了ではない (公式 API)。ポートが応答しなくなる
        (= probe が到達不能になる) まで待って初めて解放完了とする。
        生成中・キューあり・状態不明では呼ばないこと (呼び出し側で判定)。
        """
        cfg = self.cfg or None
        if cfg is None:
            return False
        shutdown_url = cfg.get("shutdown_url", "http://127.0.0.1:23765/api/shutdown")
        try:
            await asyncio.to_thread(http_util.http_json, "POST", shutdown_url, {}, 5.0)
        except Exception as e:
            self._record_cb("acemusic_shutdown", "acemusic", "failed", f"{reason}: {e}")
            return False
        deadline = time.time() + 45.0
        while time.time() < deadline:
            state = await asyncio.to_thread(probe_acemusic, cfg)
            if not state.get("reachable"):
                self._record_cb("acemusic_shutdown", "acemusic", "released", reason)
                return True
            await asyncio.sleep(1.0)
        self._record_cb("acemusic_shutdown", "acemusic", "timeout", reason)
        return False

    async def idle_loop(self):
        """ready かつ非生成が idle_shutdown_seconds 続いたら解放する。

        busy/queued/warming/到達不能ではタイマーをリセットする
        (状態不明で落とさない fail-closed)。
        """
        while True:
            try:
                await asyncio.sleep(self.poll_seconds)
                cfg = self.cfg or None
                if cfg is None:
                    continue
                cur = await asyncio.to_thread(probe_acemusic, cfg)
                if self.idle_tick(cur, time.time()):
                    await self.shutdown("idle shutdown")
            except Exception as e:
                logger.error(f"[governor] acemusic idle ループエラー: {e}")

    def idle_tick(self, cur: dict, now: float) -> bool:
        """idle shutdown 判定の1周期。解放すべきなら True。

        不変条件: リース保持中 (生成前後の転送・楽譜化を含む需要申告中)・
        生成中・キューあり・ロード中・状態不明では絶対に落とさず、
        タイマーをリセットする。需要が途絶えた状態が設定秒数続いた
        ときだけ解放する。
        """
        idle = (
            cur.get("reachable") and cur.get("loaded")
            and not cur.get("busy") and not cur.get("queued")
            and "acemusic" not in self._leases
        )
        if not idle:
            self.idle_since = None
            return False
        if self.idle_since is None:
            self.idle_since = now
            return False
        if now - self.idle_since >= self.idle_shutdown_seconds:
            self.idle_since = None
            return True
        return False

    def start_task(self) -> bool:
        """スケジュールタスク経由で acemusic を窓なし起動する。

        SSH/コンソールに紐付けると切断で死ぬため、既存の
        AceMusicService タスク (pythonw ランチャー) を使う。
        """
        try:
            kwargs: Dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                ["schtasks", "/run", "/tn", self.start_task_name],
                capture_output=True, text=True, timeout=30, **kwargs,
            )
            if proc.returncode != 0:
                logger.error(
                    f"[governor] acemusic 起動タスク失敗: rc={proc.returncode} "
                    f"{(proc.stdout or '') + (proc.stderr or '')}".strip()
                )
                return False
            return True
        except Exception as e:
            logger.error(f"[governor] acemusic 起動タスク例外: {e}")
            return False

    async def ensure_started(self, wait_ready: bool = False) -> dict:
        """acquire 時に acemusic が停止していたら起動する。

        既に到達可能ならその状態を返す。停止中なら起動タスクを発火し、
        wait_ready のときだけ ready まで待つ (約130秒。呼び出し側が
        明示したときのみ。既定は発火して即返し、需要側が /api/info を
        ポーリングする)。
        """
        cfg = self.cfg or None
        if cfg is None:
            return {"reachable": False, "error": "acemusic not registered"}
        state = await asyncio.to_thread(probe_acemusic, cfg)
        if state.get("reachable"):
            return {**state, "started": False}
        started = await asyncio.to_thread(self.start_task)
        self._record_cb(
            "acemusic_start", "acemusic",
            "started" if started else "failed",
            f"task={self.start_task_name}",
        )
        if not started:
            return {"reachable": False, "started": False, "error": "start task failed"}
        if not wait_ready:
            return {"reachable": False, "started": True, "readiness": "starting"}
        deadline = time.time() + self.start_wait_seconds
        while time.time() < deadline:
            state = await asyncio.to_thread(probe_acemusic, cfg)
            if state.get("reachable") and state.get("loaded"):
                self._record_cb("acemusic_start", "acemusic", "ready", "")
                return {**state, "started": True}
            await asyncio.sleep(2.0)
        self._record_cb("acemusic_start", "acemusic", "timeout", "ready wait")
        return {"reachable": False, "started": True, "error": "ready timeout"}

