"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

from typing import Optional

from .base import ServiceAdapter, ServiceSnapshot
from .basalt import BasaltAdapter, probe_basalt
from .irodori import IrodoriAdapter, probe_irodori
from .acemusic import AceMusicAdapter, probe_acemusic
from .comfyui import ComfyUIAdapter

ADAPTER_CLASSES = {
    "basalt": BasaltAdapter,
    "irodori": IrodoriAdapter,
    "acemusic": AceMusicAdapter,
    "comfyui": ComfyUIAdapter,
}

PROBES = {
    "basalt": probe_basalt,
    "irodori": probe_irodori,
    "acemusic": probe_acemusic,
}


def _detect_demand(service: str, prev: Optional[dict], cur: dict) -> bool:
    """前回ポーリングとの差分から需要発生を判定する純関数。

    初回 (prev is None) は基準値の記録だけ行い、発火しない。
    到達不能な状態では発火しない (fail-closed)。
    """
    if prev is None or not cur.get("reachable"):
        return False
    if service == "basalt":
        # リクエスト総数の増加が最も確実な需要シグナル。
        # loading 遷移と in_flight も補助として拾う。
        if (
            isinstance(prev.get("requests"), int)
            and isinstance(cur.get("requests"), int)
            and cur["requests"] > prev["requests"]
        ):
            return True
        if not prev.get("loading") and cur.get("loading"):
            return True
        if not prev.get("in_flight") and cur.get("in_flight"):
            return True
        return False
    if service == "irodori":
        if not prev.get("loading") and cur.get("loading"):
            return True
        if not prev.get("loaded") and cur.get("loaded"):
            return True
        return False
    if service == "acemusic":
        # ロード開始・ロード完了に加え、常駐済みサービスでの生成開始
        # (busy/queued の立ち上がり) も需要。生成開始後に検知する
        # ポーリング経路は事後裁定であり、ロード前申告の代替ではない。
        if not prev.get("loading") and cur.get("loading"):
            return True
        if not prev.get("loaded") and cur.get("loaded"):
            return True
        if not prev.get("busy") and cur.get("busy"):
            return True
        if not prev.get("queued") and cur.get("queued"):
            return True
        return False
    return False


__all__ = [
    "ServiceAdapter", "ServiceSnapshot", "BasaltAdapter", "IrodoriAdapter",
    "AceMusicAdapter", "ComfyUIAdapter", "ADAPTER_CLASSES", "PROBES",
    "probe_basalt", "probe_irodori", "probe_acemusic", "_detect_demand",
]

detect_demand = _detect_demand
