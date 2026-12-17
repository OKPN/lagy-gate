"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import json
import urllib.request
from typing import Any, Optional, Tuple


def http_json(method: str, url: str, body: Optional[dict] = None, timeout: float = 2.0) -> Tuple[int, Any]:
    """JSON を送受信する。失敗時は例外を投げる (呼び出し側で fail-closed に扱う)。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, (json.loads(raw) if raw.strip() else {})

_http_json = http_json
