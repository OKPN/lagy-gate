"""
Fizgig VRAM調停フック
1. 順方向 (ComfyUI起動/生成時):
   - Fizgigが学習中であれば一時停止(pause)させ、ComfyUI終了時に学習を自動再開(resume)する。
   - Fizgigが未起動または学習していない時は、即座にスルーして0秒で処理を完了する。
2. 逆方向 (Fizgig側で学習開始/再開/Continue時):
   - Fizgigの学習開始を検知したら、ComfyUIがアイドルなら即座にComfyUIを停止してGPUを明け渡す。
   - もしComfyUIで生成中なら、Fizgigを一時待機(pause)させて生成完了を待ち、生成完了直後にComfyUIを停止してFizgigを再開(resume)する。
"""

import http.cookiejar
import json
import logging
import os
import re
import time
import urllib.request
from typing import Optional, Dict, Any

logger = logging.getLogger("lazy-gate.fizgig")

# 接続先は config.json の governor.external_services[fizgig] で指定する:
#   base_url   … Fizgig Web UI の接続先。現行は cage (WSL) の Fizgig で、
#                Windows の 127.0.0.1:8084 が WSL の localhost 転送で届く。
#   prefs_path … web_password の読み取り元。パスワードを config に平文で
#                置かないため prefs から読む (cage / Windows 両 prefs は
#                同一パスワードであることを 2026-12-11 に確認済み。
#                片方だけ変更したらここも合わせること)。
# base_url 未指定時は従来通り prefs の web_port で 127.0.0.1 へ接続する。
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DEFAULT_PREFS_PATH = r"E:\GenAIs\Fizgig\user_data\prefs.json"
PREFS_PATH = DEFAULT_PREFS_PATH

# 「自分がFizgigをポーズした」という事実の永続化先。
# ゲートが再起動しても責任が消えないよう、メモリ上のフラグだけでなくファイルにも残す。
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fizgig_pause_state.json")


