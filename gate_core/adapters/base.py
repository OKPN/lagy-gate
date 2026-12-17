"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class ServiceSnapshot:
    reachable: bool
    loaded: bool = False
    loading: bool = False
    busy: bool = False
    last_active_at: float = 0.0
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict) -> "ServiceSnapshot":
        return cls(
            reachable=bool(raw.get("reachable")),
            loaded=bool(raw.get("loaded")),
            loading=bool(raw.get("loading")),
            busy=bool(raw.get("busy") or raw.get("in_flight") or raw.get("running")),
            last_active_at=float(raw.get("last_timings_at") or raw.get("last_request_at") or 0.0),
            raw=raw,
        )


class ServiceAdapter:
    """新アプリ追加の差し込み口。probe/detect_demand/evict を実装する。

    probe は同期 (呼び出し側が asyncio.to_thread で呼ぶ)。失敗時は
    reachable=False を返し、例外で裁定を止めない (fail-closed)。
    evict はアイドル確認済みのサービスだけを降ろす。
    """
    name: str = ""
    priority: str = "interactive"

    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self.priority = self.cfg.get("priority", self.priority)

    def probe_raw(self) -> dict:
        raise NotImplementedError

    def probe(self) -> ServiceSnapshot:
        return ServiceSnapshot.from_raw(self.probe_raw())

    def detect_demand(self, prev: Optional[dict], cur: dict) -> bool:
        return False

    async def evict(self, reason: str = ""):
        return False, "no evict actuator"

    async def wake(self, wait_ready: bool = False) -> dict:
        return {"reachable": True, "started": False}
