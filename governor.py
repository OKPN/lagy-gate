"""
lazy-gate governor: アンロード裁定の単一窓口 (ファサード)。

判断と発火は gate だけが行う。各サービスの unload 手段 (/free, /unload,
pause, プロセス停止) はアクチュエータとして gate が呼ぶ。実行中は不可侵、
busy / 状態不明では絶対に落とさない (fail-closed)。

2026-12-14 に gate_core/ へ切り出した:
- gate_core/http_util.py       共通 HTTP ヘルパ
- gate_core/admin_api.py       :7860 管理 API
- gate_core/proxies.py         Basalt (18089) / ACE Music (23766) 前段プロキシ
- gate_core/fizgig_arbiter.py  Fizgig pause 裁定・ゲーム検知・hold
- gate_core/adapters/          サービスごとの probe / detect / evict
新アプリ追加はアダプタ1ファイル + config 1ブロックで済ませる。
外部契約 (config スキーマ、管理 API JSON、ポート) は切り出し前と同一。
"""

import asyncio
import os
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import fizgig_hook
from gate_core import http_util
from gate_core.admin_api import handle_admin
from gate_core.proxies import AceMusicProxy, BasaltProxy
from gate_core.fizgig_arbiter import (
    FizgigArbiter, probe_fizgig, _DEFAULT_GAME_EXCLUDE,
    _desired_fizgig_reasons, _foreground_window_info, _game_candidate,
)
from gate_core.adapters import (
    AceMusicAdapter, BasaltAdapter, ComfyUIAdapter, IrodoriAdapter,
    _detect_demand, probe_acemusic, probe_basalt, probe_irodori,
)

logger = logging.getLogger("lazy-gate.governor")

# 需要申告を受け付けるサービス名。comfyui 自身の申告は evict 対象なしで受理する。
KNOWN_SERVICES = ("basalt", "irodori", "acemusic", "comfyui", "fizgig", "manual")

# 切り出し前の名前を互換のため再公開する
_http_json = http_util.http_json
_probe_basalt = probe_basalt
_probe_irodori = probe_irodori
_probe_acemusic = probe_acemusic
_probe_fizgig = probe_fizgig


