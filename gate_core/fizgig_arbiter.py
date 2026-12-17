"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import json
import logging
import os
import time
from typing import Dict, List, Optional

import fizgig_hook

logger = logging.getLogger("lazy-gate.governor")


def probe_fizgig() -> dict:
    info = fizgig_hook.get_run_info()
    return {
        "reachable": info.get("state") != "offline",
        "training": bool(info.get("running", False)),
        "state": info.get("state"),
    }


# ---- ゲーム検知 (Fizgig pause 用) --------------------------------------
_DEFAULT_GAME_EXCLUDE = {
    "explorer.exe", "floorp.exe", "chrome.exe", "msedge.exe", "firefox.exe",
    "brave.exe", "code.exe", "windowsterminal.exe", "powershell.exe",
    "pwsh.exe", "cmd.exe", "conhost.exe", "discord.exe", "slack.exe",
    "vlc.exe", "mpv.exe", "potplayer64.exe", "obs64.exe", "hermes.exe",
    "applicationframehost.exe", "shellexperiencehost.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "textinputhost.exe", "dwm.exe",
    "python.exe", "pythonw.exe", "steam.exe", "steamwebhelper.exe",
}


def _foreground_window_info() -> Optional[dict]:
    """前面ウィンドウのプロセスとフルスクリーン判定 (Windows のみ)。

    ウィンドウは出さない・触らない。読むだけ。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        fullscreen = False
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
            m = mi.rcMonitor
            fullscreen = (
                rect.left <= m.left + 2 and rect.top <= m.top + 2
                and rect.right >= m.right - 2 and rect.bottom >= m.bottom - 2
            )
        name = ""
        exe = ""
        try:
            import psutil

            proc = psutil.Process(pid.value)
            name = proc.name()
            exe = proc.exe()
        except Exception:
            pass
        return {"pid": pid.value, "name": name, "exe": exe, "fullscreen": fullscreen}
    except Exception:
        return None


def _game_candidate(info: Optional[dict], game_processes: list, exclude: set,
                    fullscreen_detect: bool, steam_detect: bool) -> Optional[dict]:
    """前面ウィンドウ情報からゲーム候補を判定する純関数。"""
    if not info or not info.get("name"):
        return None
    name = info["name"].lower()
    exe = (info.get("exe") or "").lower().replace("/", "\\")
    if name in {g.lower() for g in game_processes}:
        return {**info, "via": "known_process"}
    if name in exclude:
        return None
    if steam_detect and "\\steamapps\\common\\" in exe:
        return {**info, "via": "steam"}
    if fullscreen_detect and info.get("fullscreen"):
        return {**info, "via": "fullscreen"}
    return None


def _desired_fizgig_reasons(basalt: dict, irodori: dict, comfy_resident: bool,
                            game_active: bool, pause_for: list,
                            acemusic: Optional[dict] = None) -> set:
    """環境状態から Fizgig を pause すべき理由の集合を決める純関数。"""
    reasons = set()
    if "comfyui" in pause_for and comfy_resident:
        reasons.add("comfyui")
    if "basalt" in pause_for and basalt.get("reachable") and (basalt.get("loaded") or basalt.get("loading")):
        reasons.add("basalt")
    if "irodori" in pause_for and irodori.get("reachable") and (irodori.get("loaded") or irodori.get("loading")):
        reasons.add("irodori")
    if "game" in pause_for and game_active:
        reasons.add("game")
    # ACE Music は公式に idle unload がなく、ready の間 VRAM を保持し続ける。
    # busy の間だけ理由にすると、アイドル常駐中に学習が再開して VRAM が
    # 競合するため、Basalt/Irodori と同じく loaded/loading を理由にする。
    # 解放は service stop / POST /api/shutdown (Phase B の idle shutdown 含む)。
    if (
        "acemusic" in pause_for and acemusic
        and acemusic.get("reachable")
        and (acemusic.get("loaded") or acemusic.get("loading"))
    ):
        reasons.add("acemusic")
    return reasons


class FizgigArbiter:
    """Fizgig 学習の pause/resume 裁定 (理由集合 + 需要 hold)。

    自分が pause した分だけ resume する。手動 pause は勝手に戻さない。
    需要 hold の不変条件は desired_reasons の docstring 参照。
    comfy_resident は Governor 側で soft_evicted を除いて渡す
    (モデル解放済みなら学習を再開させる。計画書 7.1)。
    """

    def __init__(self, fp_cfg=None, *, base_dir, record_cb=None,
                 acquire_cb=None, probe_cb=None, comfy_state_cb=None):
        fp = fp_cfg or {}
        self.enabled: bool = bool(fp.get("enabled", False))
        self.pause_for: List[str] = list(fp.get("pause_for", ["comfyui", "basalt", "irodori", "game"]))
        self.poll_seconds: float = float(fp.get("poll_seconds", 2.0))
        self.resume_clear_seconds: float = float(fp.get("resume_clear_seconds", 30.0))
        self.game_detect_seconds: float = float(fp.get("game_detect_seconds", 15.0))
        self.game_processes: List[str] = list(fp.get("game_processes", []))
        self.game_exclude: set = _DEFAULT_GAME_EXCLUDE | {
            str(x).lower() for x in fp.get("game_exclude_processes", [])
        }
        self.fullscreen_detect: bool = bool(fp.get("fullscreen_detect", True))
        self.steam_detect: bool = bool(fp.get("steam_detect", True))
        self.state_path = os.path.join(base_dir, "fizgig_pause_reasons.json")
        self.reasons: set = set()
        self.paused_by_governor: bool = False
        self.hold_seconds: float = float(fp.get("hold_seconds", 300.0))
        self.comfy_evict_idle_seconds: float = float(fp.get("comfy_evict_idle_seconds", 30.0))
        self.comfy_idle_since: Optional[float] = None
        self.holds: Dict[str, float] = {}
        self.clear_since: Optional[float] = None
        self.game_since: Optional[float] = None
        self.game_candidate: Optional[dict] = None
        self._record_cb = record_cb or (lambda *a: None)
        self._acquire_cb = acquire_cb
        self._probe_cb = probe_cb
        self._comfy_state_cb = comfy_state_cb
        self.load_state()

    def load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                state = json.load(f)
            self.reasons = set(state.get("reasons", []))
            self.paused_by_governor = bool(state.get("paused_by_governor", False))
            return
        except Exception:
            pass
        # 旧フックが pause したままなら責任を引き継ぐ
        try:
            if fizgig_hook._global_hook.was_paused_by_us:
                self.reasons = {"comfyui"}
                self.paused_by_governor = True
                fizgig_hook._global_hook._set_paused_by_us(False)
                self.save_state()
        except Exception:
            pass

    def save_state(self):
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"reasons": sorted(self.reasons),
                     "paused_by_governor": self.paused_by_governor},
                    f,
                )
        except Exception as e:
            logger.warning(f"[governor] Fizgig pause状態の保存に失敗: {e}")

    async def ensure_fizgig_paused(self, reason: str) -> bool:
        """理由を記録し、学習中なら pause する。生成を進めてよいか返す。"""
        if not self.enabled:
            return await asyncio.to_thread(fizgig_hook.pause_training_if_running)
        self.reasons.add(reason)
        # ComfyUI 常駐 (環境理由) に引き継がれるまで需要を保持する。
        # cold-start 失敗時は期限切れで自然に resume へ戻る。
        self.holds[reason] = time.time() + self.hold_seconds
        self.clear_since = None
        self.save_state()
        info = await asyncio.to_thread(fizgig_hook.get_run_info)
        if not info.get("running"):
            return True
        # pause はエポック終了時にしか効かず、VRAM 解放はその後。
        # 要求を送っただけで生成へ進めると競合するので、pause 完了まで待つ
        # (旧フック pause_training_if_running の待ちを governor 経路でも使う)。
        ok = await asyncio.to_thread(fizgig_hook.pause_training_if_running)
        if not ok:
            # 待機中に学習が終わった/pause 済みなら VRAM は空いている
            info = await asyncio.to_thread(fizgig_hook.get_run_info)
            ok = not info.get("running")
        if ok:
            self.paused_by_governor = True
            self.save_state()
            self._record_cb("fizgig_pause", "fizgig", "paused", f"reason={reason}")
        return ok

    def desired_reasons(self, basalt, irodori, comfy_resident, game_active, now,
                            acemusic=None):
        """環境理由に需要 hold を重ねた pause 理由集合を返す。

        hold は対応する環境理由 (ComfyUI 常駐 / Basalt・Irodori ロード中) を
        観測したら引き継いで外す。期限切れ hold (cold-start 失敗等) も外す。
        需要申告から環境理由が見えるまでの遷移区間で理由が消えないことが
        不変条件で、ここを壊すと需要側の起動中に学習が誤 resume する。
        """
        env = _desired_fizgig_reasons(
            basalt, irodori, comfy_resident, game_active, self.pause_for,
            acemusic=acemusic,
        )
        for reason in env:
            self.holds.pop(reason, None)
        self.holds = {r: exp for r, exp in self.holds.items() if exp > now}
        return env | set(self.holds)

    async def tick(self, basalt, irodori, comfy_resident, game_active, now,
                       game_candidate=None, comfy_queue_empty=None, acemusic=None):
        """pause 裁定の1周期。理由集合の更新と pause/resume 発火を行う。"""
        desired = self.desired_reasons(
            basalt, irodori, comfy_resident, game_active, now, acemusic=acemusic
        )
        if desired != self.reasons:
            logger.info(
                f"[governor] Fizgig pause理由: {sorted(self.reasons)} -> {sorted(desired)}"
                + (f" game={game_candidate}" if game_candidate else "")
            )
            self.reasons = desired
            self.save_state()

        if desired:
            self.clear_since = None
            # 学習が pause 待ちで、理由が ComfyUI 常駐だけなら、生成完了後の
            # ComfyUI を早めに evict して学習を再開させる。
            if (
                self.paused_by_governor
                and desired == {"comfyui"}
                and comfy_resident
                and comfy_queue_empty
                and self.comfy_evict_idle_seconds > 0
            ):
                if self.comfy_idle_since is None:
                    self.comfy_idle_since = now
                elif now - self.comfy_idle_since >= self.comfy_evict_idle_seconds:
                    self.comfy_idle_since = None
                    logger.info(
                        "[governor] Fizgig再開のため、アイドルなComfyUIをevictします"
                    )
                    await self._acquire_cb(
                        "manual", reason="fizgig resume: comfy idle after generation"
                    )
                    return
            else:
                self.comfy_idle_since = None
            run = await asyncio.to_thread(fizgig_hook.get_run_info)
            if run.get("running"):
                ok = await asyncio.to_thread(fizgig_hook.send_pause)
                if ok and not self.paused_by_governor:
                    self.paused_by_governor = True
                    self.save_state()
                    self._record_cb(
                        "fizgig_pause", "fizgig", "paused",
                        f"reasons={sorted(desired)}",
                    )
        else:
            if self.clear_since is None:
                self.clear_since = now
            if (
                self.paused_by_governor
                and now - self.clear_since >= self.resume_clear_seconds
            ):
                run = await asyncio.to_thread(fizgig_hook.get_run_info)
                if run.get("state") == "paused":
                    ok = await asyncio.to_thread(fizgig_hook.send_resume)
                    if ok:
                        self._record_cb("fizgig_pause", "fizgig", "resumed", "all reasons clear")
                # 学習が既に終わっている/再開済みなら責任だけ下ろす
                self.paused_by_governor = False
                self.save_state()

    async def loop(self):
        """対話需要がある間 Fizgig 学習を pause し、全て消えたら resume する。

        自分が pause した分だけ resume する。手動 pause は勝手に戻さない。
        """
        while True:
            try:
                await asyncio.sleep(self.poll_seconds)
                basalt = await self._probe_cb("basalt")
                irodori = await self._probe_cb("irodori")
                acemusic = await self._probe_cb("acemusic")
                comfy_resident, comfy_queue_empty = await self._comfy_state_cb()

                # ゲーム検知: 候補が一定時間続いたら理由にする (Alt+Tab 誤検知防止)
                info = await asyncio.to_thread(_foreground_window_info)
                candidate = _game_candidate(
                    info, self.game_processes, self.game_exclude,
                    self.fullscreen_detect, self.steam_detect,
                )
                self.game_candidate = candidate
                now = time.time()
                if candidate:
                    if self.game_since is None:
                        self.game_since = now
                else:
                    self.game_since = None
                game_active = (
                    self.game_since is not None
                    and now - self.game_since >= self.game_detect_seconds
                )

                await self.tick(
                    basalt, irodori, comfy_resident, game_active, now,
                    game_candidate=candidate,
                    comfy_queue_empty=comfy_queue_empty,
                    acemusic=acemusic,
                )
            except Exception as e:
                logger.error(f"[governor] fizgig_pause ループエラー: {e}")