class FizgigHook:
    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.token = None
        self.port = 8081
        self.password = ""
        self.base_url = None
        self.prefs_path = DEFAULT_PREFS_PATH
        self._session_base_url = None
        self.was_paused_by_us = self._load_paused_state()

    @staticmethod
    def _load_paused_state() -> bool:
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("paused_by_us", False))
        except Exception:
            return False

    def _set_paused_by_us(self, value: bool):
        self.was_paused_by_us = value
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump({"paused_by_us": value}, f)
        except Exception as e:
            logger.warning(f"[Fizgig連動] ポーズ状態の保存に失敗: {e}")

    def _load_connection_config(self):
        """config.json の fizgig 登録から接続先を読む。失敗時は既定値のまま。"""
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                config = json.load(f)
            services = (config.get("governor") or {}).get("external_services") or []
            for svc in services:
                if svc.get("name") == "fizgig":
                    base_url = str(svc.get("base_url") or "").strip().rstrip("/")
                    self.base_url = base_url or None
                    prefs_path = str(svc.get("prefs_path") or "").strip()
                    self.prefs_path = prefs_path or DEFAULT_PREFS_PATH
                    return
        except Exception:
            pass

    def _load_prefs(self):
        if os.path.exists(self.prefs_path):
            try:
                with open(self.prefs_path, "r", encoding="utf-8") as f:
                    prefs = json.load(f)
                    self.port = int(prefs.get("web_port", 8081))
                    self.password = prefs.get("web_password", "")
            except Exception:
                pass

    def _get_base_url(self):
        self._load_connection_config()
        self._load_prefs()
        base_url = self.base_url or f"http://127.0.0.1:{self.port}"
        if base_url != self._session_base_url:
            # 接続先が変わったら旧サーバのセッション (cookie/token) は捨てる
            self.cj = http.cookiejar.CookieJar()
            self.opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(self.cj)
            )
            self.token = None
            self._session_base_url = base_url
        return base_url

    def _remember_token(self, resp):
        token = resp.headers.get("X-Fizgig-Token")
        if token:
            self.token = token

    def _ensure_session(self, base_url):
        if self.token:
            return True
        try:
            req = urllib.request.Request(base_url + "/")
            with self.opener.open(req, timeout=2.0) as resp:
                html = resp.read().decode("utf-8", errors="replace")

            m = re.search(r'name="fizgig-token" content="([^"]+)"', html)
            if not m:
                return False
            self.token = m.group(1)

            if self.password:
                login_data = json.dumps({"password": self.password}).encode("utf-8")
                login_req = urllib.request.Request(
                    base_url + "/api/login",
                    data=login_data,
                    headers={"X-Fizgig-Token": self.token, "Content-Type": "application/json"}
                )
                with self.opener.open(login_req, timeout=2.0) as resp:
                    self._remember_token(resp)
                    resp.read()
            return True
        except Exception:
            self.token = None
            return False

    def get_run_info(self) -> Dict[str, Any]:
        """Fizgigの実行状態を取得"""
        try:
            base_url = self._get_base_url()
            if not self._ensure_session(base_url):
                return {"running": False, "state": "offline"}

            req = urllib.request.Request(
                base_url + "/api/run",
                headers={"X-Fizgig-Token": self.token}
            )
            with self.opener.open(req, timeout=2.0) as resp:
                self._remember_token(resp)
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            self.token = None
            return {"running": False, "state": "offline"}

    def check_is_training(self) -> bool:
        """Fizgigが今まさに学習中かどうかを高速判定 (所要時間: 0.02秒)"""
        info = self.get_run_info()
        return bool(info.get("running", False))

    def send_pause(self) -> bool:
        """Fizgigに一時停止(pause)リクエストを送信"""
        base_url = self._get_base_url()
        try:
            if not self._ensure_session(base_url):
                return False
            pause_req = urllib.request.Request(
                base_url + "/api/pause",
                data=b"{}",
                headers={"X-Fizgig-Token": self.token, "Content-Type": "application/json"}
            )
            with self.opener.open(pause_req, timeout=5.0) as resp:
                self._remember_token(resp)
                resp.read()
            # ゲート側がポーズを送った以上、その再開責任はゲートにある (再起動を跨いで永続化)
            self._set_paused_by_us(True)
            return True
        except Exception as e:
            logger.error(f"[Fizgig連動] pause送信失敗: {e}")
            return False

    def send_resume(self) -> bool:
        """Fizgigに再開(resume)リクエストを送信"""
        base_url = self._get_base_url()
        try:
            if not self._ensure_session(base_url):
                return False
            resume_req = urllib.request.Request(
                base_url + "/api/resume",
                data=b"{}",
                headers={"X-Fizgig-Token": self.token, "Content-Type": "application/json"}
            )
            with self.opener.open(resume_req, timeout=5.0) as resp:
                self._remember_token(resp)
                resp.read()
            self._set_paused_by_us(False)
            return True
        except Exception as e:
            logger.error(f"[Fizgig連動] resume送信失敗: {e}")
            return False

    def pause_training_if_running(self, max_wait_seconds=None) -> bool:
        """
        [順方向] ComfyUI起動前または生成命令受信時:
        学習中であれば一時停止を送り、安全に停止するまで待機。
        学習していなければ何もしない(所要時間 0.02秒)。

        ポーズは現在のエポック終了時にしか効かないため、待ち時間に上限を設けない
        (max_wait_seconds はテスト用に明示指定された場合のみ有効)。
        上限で諦めて「VRAMが空いていないまま続行」することはしない:
        ポーズを送れなかった場合は False を返し、呼び出し側が起動を中止する。
        戻り値が False でも学習中かどうかは呼び出し側が check_is_training で切り分ける
        (学習していない場合も False を返すため)。
        """
        if not self.check_is_training():
            return False

        logger.info("[Fizgig連動] Fizgigで学習中のプロセスを検知しました！一時停止(pause)を要請します...")
        if not self.send_pause():
            return False

        logger.info("[Fizgig連動] 一時停止リクエスト送信完了。現在のエポック終了とVRAM解放を待機中...")
        start_t = time.time()
        last_log_t = start_t
        while True:
            time.sleep(1.5)
            try:
                info = self.get_run_info()
                if not info.get("running") and info.get("state") == "paused":
                    logger.info(f"[Fizgig連動] ポーズ完了確認！VRAM解放完了。ComfyUIの起動へ移行します。(待機時間: {round(time.time() - start_t, 1)}s)")
                    self._set_paused_by_us(True)
                    return True
                if not info.get("running") and info.get("state") == "offline":
                    # Fizgig自体が消えたなら、空けるべきVRAMもない
                    logger.info("[Fizgig連動] Fizgigがオフラインになりました。待機を終了します。")
                    self._set_paused_by_us(False)
                    return False
            except Exception:
                pass
            now = time.time()
            if max_wait_seconds is not None and now - start_t >= max_wait_seconds:
                # ポーズ要求は送信済みなので was_paused_by_us は True のまま残す。
                # エポック終了後に実際にポーズした時点で、ComfyUI停止時または
                # ゲート起動時の復旧処理が resume する。
                logger.warning("[Fizgig連動] ポーズ待機がタイムアウトしました。ComfyUIの起動は中止されます。")
                return False
            if now - last_log_t >= 30:
                logger.info(f"[Fizgig連動] ポーズ待機中... (経過: {round(now - start_t, 1)}s)")
                last_log_t = now

    def resume_training_if_paused(self):
        """[順方向] ComfyUI停止時、もし起動時に一時停止させていた場合、学習を自動再開"""
        if not self.was_paused_by_us:
            return

        self._set_paused_by_us(False)

        # すでにFizgigが実行中(running)であれば重複してresumeを送らない(HTTP 400 Bad Request防止)
        if self.check_is_training():
            logger.info("[Fizgig連動] Fizgigは既に実行中のため、自動再開リクエストをスキップします。")
            return

        logger.info("[Fizgig連動] ComfyUIが停止したため、Fizgigの学習を自動再開(resume)します...")
        if self.send_resume():
            logger.info("[Fizgig連動] 学習の自動再開リクエストを完了しました！")

    @staticmethod
    def is_comfyui_generating(target_port=18188) -> bool:
        """ComfyUIが現在画像を生成中かどうかをキューから直接確認"""
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{target_port}/queue")
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                running = data.get("queue_running", [])
                pending = data.get("queue_pending", [])
                return len(running) > 0 or len(pending) > 0
        except Exception:
            return False


_global_hook = FizgigHook()


def pause_training_if_running() -> bool:
    return _global_hook.pause_training_if_running()


def resume_training_if_paused():
    _global_hook.resume_training_if_paused()


def check_is_training() -> bool:
    return _global_hook.check_is_training()


def get_run_info() -> Dict[str, Any]:
    return _global_hook.get_run_info()


def send_pause() -> bool:
    return _global_hook.send_pause()


def send_resume() -> bool:
    return _global_hook.send_resume()


def is_comfyui_generating(target_port=18188) -> bool:
    return FizgigHook.is_comfyui_generating(target_port)