class Governor:
    """調停オーケストレータ。状態とロックを持ち、実行はアダプタへ委譲する。

    ロック分離 (デッドロック防止): self.lock (順方向 acquire) と
    self._comfy_demand_lock (逆方向 acquire_comfy_demand) は必ず別。
    Basalt プロキシが acquire("basalt") を呼ぶため。
    """

    def __init__(self, services: list, config: dict):
        self.services = {s.name: s for s in services}
        self.cfg = config.get("governor", {}) or {}
        self.admin_hosts: List[str] = self.cfg.get("admin_hosts", ["127.0.0.1"])
        self.admin_port: int = int(self.cfg.get("admin_port", 7860))
        self.external: Dict[str, dict] = {
            e["name"]: e for e in self.cfg.get("external_services", []) if "name" in e
        }
        self.lock = asyncio.Lock()
        self.leases: Dict[str, dict] = {}
        self.decisions: List[dict] = []
        self.servers: List[asyncio.Server] = []
        # 需要自動検知 (ポーリング)
        auto = self.cfg.get("auto_acquire", {}) or {}
        self.auto_enabled: bool = bool(auto.get("enabled", False))
        self.auto_poll_seconds: float = float(auto.get("poll_seconds", 2.0))
        self.auto_services: List[str] = list(auto.get("services", ["basalt", "irodori"]))
        self.auto_cooldown_seconds: float = float(auto.get("cooldown_seconds", 30.0))
        self._auto_prev: Dict[str, Optional[dict]] = {}
        self._auto_last_fired: Dict[str, float] = {}
        # Basalt 前段プロキシ (ロード前に裁定する)
        proxy = self.cfg.get("basalt_proxy", {}) or {}
        self.proxy_enabled: bool = bool(proxy.get("enabled", False))
        self.proxy_listen_host: str = proxy.get("listen_host", "127.0.0.1")
        self.proxy_listen_port: int = int(proxy.get("listen_port", 18089))
        self.proxy_target_host: str = proxy.get("target_host", "127.0.0.1")
        self.proxy_target_port: int = int(proxy.get("target_port", 8089))
        self.proxy_busy_wait_seconds: float = float(proxy.get("busy_wait_seconds", 180.0))
        # ComfyUI POST /prompt 逆裁定の待機 + 静寂猶予 (Hermes 自身の推論との自己衝突防止)
        # quiet_grace は設定値参照を維持する (短縮は実測で判断する)。
        cdemand = self.cfg.get("comfy_demand", {}) or {}
        self.comfy_busy_wait_seconds: float = float(cdemand.get("busy_wait_seconds", 75.0))
        self.comfy_quiet_grace_seconds: float = float(cdemand.get("quiet_grace_seconds", 5.0))
        self.comfy_busy_poll_seconds: float = max(0.2, float(cdemand.get("poll_seconds", 1.0)))
        self._basalt_last_active_at: float = 0.0
        self._comfy_demand_lock = asyncio.Lock()
        # ACE Music API プロキシ (Tailscale のみ、素通し転送)
        aproxy = self.cfg.get("acemusic_proxy", {}) or {}
        self.aproxy_enabled: bool = bool(aproxy.get("enabled", False))
        self.aproxy_listen_host: str = aproxy.get("listen_host", "100.119.77.64")
        self.aproxy_listen_port: int = int(aproxy.get("listen_port", 23766))
        self.aproxy_target_host: str = aproxy.get("target_host", "127.0.0.1")
        self.aproxy_target_port: int = int(aproxy.get("target_port", 23765))
        # ACE Music scale-to-zero 設定 (dict 形式、旧秒数形式も後方互換)
        idle_cfg = self.cfg.get("acemusic_idle_shutdown", {}) or {}
        if isinstance(idle_cfg, (int, float)):
            idle_cfg = {"enabled": idle_cfg > 0, "seconds": float(idle_cfg)}
        legacy_seconds = float(self.cfg.get("acemusic_idle_shutdown_seconds", 0.0))
        self.acemusic_idle_enabled: bool = bool(idle_cfg.get("enabled", legacy_seconds > 0))
        self.acemusic_idle_shutdown_seconds: float = float(idle_cfg.get("seconds", legacy_seconds or 300.0))
        self.acemusic_start_task: str = str(idle_cfg.get("start_task", "AceMusicService"))
        self.acemusic_start_wait_seconds: float = float(idle_cfg.get("start_wait_seconds", 240.0))
        self.acemusic_evict_on_comfy_demand: bool = bool(
            self.cfg.get("acemusic_evict_on_comfy_demand", False))
        # Basalt 需要時もアイドル ACE Music を退避する (2026-12-15)。
        # 同居すると空き RAM が 4 GiB 台まで減り Basalt 起動が悪化する。
        self.acemusic_evict_on_basalt_demand: bool = bool(
            self.cfg.get("acemusic_evict_on_basalt_demand", False))
        # ComfyUI 2段階退避 (計画書 7.1)。既定 OFF = 従来の即 kill。
        # ON にする場合は RAM 圧迫を実測してから。詳細は ComfyUIAdapter。
        self.comfy_soft_evict: bool = bool(self.cfg.get("comfy_soft_evict", False))

        # ---- アダプタ / 裁定器 / プロキシ ----
        self.adapters: Dict[str, Any] = {
            "basalt": BasaltAdapter(self.external.get("basalt", {})),
            "irodori": IrodoriAdapter(self.external.get("irodori", {})),
            "acemusic": AceMusicAdapter(
                self.external.get("acemusic", {}),
                record_cb=lambda *a: self._record(*a), leases=self.leases,
                idle_enabled=self.acemusic_idle_enabled,
                idle_shutdown_seconds=self.acemusic_idle_shutdown_seconds,
                start_task_name=self.acemusic_start_task,
                start_wait_seconds=self.acemusic_start_wait_seconds,
                poll_seconds=self.auto_poll_seconds,
            ),
            "comfyui": ComfyUIAdapter(
                self.services.get("comfyui"), {},
                soft_evict=self.comfy_soft_evict,
                soft_evict_min_ram_gib=float(
                    self.cfg.get("comfy_soft_evict_min_ram_gib", 8.0)),
                suppress_seconds=float(self.cfg.get("evict_suppress_seconds", 300.0)),
            ),
        }
        self.fizgig = FizgigArbiter(
            self.cfg.get("fizgig_pause", {}) or {},
            base_dir=os.path.dirname(os.path.abspath(__file__)),
            record_cb=lambda *a: self._record(*a),
            acquire_cb=lambda *a, **k: self.acquire(*a, **k),
            probe_cb=self._probe_external,
            comfy_state_cb=self._comfy_state_for_fizgig,
        )
        self.basalt_proxy = BasaltProxy(self)
        self.acemusic_proxy = AceMusicProxy(self)

    # ---- 互換プロパティ (切り出し前の属性名) ----
    @property
    def comfy_soft_evicted(self) -> bool:
        return self.adapters["comfyui"].soft_evicted

    @comfy_soft_evicted.setter
    def comfy_soft_evicted(self, value: bool):
        self.adapters["comfyui"].soft_evicted = bool(value)

    @property
    def _acemusic_idle_since(self):
        return self.adapters["acemusic"].idle_since

    @_acemusic_idle_since.setter
    def _acemusic_idle_since(self, value):
        self.adapters["acemusic"].idle_since = value

    @property
    def fp_enabled(self):
        return self.fizgig.enabled

    @fp_enabled.setter
    def fp_enabled(self, value):
        self.fizgig.enabled = value

    @property
    def fp_pause_for(self):
        return self.fizgig.pause_for

    @fp_pause_for.setter
    def fp_pause_for(self, value):
        self.fizgig.pause_for = value

    @property
    def fp_poll_seconds(self):
        return self.fizgig.poll_seconds

    @fp_poll_seconds.setter
    def fp_poll_seconds(self, value):
        self.fizgig.poll_seconds = value

    @property
    def fp_resume_clear_seconds(self):
        return self.fizgig.resume_clear_seconds

    @fp_resume_clear_seconds.setter
    def fp_resume_clear_seconds(self, value):
        self.fizgig.resume_clear_seconds = value

    @property
    def fp_game_detect_seconds(self):
        return self.fizgig.game_detect_seconds

    @fp_game_detect_seconds.setter
    def fp_game_detect_seconds(self, value):
        self.fizgig.game_detect_seconds = value

    @property
    def fp_game_processes(self):
        return self.fizgig.game_processes

    @fp_game_processes.setter
    def fp_game_processes(self, value):
        self.fizgig.game_processes = value

    @property
    def fp_game_exclude(self):
        return self.fizgig.game_exclude

    @fp_game_exclude.setter
    def fp_game_exclude(self, value):
        self.fizgig.game_exclude = value

    @property
    def fp_fullscreen_detect(self):
        return self.fizgig.fullscreen_detect

    @fp_fullscreen_detect.setter
    def fp_fullscreen_detect(self, value):
        self.fizgig.fullscreen_detect = value

    @property
    def fp_steam_detect(self):
        return self.fizgig.steam_detect

    @fp_steam_detect.setter
    def fp_steam_detect(self, value):
        self.fizgig.steam_detect = value

    @property
    def _fp_state_path(self):
        return self.fizgig.state_path

    @_fp_state_path.setter
    def _fp_state_path(self, value):
        self.fizgig.state_path = value

    @property
    def fp_reasons(self):
        return self.fizgig.reasons

    @fp_reasons.setter
    def fp_reasons(self, value):
        self.fizgig.reasons = value

    @property
    def fp_paused_by_governor(self):
        return self.fizgig.paused_by_governor

    @fp_paused_by_governor.setter
    def fp_paused_by_governor(self, value):
        self.fizgig.paused_by_governor = value

    @property
    def fp_hold_seconds(self):
        return self.fizgig.hold_seconds

    @fp_hold_seconds.setter
    def fp_hold_seconds(self, value):
        self.fizgig.hold_seconds = value

    @property
    def fp_comfy_evict_idle_seconds(self):
        return self.fizgig.comfy_evict_idle_seconds

    @fp_comfy_evict_idle_seconds.setter
    def fp_comfy_evict_idle_seconds(self, value):
        self.fizgig.comfy_evict_idle_seconds = value

    @property
    def _fp_comfy_idle_since(self):
        return self.fizgig.comfy_idle_since

    @_fp_comfy_idle_since.setter
    def _fp_comfy_idle_since(self, value):
        self.fizgig.comfy_idle_since = value

    @property
    def _fp_holds(self):
        return self.fizgig.holds

    @_fp_holds.setter
    def _fp_holds(self, value):
        self.fizgig.holds = value

    @property
    def _fp_clear_since(self):
        return self.fizgig.clear_since

    @_fp_clear_since.setter
    def _fp_clear_since(self, value):
        self.fizgig.clear_since = value

    @property
    def _fp_game_since(self):
        return self.fizgig.game_since

    @_fp_game_since.setter
    def _fp_game_since(self, value):
        self.fizgig.game_since = value

    @property
    def _fp_game_candidate(self):
        return self.fizgig.game_candidate

    @_fp_game_candidate.setter
    def _fp_game_candidate(self, value):
        self.fizgig.game_candidate = value


    # ---- 裁定器への委譲 ----
    async def _probe_external(self, name: str) -> dict:
        if name not in self.external:
            return {}
        return await asyncio.to_thread(self.adapters[name].probe_raw)

    async def _comfy_state_for_fizgig(self):
        """Fizgig 裁定用の ComfyUI 状態。soft_evicted 中はモデル解放済み
        として常駐理由にしない (学習再開を優先。計画書 7.1)。"""
        comfy = self.services.get("comfyui")
        resident = (comfy is not None and comfy.is_target_open()
                    and not self.comfy_soft_evicted)
        queue_empty = None
        if comfy is not None and comfy.is_target_open():
            try:
                _, queue = await asyncio.to_thread(
                    http_util.http_json, "GET",
                    f"http://127.0.0.1:{comfy.target_port}/queue", None, 2.0)
                queue_empty = (not queue.get("queue_running")
                               and not queue.get("queue_pending"))
            except Exception:
                queue_empty = None
        return resident, queue_empty

    async def ensure_fizgig_paused(self, reason: str) -> bool:
        if reason == "comfyui":
            # 生成需要: soft 退避を解除し、常駐理由へ引き継ぐ
            self.comfy_soft_evicted = False
        return await self.fizgig.ensure_fizgig_paused(reason)

    def _fp_desired_reasons(self, *args, **kwargs):
        return self.fizgig.desired_reasons(*args, **kwargs)

    async def _fp_tick(self, *args, **kwargs):
        return await self.fizgig.tick(*args, **kwargs)

    async def _shutdown_acemusic(self, reason: str) -> bool:
        return await self.adapters["acemusic"].shutdown(reason)

    def _acemusic_idle_tick(self, cur: dict, now: float) -> bool:
        return self.adapters["acemusic"].idle_tick(cur, now)

    async def _ensure_acemusic_started(self, wait_ready: bool = False) -> dict:
        return await self.adapters["acemusic"].ensure_started(wait_ready)

    async def _handle_basalt_proxy(self, reader, writer):
        await self.basalt_proxy.handle(reader, writer)

    async def _handle_acemusic_proxy(self, reader, writer):
        await self.acemusic_proxy.handle(reader, writer)

    async def _handle(self, reader, writer):
        await handle_admin(self, reader, writer)

    # ---- 起動 ----------------------------------------------------------
    async def start(self):
        for host in self.admin_hosts:
            try:
                server = await asyncio.start_server(self._handle, host, self.admin_port)
                self.servers.append(server)
                logger.info(f"[governor] 管理API待機開始: http://{host}:{self.admin_port} (/status, /acquire, /release)")
            except Exception as e:
                # 管理APIが立たなくてもゲート本体は止めない。ただし黙らない。
                logger.error(f"[governor] 管理API起動失敗 ({host}:{self.admin_port}): {e}")
        if self.proxy_enabled:
            try:
                server = await asyncio.start_server(
                    self._handle_basalt_proxy, self.proxy_listen_host, self.proxy_listen_port
                )
                self.servers.append(server)
                logger.info(
                    f"[governor] Basalt前段プロキシ待機開始: "
                    f"http://{self.proxy_listen_host}:{self.proxy_listen_port} -> "
                    f"{self.proxy_target_host}:{self.proxy_target_port}"
                )
            except Exception as e:
                logger.error(f"[governor] Basalt前段プロキシ起動失敗: {e}")
        if self.aproxy_enabled:
            try:
                server = await asyncio.start_server(
                    self._handle_acemusic_proxy, self.aproxy_listen_host, self.aproxy_listen_port
                )
                self.servers.append(server)
                logger.info(
                    f"[governor] ACE Music APIプロキシ待機開始: "
                    f"http://{self.aproxy_listen_host}:{self.aproxy_listen_port} -> "
                    f"{self.aproxy_target_host}:{self.aproxy_target_port}"
                )
            except Exception as e:
                logger.error(f"[governor] ACE Music APIプロキシ起動失敗: {e}")
        if self.fp_enabled:
            asyncio.create_task(self.fizgig.loop())
            logger.info(
                f"[governor] Fizgig pause裁定を開始: pause_for={self.fp_pause_for} "
                f"resume_clear={self.fp_resume_clear_seconds}s game_detect={self.fp_game_detect_seconds}s"
            )
        if (
            self.acemusic_idle_enabled
            and self.acemusic_idle_shutdown_seconds > 0
            and "acemusic" in self.external
        ):
            asyncio.create_task(self.adapters["acemusic"].idle_loop())
            logger.info(
                f"[governor] ACE Music idle shutdown を開始: "
                f"{self.acemusic_idle_shutdown_seconds}s "
                f"(start_task={self.acemusic_start_task})"
            )
        if self.auto_enabled:
            asyncio.create_task(self._auto_acquire_loop())
            logger.info(
                f"[governor] 需要自動検知を開始: services={self.auto_services} "
                f"poll={self.auto_poll_seconds}s cooldown={self.auto_cooldown_seconds}s"
            )

    # ---- 需要自動検知 ----------------------------------------------------
    async def _auto_acquire_tick(self, probes=None):
        """auto_acquire の1周期。テストから直接通せるよう切り出してある。"""
        if probes is None:
            probes = {"basalt": _probe_basalt, "irodori": _probe_irodori,
                      "acemusic": _probe_acemusic}
        comfy = self.services.get("comfyui")
        comfy_resident = (comfy is not None and comfy.is_target_open()
                              and not self.comfy_soft_evicted)
        for service in self.auto_services:
            adapter = self.adapters.get(service)
            cfg = self.external.get(service)
            probe = probes.get(service)
            if adapter is None or cfg is None or probe is None:
                continue
            cur = await asyncio.to_thread(probe, cfg)
            prev = self._auto_prev.get(service)
            self._auto_prev[service] = cur
            if not comfy_resident:
                continue
            if not adapter.detect_demand(prev, cur):
                continue
            now = time.time()
            if now - self._auto_last_fired.get(service, 0.0) < self.auto_cooldown_seconds:
                continue
            self._auto_last_fired[service] = now
            logger.info(f"[governor] 需要を自動検知: service={service} state={cur}")
            await self.acquire(service, reason="auto-detected demand (polling)")

    async def _auto_acquire_loop(self):
        """Basalt / Irodori / ACE Music の需要をポーリング検知し、裁定を自動発火する。

        ComfyUI が常駐していない間は発火せず、基準値の更新だけ行う
        (決定ログとリースを無駄に汚さない)。クールダウンで連打を防ぐ。
        """
        while True:
            try:
                await asyncio.sleep(self.auto_poll_seconds)
                await self._auto_acquire_tick()
            except Exception as e:
                # ループが黙って死ぬと自動検知だけが止まるため、必ず記録して継続する
                logger.error(f"[governor] auto_acquire ループエラー: {e}")

    # ---- 決定ログ --------------------------------------------------------
    def _record(self, action: str, service: str, result: str, detail: str = ""):
        entry = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "action": action,
            "service": service,
            "result": result,
            "detail": detail,
        }
        self.decisions.append(entry)
        del self.decisions[:-50]
        logger.info(f"[governor] {action} service={service} result={result} {detail}".rstrip())

    # ---- 状態 ------------------------------------------------------------
    async def status(self) -> dict:
        gate_services = {}
        for name, mgr in self.services.items():
            gate_services[name] = {
                "listen_port": mgr.listen_port,
                "target_port": mgr.target_port,
                "target_open": mgr.is_target_open(),
                "active_connections": mgr.active_connections,
                "idle_seconds": round(time.time() - mgr.last_activity, 1),
                "idle_timeout": mgr.idle_timeout,
                "process_pid": mgr.process.pid if mgr.process else None,
                "suppress_remaining_seconds": round(
                    max(0.0, getattr(mgr, "suppress_until", 0.0) - time.time()), 1
                ),
            }

        comfy = self.services.get("comfyui")
        if comfy is not None and gate_services["comfyui"]["target_open"]:
            try:
                _, queue = await asyncio.to_thread(
                    _http_json, "GET", f"http://127.0.0.1:{comfy.target_port}/queue", None, 2.0
                )
                gate_services["comfyui"]["queue_running"] = len(queue.get("queue_running", []))
                gate_services["comfyui"]["queue_pending"] = len(queue.get("queue_pending", []))
            except Exception as e:
                gate_services["comfyui"]["queue_error"] = str(e)

        external: Dict[str, Any] = {}
        probes = []
        if "basalt" in self.external:
            probes.append(("basalt", asyncio.to_thread(self.adapters["basalt"].probe_raw)))
        if "irodori" in self.external:
            probes.append(("irodori", asyncio.to_thread(self.adapters["irodori"].probe_raw)))
        if "acemusic" in self.external:
            probes.append(("acemusic", asyncio.to_thread(self.adapters["acemusic"].probe_raw)))
        probes.append(("fizgig", asyncio.to_thread(probe_fizgig)))
        for name, coro in probes:
            try:
                external[name] = await coro
            except Exception as e:
                external[name] = {"reachable": False, "error": str(e)}

        return {
            "status": "ok",
            "gate_services": gate_services,
            "external_services": external,
            "basalt_proxy": {
                "enabled": self.proxy_enabled,
                "listen": f"{self.proxy_listen_host}:{self.proxy_listen_port}",
                "target": f"{self.proxy_target_host}:{self.proxy_target_port}",
            },
            "comfy_demand": {
                "busy_wait_seconds": self.comfy_busy_wait_seconds,
                "quiet_grace_seconds": self.comfy_quiet_grace_seconds,
                "poll_seconds": self.comfy_busy_poll_seconds,
                "basalt_last_active_age_s": (
                    round(max(0.0, time.time() - self._basalt_last_active_at), 1)
                    if self._basalt_last_active_at > 0 else None
                ),
            },
            "acemusic_proxy": {
                "enabled": self.aproxy_enabled,
                "listen": f"{self.aproxy_listen_host}:{self.aproxy_listen_port}",
                "target": f"{self.aproxy_target_host}:{self.aproxy_target_port}",
            },
            "fizgig_pause": {
                "enabled": self.fp_enabled,
                "pause_for": self.fp_pause_for,
                "reasons": sorted(self.fp_reasons),
                "holds": sorted(self._fp_holds),
                "paused_by_governor": self.fp_paused_by_governor,
                "game_candidate": self._fp_game_candidate,
                "comfy_evict_idle_seconds": self.fp_comfy_evict_idle_seconds,
            },
            "leases": self.leases,
            "acemusic_idle": {
                "enabled": self.acemusic_idle_enabled,
                "shutdown_seconds": self.acemusic_idle_shutdown_seconds,
                "idle_since": self._acemusic_idle_since,
                "start_task": self.acemusic_start_task,
            },
            "auto_acquire": {
                "enabled": self.auto_enabled,
                "poll_seconds": self.auto_poll_seconds,
                "services": self.auto_services,
                "cooldown_seconds": self.auto_cooldown_seconds,
            },
            "recent_decisions": self.decisions[-10:],
        }

    # ---- 裁定 ------------------------------------------------------------
    async def _evict_acemusic_for_basalt(self):
        """Basalt 需要前にアイドル ACE Music を解放する。

        戻り値: (evicted: bool, error: Optional[Tuple[int, dict]])
        作曲中 (busy/queued/loading)・リース保持中は絶対に落とさず、
        proxy_busy_wait_seconds 内で完了を待ってから退避する。
        待機上限を超えたら 409 busy (fail-closed)。
        到達不能・未ロードなら何もしない。
        """
        if not self.acemusic_evict_on_basalt_demand or "acemusic" not in self.external:
            return False, None
        adapter = self.adapters["acemusic"]
        deadline = time.time() + self.proxy_busy_wait_seconds
        while True:
            state = await asyncio.to_thread(adapter.probe_raw)
            if not state.get("reachable") or not (state.get("loaded") or state.get("loading")):
                return False, None
            busy = (state.get("busy") or state.get("queued") or state.get("loading")
                    or "acemusic" in self.leases)
            if not busy:
                ok = await adapter.shutdown("basalt demand")
                if ok:
                    return True, None
                return False, (500, {
                    "status": "evict_failed", "service": "basalt",
                    "message": "ACE Music shutdown failed; not starting Basalt load.",
                })
            if time.time() >= deadline:
                self._record("acquire", "basalt", "busy",
                             "acemusic busy/leased; not evicting")
                return False, (409, {
                    "status": "busy", "service": "basalt",
                    "message": "ACE Music is generating; not evicting.",
                })
            await asyncio.sleep(1.0)

    async def acquire(self, service: str, reason: str = "",
                      wait_ready: bool = False) -> Tuple[int, dict]:
        """需要申告。アイドルな ComfyUI が居れば早期 evict する。

        acemusic 申告では idle タイマーをリセットし、停止中なら
        ComfyUI 退避の裁定が通った後に起動タスクを発火する
        (scale-to-zero からの復帰)。wait_ready=True のときだけ
        ready まで待ってから返す。
        """
        if service not in KNOWN_SERVICES:
            return 400, {"status": "error", "message": f"unknown service: {service}"}

        async with self.lock:
            self.leases[service] = {"acquired_at": time.strftime("%Y-%m-%d %H:%M:%S"), "reason": reason}
            if service == "acemusic":
                self.adapters["acemusic"].idle_since = None

            if service in ("comfyui", "fizgig"):
                # ComfyUI / Fizgig の調停は既存フックが担う。申告の記録だけ行う。
                self._record("acquire", service, "granted", reason)
                return 200, {"status": "granted", "service": service, "evicted": []}

            # 対話需要の申告では、需要側がロードを始める前に Fizgig 学習の
            # pause 完了まで待つ。環境理由が見えるまでの遷移区間は hold が
            # 理由を保持する。pause できなければ busy を返す。
            if self.fp_enabled and service in self.fp_pause_for:
                if not await self.ensure_fizgig_paused(service):
                    self._record("acquire", service, "busy", "fizgig pause failed")
                    return 409, {
                        "status": "busy",
                        "service": service,
                        "message": "Fizgig training could not be paused.",
                    }

            evicted_extra: List[str] = []
            if service == "basalt":
                ace_evicted, ace_error = await self._evict_acemusic_for_basalt()
                if ace_error is not None:
                    return ace_error
                if ace_evicted:
                    evicted_extra.append("acemusic")

            comfy = self.services.get("comfyui")
            if comfy is None or not comfy.is_target_open():
                self.comfy_soft_evicted = False
                self._record("acquire", service, "granted", f"comfyui not resident. {reason}")
                result = {"status": "granted", "service": service, "evicted": list(evicted_extra)}
                if service == "acemusic":
                    result["acemusic"] = await self._ensure_acemusic_started(wait_ready)
                return 200, result

            if self.comfy_soft_evicted:
                # 既にソフト退避済み (モデル解放済み)。再 acquire のたびに
                # evict を再実行すると、需要側ロードで RAM 空きが減った
                # 2 回目にハード退避へ落ちてプロセス維持が無効になる
                # (2026-12-14 12:04 soft → 12:07 hard の実測)。
                self._record("acquire", service, "granted",
                             f"comfyui soft-evicted (models freed). {reason}")
                result = {"status": "granted", "service": service, "evicted": list(evicted_extra)}
                if service == "acemusic":
                    result["acemusic"] = await self._ensure_acemusic_started(wait_ready)
                return 200, result

            outcome = await self.adapters["comfyui"].evict(
                f"governor_acquire:{service}")
            if outcome["kind"] == "unknown":
                self._record("acquire", service, "unknown", outcome["detail"])
                return 409, {
                    "status": "unknown",
                    "service": service,
                    "message": "ComfyUI queue state unknown; not evicting (fail-closed).",
                }
            if outcome["kind"] == "busy":
                self._record("acquire", service, "busy",
                             f"comfyui queue running={outcome['running']} pending={outcome['pending']}")
                return 409, {
                    "status": "busy",
                    "service": service,
                    "message": "ComfyUI is generating; not evicting.",
                    "queue_running": outcome["running"],
                    "queue_pending": outcome["pending"],
                }
            granted = outcome["kind"] == "granted"
            result_status = "granted" if granted else "evict_failed"
            detail = f"evicted comfyui. {reason}"
            if outcome.get("soft"):
                detail += f" ({outcome.get('detail', 'soft')})"
            self._record("acquire", service, result_status, detail)
            result = {
                "status": result_status,
                "service": service,
                "evicted": (["comfyui"] if granted else []) + evicted_extra,
            }
            if service == "acemusic" and granted:
                result["acemusic"] = await self._ensure_acemusic_started(wait_ready)
            return (200 if granted else 500), result

    async def release(self, service: str) -> Tuple[int, dict]:
        if service not in KNOWN_SERVICES:
            return 400, {"status": "error", "message": f"unknown service: {service}"}
        self.leases.pop(service, None)
        if service == "acemusic":
            # idle カウントは release 時点から数え直す
            self.adapters["acemusic"].idle_since = None
        self._record("release", service, "released")
        return 200, {"status": "released", "service": service}

    def _basalt_last_activity_ts(self, state: dict, now: float) -> float:
        """Basalt が最後に推論活動した時刻 (ローカル観測・last_timings・last_request の最新) を返す。"""
        candidates = [self._basalt_last_active_at]
        for key in ("last_timings_at", "last_request_at"):
            val = state.get(key)
            if isinstance(val, (int, float)) and val > 0:
                candidates.append(float(val))
        return min(now, max(candidates))

    async def acquire_comfy_demand(self) -> Tuple[int, dict]:
        """ComfyUI 生成需要の裁定 (逆方向): Basalt 推論完了＋静寂猶予を待ってからアンロードする。

        Basalt 推論中や直後の会話ターン間 (quiet_grace_seconds 未満) は即 503 にせず、
        comfy_busy_wait_seconds まで待機してからアンロードし、ComfyUI へ渡す。
        待機上限を超えても空かない場合のみ busy を返す (fail-closed)。
        状態不明・到達不能では生成を止めない (Basalt 側の圧力ガードが緊急安全弁)。
        """
        async with self._comfy_demand_lock:
            evicted: List[str] = []
            t0 = time.time()
            deadline = t0 + self.comfy_busy_wait_seconds
            cfg = self.external.get("basalt")
            if cfg is not None:
                wait_logged = False
                while True:
                    state = await asyncio.to_thread(self.adapters["basalt"].probe_raw)
                    if not state.get("reachable") or not (state.get("loaded") or state.get("loading")):
                        break
                    is_busy = bool(
                        state.get("in_flight")
                        or state.get("running")
                        or state.get("queued")
                        or state.get("loading")
                    )
                    now = time.time()
                    if is_busy:
                        self._basalt_last_active_at = now
                        if now >= deadline:
                            self._record(
                                "acquire", "comfyui", "busy",
                                f"basalt busy after {now - t0:.1f}s: {state}",
                            )
                            return 409, {"status": "busy", "message": "Basalt is busy; retry the generation request."}
                        if not wait_logged:
                            logger.info("[governor] Basalt 推論中のため ComfyUI 需要の裁定を待機します...")
                            wait_logged = True
                        await asyncio.sleep(self.comfy_busy_poll_seconds)
                        continue

                    last_ts = self._basalt_last_activity_ts(state, now)
                    quiet_for = (now - last_ts) if last_ts > 0 else self.comfy_quiet_grace_seconds
                    if quiet_for < self.comfy_quiet_grace_seconds:
                        remaining_grace = self.comfy_quiet_grace_seconds - quiet_for
                        if now >= deadline:
                            self._record(
                                "acquire", "comfyui", "busy",
                                f"basalt quiet grace not met after {now - t0:.1f}s (quiet={quiet_for:.1f}s)",
                            )
                            return 409, {
                                "status": "busy",
                                "message": "Basalt was recently active; retry the generation request.",
                            }
                        if not wait_logged:
                            logger.info(
                                f"[governor] Basalt 推論直後のため静寂猶予 ({self.comfy_quiet_grace_seconds:.1f}s) を待機します..."
                            )
                            wait_logged = True
                        await asyncio.sleep(min(self.comfy_busy_poll_seconds, max(0.2, remaining_grace)))
                        continue

                    # ロード済み・静寂確定: アンロードして RAM/VRAM を明け渡させる
                    unload_url = cfg.get("unload_url", "http://127.0.0.1:8089/unload")
                    try:
                        await asyncio.to_thread(_http_json, "POST", unload_url, {}, 25.0)
                    except Exception as e:
                        self._record("acquire", "comfyui", "unload_failed", str(e))
                        return 200, {"status": "granted", "evicted": [], "warning": f"basalt unload failed: {e}"}
                    unload_deadline = time.time() + 25.0
                    while time.time() < unload_deadline:
                        state = await asyncio.to_thread(self.adapters["basalt"].probe_raw)
                        if not state.get("loaded"):
                            break
                        await asyncio.sleep(1.0)
                    self._record(
                        "acquire", "comfyui", "evicted_basalt",
                        f"waited={time.time() - t0:.1f}s quiet={quiet_for:.1f}s",
                    )
                    evicted.append("basalt")
                    break

            return await self._acquire_comfy_demand_acemusic(evicted, deadline)

    async def _acquire_comfy_demand_acemusic(
        self, evicted: List[str], deadline: Optional[float] = None
    ) -> Tuple[int, dict]:
        """ComfyUI 需要の逆裁定 (ACE Music 分、Phase B・既定無効)。

        生成中/キューあり/ロード中は deadline まで待機し、上限超過で busy。
        ready アイドルなら shutdown で解放する。無効時・到達不能・未ロードでは止めない。
        """
        if not self.acemusic_evict_on_comfy_demand or "acemusic" not in self.external:
            return 200, {"status": "granted", "evicted": evicted}
        wait_deadline = deadline if deadline is not None else time.time()
        while True:
            state = await asyncio.to_thread(self.adapters["acemusic"].probe_raw)
            if not state.get("reachable") or not (state.get("loaded") or state.get("loading")):
                return 200, {"status": "granted", "evicted": evicted}
            if state.get("busy") or state.get("queued") or state.get("loading"):
                if time.time() >= wait_deadline:
                    self._record("acquire", "comfyui", "busy", f"acemusic busy: {state}")
                    return 409, {"status": "busy", "message": "ACE Music is busy; retry the generation request."}
                await asyncio.sleep(self.comfy_busy_poll_seconds)
                continue
            break
        if await self.adapters["acemusic"].shutdown("comfyui demand"):
            evicted.append("acemusic")
        return 200, {"status": "granted", "evicted": evicted}

