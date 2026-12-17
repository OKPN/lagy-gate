"""
lazy-gate: ローカル生成AI向け Scale-to-Zero リバースプロキシ
オンデマンドでプロセスを自動起動し、アイドル時に安全に自動終了してVRAM/RAMを解放する。
Fizgig (LoRA学習ツール) との双方向 VRAM 調停フックを標準搭載。
- 順方向: ComfyUI起動/生成命令受信時に、Fizgig学習中ならpauseしてVRAM確保
  ※ただしFizgig学習中は、単なるヘルスチェックやGETアクセスでのComfyUI起動を抑止し、
    明示的な画像生成(POST /prompt)の時のみFizgigを退避させて起動する(ゾンビ復活防止)。
- 逆方向: Fizgig学習開始/再開/Continue時に、ComfyUIがアイドルなら即停止、生成中なら生成完了を待って停止
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from typing import Optional

import fizgig_hook
import governor

LOG_PATH = os.path.join(os.path.dirname(__file__), "lazy-gate.log")

file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
formatter = logging.Formatter("%(asctime)s [%(levelname)s] [lazy-gate] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
file_handler.setFormatter(formatter)

logger = logging.getLogger("lazy-gate")
logger.setLevel(logging.INFO)
logger.addHandler(file_handler)
# pythonw.exe (コンソールなし) で起動された場合は stderr が無いので付けない。
# コンソールウィンドウを画面に出さないための起動形。
if sys.stderr is not None:
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

# fizgig / governor loggerも同じハンドラを使用
for _name in ("lazy-gate.fizgig", "lazy-gate.governor"):
    _sub = logging.getLogger(_name)
    _sub.setLevel(logging.INFO)
    _sub.addHandler(file_handler)
    if sys.stderr is not None:
        _sub.addHandler(stream_handler)
    _sub.propagate = False


PASSIVE_REQUEST_MARKERS = (
    b"GET /ws?",
    b"GET /queue",
    b"GET /api/queue",
    b"GET /system_stats",
    b"GET /api/system_stats",
    b"HEAD /",
)


def is_passive_request(data: bytes) -> bool:
    """ブラウザの自動ポーリングや死活監視など、アイドルタイマーをリセットしない受動通信か判定する"""
    return any(marker in data for marker in PASSIVE_REQUEST_MARKERS)


class ServiceManager:
    def __init__(self, name: str, config: dict):
        self.name = name
        self.config = config
        self.listen_host = config.get("listen_host", "0.0.0.0")
        self.listen_port = config["listen_port"]
        self.target_host = config.get("target_host", "127.0.0.1")
        self.target_port = config["target_port"]
        self.command = config["command"]
        self.cwd = config.get("cwd", None)
        self.idle_timeout = config.get("idle_timeout", 300)
        self.startup_timeout = config.get("startup_timeout", 90)

        self.process: Optional[subprocess.Popen] = None
        self.active_connections = 0
        self._idle_loop_ticks = 0
        self.last_activity = time.time()
        self.last_stopped_at = 0.0
        # governor が evict した直後のゾンビ復活抑止期限 (epoch 秒)。
        # ブラウザ再接続などの非生成アクセスでは再起動せず、POST /prompt のみ解除する。
        self.suppress_until = 0.0
        self.governor = None  # main() が Governor 起動後に差し込む
        self.lock = asyncio.Lock()
        self.server: Optional[asyncio.Server] = None

    def is_target_open(self) -> bool:
        """ターゲットポートが開いているか確認"""
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            try:
                s.connect((self.target_host, self.target_port))
                return True
            except (socket.error, ConnectionRefusedError, TimeoutError):
                return False

    async def ensure_started(self):
        """プロセスが起動していなければ起動し、ポートが開くまで待機"""
        async with self.lock:
            self.last_activity = time.time()
            if self.is_target_open():
                return

            if self.process is None or self.process.poll() is not None:
                # ComfyUI起動時のみ、もしFizgigが学習中であれば一時停止(pause)してVRAMを空ける
                # ポーズできなかったのにVRAMが空いていないまま起動するとOOMするため、
                # 学習が続いている場合は起動自体を中止する (クライアントは再送できる)。
                if self.name == "comfyui":
                    paused = await self._pause_fizgig()
                    if not paused and await asyncio.to_thread(fizgig_hook.check_is_training):
                        logger.error("[comfyui] Fizgigの学習をポーズできなかったため、ComfyUIの起動を中止します。")
                        raise RuntimeError("ComfyUI startup aborted: Fizgig training could not be paused.")

                logger.info(f"[{self.name}] 起動リクエストを検知しました。サーバーを起動します...")
                logger.info(f"[{self.name}] 実行コマンド: {self.command}")

                # Windowsで新しいコンソールウィンドウまたはバックグラウンドで起動
                self.process = subprocess.Popen(
                    self.command,
                    cwd=self.cwd,
                    shell=True,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                )
                self.last_activity = time.time()
                logger.info(f"[{self.name}] プロセス起動完了 (PID: {self.process.pid})。起動待機中...")

            # ターゲットポートが開くまで待機
            start_time = time.time()
            while time.time() - start_time < self.startup_timeout:
                self.last_activity = time.time()
                if self.is_target_open():
                    logger.info(f"[{self.name}] ターゲットポート ({self.target_port}) の待機を確認しました！接続可能。")
                    self.last_activity = time.time()
                    return

                # ComfyUIコールドスタート進行中にFizgigが学習を開始/再開した場合、起動を中止してクリーンアップ
                if self.name == "comfyui" and fizgig_hook.check_is_training():
                    logger.warning("[comfyui] コールドスタート待機中にFizgigの学習開始を検知！起動を中止してプロセスを終了します。")
                    self.stop_service(reason="Fizgig学習開始によるコールドスタート中止")
                    raise RuntimeError("ComfyUI startup aborted due to Fizgig training start.")

                # プロセスがクラッシュまたは外部停止していないか確認
                if self.process is None:
                    raise RuntimeError(f"Service {self.name} process was terminated during startup.")
                if self.process.poll() is not None:
                    exit_code = self.process.poll()
                    logger.error(f"[{self.name}] プロセスが異常終了しました (ExitCode: {exit_code})")
                    self.stop_service(reason=f"premature_exit_{exit_code}")
                    raise RuntimeError(f"Service {self.name} exited prematurely with code {exit_code}.")
                await asyncio.sleep(0.5)

            # タイムアウトした場合はプロセスツリーを安全に道連れ終了する
            logger.error(f"[{self.name}] 起動タイムアウト ({self.startup_timeout}s)。起動途中のプロセスをクリーンアップします。")
            self.stop_service(reason="startup_timeout")
            raise TimeoutError(f"Service {self.name} did not start within {self.startup_timeout}s.")

    def stop_service(self, reason="idle"):
        """プロセスツリー全体を強制終了"""
        if self.process:
            pid = self.process.pid
            logger.info(f"[{self.name}] プロセスツリーを終了します (理由: {reason}, PID: {pid})...")
            try:
                # Windowsで子プロセス含めて確実に終了
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception as e:
                logger.warning(f"[{self.name}] taskkill エラー: {e}")
            self.process = None

        # セーフティネット: もしターゲットポートがまだ開いていたら(子プロセス孤立対策)、ポートの持ち主を強制終了
        if self.is_target_open():
            try:
                import psutil
                orphan_pids = {
                    conn.pid
                    for conn in psutil.net_connections(kind="inet")
                    if conn.laddr.port == self.target_port and conn.pid
                }
                for orphan_pid in orphan_pids:
                    logger.info(f"[{self.name}] 孤立したターゲットプロセス (PID: {orphan_pid}) を検出。強制終了します...")
                    result = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(orphan_pid)],
                        capture_output=True,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    if result.returncode != 0:
                        # 管理者権限で起動された孤立プロセスは、非昇格の gate からは
                        # 終了できない (実測 2026-12-11)。失敗を黙らず理由を残す。
                        detail = (result.stderr or result.stdout or b"").decode("cp932", errors="replace").strip()
                        logger.warning(
                            f"[{self.name}] 孤立プロセス (PID: {orphan_pid}) の終了に失敗 "
                            f"(taskkill exit={result.returncode}): {detail}"
                        )
            except Exception as e:
                logger.warning(f"[{self.name}] ポート占有プロセス終了エラー: {e}")

        self.last_stopped_at = time.time()
        logger.info(f"[{self.name}] プロセス終了完了。メモリ解放。")

        # ComfyUI停止時、Fizgig再開は governor の理由集合が全部消えた時点で
        # ループが行う (Basalt/ゲーム等の理由が残っていれば再開しない)。
        if self.name == "comfyui":
            self._resume_fizgig()

    async def _pause_fizgig(self) -> bool:
        """Fizgig を退避させる。governor 有効時は理由集合で管理する。"""
        if self.governor is not None and self.governor.fp_enabled:
            return await self.governor.ensure_fizgig_paused("comfyui")
        return await asyncio.to_thread(fizgig_hook.pause_training_if_running)

    def _resume_fizgig(self):
        """Fizgig 再開。governor 有効時は理由が全部消えた時点でループが再開する。"""
        if self.governor is not None and self.governor.fp_enabled:
            return
        fizgig_hook.resume_training_if_paused()

    async def handle_connection(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter):
        """クライアントからの接続をターゲットへプロキシ"""
        self.active_connections += 1

        initial_data = b""
        is_passive_conn = False

        try:
            # 起動中・停止中を問わず最初のパケット(HTTPリクエストライン)を先読みし、能動/受動を判定する
            try:
                initial_data = await asyncio.wait_for(client_reader.read(4096), timeout=3.0)
            except asyncio.TimeoutError:
                initial_data = b""

            if not initial_data:
                client_writer.close()
                await client_writer.wait_closed()
                self.active_connections -= 1
                return

            is_passive_conn = is_passive_request(initial_data)

            # 生成需要の裁定: Basalt 推論完了＋静寂猶予を待ってからアンロードさせる。
            # 待機上限を超えても Basalt 推論中なら転送せず 503 (Retry-After 付き)。
            if self.name == "comfyui" and b"POST /prompt" in initial_data and self.governor is not None:
                code, result = await self.governor.acquire_comfy_demand()
                if result.get("status") == "busy":
                    logger.info("[comfyui] Basalt 推論中のため生成リクエストを抑止しました。")
                    body = b'{"status": "busy", "message": "Basalt is busy. Retry the generation request."}'
                    resp = (
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        b"Retry-After: 15\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: close\r\n\r\n" + body
                    )
                    client_writer.write(resp)
                    await client_writer.drain()
                    client_writer.close()
                    try:
                        await client_writer.wait_closed()
                    except Exception:
                        pass
                    self.active_connections -= 1
                    return

            # ターゲットポートがまだ開いていない場合の起動ハンドリング
            if not self.is_target_open():
                # governor evict 直後の抑止期間: 明示的な生成命令以外では再起動しない
                # (開きっぱなしのブラウザタブや AIroCanvas の再接続によるゾンビ復活防止)。
                if (
                    self.name == "comfyui"
                    and time.time() < self.suppress_until
                    and b"POST /prompt" not in initial_data
                    and not self.lock.locked()
                ):
                    body = b'{"status": "sleeping", "message": "Evicted by governor. Submit POST /prompt to start ComfyUI.", "queue_running": [], "queue_pending": []}'
                    resp = (
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: close\r\n\r\n" + body
                    )
                    client_writer.write(resp)
                    await client_writer.drain()
                    client_writer.close()
                    try:
                        await client_writer.wait_closed()
                    except Exception:
                        pass
                    self.active_connections -= 1
                    return
                if self.name == "comfyui" and b"POST /prompt" in initial_data:
                    self.suppress_until = 0.0

                if self.name == "comfyui" and is_passive_conn and not self.lock.locked():
                    body = b'{"status": "sleeping", "queue_running": [], "queue_pending": []}'
                    resp = (
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: close\r\n\r\n" + body
                    )
                    client_writer.write(resp)
                    await client_writer.drain()
                    client_writer.close()
                    try:
                        await client_writer.wait_closed()
                    except Exception:
                        pass
                    self.active_connections -= 1
                    return

                # ComfyUI宛てのリクエストで、もしFizgigが学習中の場合:
                # 単なるブラウザの自動再接続・ステータス確認(GET)でFizgigをpauseしてComfyUIをゾンビ起動させない！
                if self.name == "comfyui":
                    is_training = await asyncio.to_thread(fizgig_hook.check_is_training)
                    if is_training:
                        # 明示的な画像生成命令 (POST /prompt) 以外は弾く
                        if b"POST /prompt" not in initial_data:
                            first_line = initial_data.split(b"\r\n")[0].decode("utf-8", errors="replace")
                            logger.info(f"[comfyui] Fizgig学習中のため、非生成アクセスによるComfyUI起動を抑止しました。(要求: {first_line})")
                            body = b'{"status": "busy", "message": "Fizgig is currently training. Submit POST /prompt to start ComfyUI."}'
                            resp = (
                                b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Type: application/json; charset=utf-8\r\n"
                                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                                b"Connection: close\r\n\r\n" + body
                            )
                            client_writer.write(resp)
                            await client_writer.drain()
                            client_writer.close()
                            self.active_connections -= 1
                            return

                        logger.info("[comfyui] Fizgig学習中に明示的な生成リクエスト (POST /prompt) を検知！Fizgigを退避してComfyUIを起動します...")

                await self.ensure_started()
            elif self.name == "comfyui" and b"POST /prompt" in initial_data:
                # ComfyUIが既に起動済みでも、生成命令(POST /prompt)を検知したらFizgigが学習中であれば一時停止してVRAMを空ける
                # ポーズできないまま転送すると学習と生成がVRAMを取り合うため、転送せず503で返す
                # (この時点ではまだバックエンドへ何も送っていないので、クライアントは安全に再送できる)。
                logger.info("[comfyui] 生成命令 (POST /prompt) を検知！Fizgigの退避を確認します...")
                paused = await self._pause_fizgig()
                if not paused and await asyncio.to_thread(fizgig_hook.check_is_training):
                    logger.error("[comfyui] Fizgigの学習をポーズできなかったため、生成リクエストを転送しません。")
                    body = b'{"status": "busy", "message": "Fizgig is training and could not be paused."}'
                    resp = (
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                        b"Connection: close\r\n\r\n" + body
                    )
                    client_writer.write(resp)
                    await client_writer.drain()
                    client_writer.close()
                    try:
                        await client_writer.wait_closed()
                    except Exception:
                        pass
                    self.active_connections -= 1
                    return

            if not is_passive_conn:
                self.last_activity = time.time()

            target_reader, target_writer = await asyncio.open_connection(self.target_host, self.target_port)
            target_writer.write(initial_data)
            await target_writer.drain()
        except Exception as e:
            logger.error(f"[{self.name}] 接続転送失敗: {e}")
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass
            self.active_connections -= 1
            return

        async def forward(source_reader: asyncio.StreamReader, dest_writer: asyncio.StreamWriter, direction: str, is_passive: bool):
            try:
                while True:
                    data = await source_reader.read(65536)
                    if not data:
                        break

                    # Keep-Alive等で後続リクエストに生成命令(POST /prompt)が来た場合も検知する
                    if direction == "client->target":
                        if self.name == "comfyui" and b"POST /prompt" in data:
                            logger.info("[comfyui] 生成命令 (POST /prompt) を検知！Fizgigの退避を確認します...")
                            paused = await self._pause_fizgig()
                            if not paused and await asyncio.to_thread(fizgig_hook.check_is_training):
                                # 既に流れている接続は安全に止められないため、転送は続けるが
                                # VRAM調停に失敗した事実は必ずログに残す
                                logger.error("[comfyui] Fizgigの学習をポーズできないまま生成リクエストを転送します (VRAM競合の可能性)。")
                            self.last_activity = time.time()
                        elif not is_passive_request(data):
                            if not is_passive:
                                self.last_activity = time.time()
                    elif not is_passive:
                        self.last_activity = time.time()

                    dest_writer.write(data)
                    await dest_writer.drain()
            except Exception:
                pass
            finally:
                try:
                    dest_writer.close()
                    await dest_writer.wait_closed()
                except Exception:
                    pass

        try:
            t1 = asyncio.create_task(forward(client_reader, target_writer, "client->target", is_passive_conn))
            t2 = asyncio.create_task(forward(target_reader, client_writer, "target->client", is_passive_conn))
            done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            self.active_connections -= 1
            if not is_passive_conn:
                self.last_activity = time.time()

    async def check_idle_loop(self):
        """定期的にアイドル監視を行い、条件を満たせば停止"""
        while True:
            try:
                await asyncio.sleep(10)
                if self.server is None or not self.server.is_serving():
                    logger.warning(f"[{self.name}] リスナーソケット ({self.listen_port}) が停止していたため再起動します...")
                    self.server = await asyncio.start_server(
                        self.handle_connection, self.listen_host, self.listen_port
                    )

                if self.lock.locked():
                    self.last_activity = time.time()
                    continue

                if self.is_target_open() or (self.process and self.process.poll() is None):
                    # ComfyUIの場合: キューに画像生成が残っていれば絶対に停止せずタイマーをリセット
                    if self.name == "comfyui":
                        is_generating = await asyncio.to_thread(fizgig_hook.is_comfyui_generating, self.target_port)
                        if is_generating:
                            self.last_activity = time.time()
                            continue

                    # キューが空（または他サービス）の場合:
                    # ブラウザがタブを開いてWebSocketを繋いだままでも、能動操作/生成完了からidle_timeout経過で自動停止
                    idle_time = time.time() - self.last_activity
                    # アイドル停止が発火しない事案 (2026-11-14) の切り分け用に、
                    # 約5分ごとに監視状態をログへ残す (カウンタのリークや時刻の停滞が見えるように)
                    self._idle_loop_ticks += 1
                    if self._idle_loop_ticks % 30 == 0:
                        logger.info(f"[{self.name}] アイドル監視: 経過 {idle_time:.0f}s / 停止まで {self.idle_timeout}s, 接続数 {self.active_connections}, ターゲット到達 {self.is_target_open()}")
                    if idle_time >= self.idle_timeout:
                        self.stop_service(reason=f"idle_timeout_{self.idle_timeout}s")
            except Exception as e:
                logger.error(f"[{self.name}] check_idle_loop エラー: {e}")

    async def check_fizgig_reverse_loop(self):
        """
        [逆方向調停: Fizgig優先]
        Fizgig側で学習の開始・再開・Continueがあった場合、
        ComfyUIのアイドル停止(10分)を待たずに即座にGPUを明け渡す。
        
        ユーザー指示: '生成も待つようにしてほしい'
        - ComfyUIがアイドル(生成していない)の場合:
          -> 即座にComfyUIを停止(kill)してVRAMを解放する。
        - ComfyUIが現在画像を生成中の場合:
          -> Fizgigを一時退避(pause)させてモデルロードによるOOMを防ぎ、
          -> ComfyUIの生成完了を待ってからComfyUIを停止し、
          -> その後Fizgigを再開(resume)する。
        """
        while True:
            try:
                await asyncio.sleep(2.0)

                # ComfyUIが起動していないなら監視不要
                if not self.is_target_open() and (self.process is None or self.process.poll() is not None):
                    continue

                # Fizgigの実行状態を確認 (0.02秒)
                is_training = await asyncio.to_thread(fizgig_hook.check_is_training)
                if not is_training:
                    continue

                logger.info("[Fizgig逆連携] Fizgigの学習開始/再開を検知しました！ComfyUIの状態を確認します...")

                # ComfyUIが生成中かどうかをキューから直接確認
                is_generating = await asyncio.to_thread(fizgig_hook.is_comfyui_generating, self.target_port)

                if not is_generating:
                    # アイドル中の場合: 待機なしで即座にComfyUIを停止
                    logger.info("[Fizgig逆連携] ComfyUIはアイドル中のため、待機時間0秒で即座にプロセスツリーを終了しGPUを明け渡します。")
                    self.stop_service(reason="Fizgig学習開始を検知したためComfyUIを停止")
                else:
                    # 生成中の場合: 生成画像を壊さないよう、Fizgigを一旦pauseして生成完了を待つ
                    logger.info("[Fizgig逆連携] ComfyUIで画像生成が進行中です。モデルロード衝突を防ぐためFizgigを一時待機させ、生成完了を待ちます...")
                    await asyncio.to_thread(fizgig_hook.send_pause)

                    # 生成完了を待機 (1秒おきチェック)。
                    # 上限で諦めて生成中のComfyUIを殺すことはしない: キューが実際に
                    # 空になるまで待ち、60秒ごとに待機中ログを残す。
                    wait_start = time.time()
                    last_log_t = wait_start
                    while True:
                        await asyncio.sleep(1.0)
                        still_generating = await asyncio.to_thread(fizgig_hook.is_comfyui_generating, self.target_port)
                        if not still_generating:
                            break
                        if time.time() - last_log_t >= 60:
                            logger.info(f"[Fizgig逆連携] ComfyUIの生成完了を待機中... (経過: {round(time.time() - wait_start, 1)}s)")
                            last_log_t = time.time()

                    logger.info(f"[Fizgig逆連携] ComfyUIの生成完了を確認しました(待機時間: {round(time.time() - wait_start, 1)}s)。ComfyUIを終了します。")
                    self.stop_service(reason="ComfyUI生成完了に伴い終了")

                    # VRAM解放確認後、Fizgigの学習を再開
                    # (stop_service 内でも resume は試みられるため、二重送信にならないよう
                    #  「自分がポーズした場合のみ再開」の経路を使う)
                    await asyncio.sleep(1.0)
                    logger.info("[Fizgig逆連携] Fizgigの学習を再開(resume)します...")
                    self._resume_fizgig()
            except Exception as e:
                # このループが黙って死ぬとVRAM調停だけが止まり、ゲートは正常に見えてしまう
                logger.error(f"[Fizgig逆連携] ループエラー: {e}")

    async def start_server(self):
        self.server = await asyncio.start_server(
            self.handle_connection, self.listen_host, self.listen_port
        )
        logger.info(f"[{self.name}] 待機開始: http://{self.listen_host}:{self.listen_port} -> (内部: {self.target_port}) [停止まで: {self.idle_timeout}s]")
        asyncio.create_task(self.check_idle_loop())
        if self.name == "comfyui":
            asyncio.create_task(self.check_fizgig_reverse_loop())


def loop_exception_handler(loop, context):
    msg = context.get("message", "")
    exc = context.get("exception")
    if (
        isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
        or getattr(exc, "winerror", None) in (64, 121, 10053, 10054)
        or "WinError 10054" in str(context)
    ):
        return
    logger.error(f"Event loop exception: {context}")


async def main():
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(loop_exception_handler)

    config_path = os.path.join(os.path.dirname(__file__), "config.json")
    if not os.path.exists(config_path):
        logger.error(f"設定ファイルが見つかりません: {config_path}")
        return

    with open(config_path, "r", encoding="utf-8-sig") as f:
        config = json.load(f)

    services = []
    for s_conf in config.get("services", []):
        name = s_conf["name"]
        mgr = ServiceManager(name, s_conf)
        await mgr.start_server()
        services.append(mgr)

    # アンロード裁定の単一窓口 (governor) を起動する。
    # 管理APIが立たなくてもゲート本体は継続する (governor.start 内で記録される)。
    gov = governor.Governor(services, config)
    await gov.start()
    for s in services:
        s.governor = gov

    logger.info("lazy-gate が正常に起動しました。待機メモリ約10MB。Ctrl+C で終了します。")

    # 前回のゲートがFizgigをポーズしたまま落ちていた場合の復旧:
    # ポーズの事実は fizgig_pause_state.json に永続化されているので、
    # ComfyUIが上がっていないなら、ここで学習を再開して責任を果たす。
    for s in services:
        if s.name == "comfyui" and not s.is_target_open():
            s._resume_fizgig()
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("lazy-gate をシャットダウンしています...")
        for s in services:
            s.stop_service(reason="shutdown")


if __name__ == "__main__":
    try:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.exception(f"Fatal error in main: {e}")
