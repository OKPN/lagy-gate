"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import logging
import time

logger = logging.getLogger("lazy-gate.governor")


class BasaltProxy:
    """Basalt 前段プロキシ (18089)。推論リクエストは転送前に裁定し、
    最終活動時刻を Governor へ記録する (静寂猶予判定用)。"""

    def __init__(self, governor):
        self.gov = governor

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        inference_paths = (b"/v1/chat/completions", b"/v1/messages", b"/v1/responses")
        try:
            initial = await asyncio.wait_for(reader.read(65536), timeout=10.0)
            if not initial:
                writer.close()
                return
            first_line = initial.split(b"\r\n", 1)[0]
            is_inference = first_line.startswith(b"POST ") and any(
                path in first_line for path in inference_paths
            )
            inference_seen = is_inference
            if is_inference:
                # ロード前に裁定する。ComfyUI 生成中なら完了を待ってから evict し、
                # それでも空かなければ転送する (Hermes の頭を止めない。圧力ガードが安全弁)。
                deadline = time.time() + self.gov.proxy_busy_wait_seconds
                while True:
                    code, result = await self.gov.acquire("basalt", reason="basalt proxy pre-load")
                    if result.get("status") != "busy":
                        break
                    if time.time() >= deadline:
                        logger.warning("[governor] ComfyUI busy のまま Basalt へ転送します (待機上限)")
                        break
                    await asyncio.sleep(5.0)
                self.gov._basalt_last_active_at = time.time()
            target_reader, target_writer = await asyncio.open_connection(
                self.gov.proxy_target_host, self.gov.proxy_target_port
            )
            target_writer.write(initial)
            await target_writer.drain()
        except Exception as e:
            logger.error(f"[governor] Basaltプロキシ接続失敗: {e}")
            try:
                writer.close()
            except Exception:
                pass
            return

        async def forward(src: asyncio.StreamReader, dst: asyncio.StreamWriter, direction: str):
            nonlocal inference_seen
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    if direction == "c2t":
                        if b"POST " in data and any(path in data for path in inference_paths):
                            inference_seen = True
                            self.gov._basalt_last_active_at = time.time()
                    elif direction == "t2c" and inference_seen:
                        self.gov._basalt_last_active_at = time.time()
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass

        t1 = asyncio.create_task(forward(reader, target_writer, "c2t"))
        t2 = asyncio.create_task(forward(target_reader, writer, "t2c"))
        done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()



class AceMusicProxy:
    """ACE Music API 素通しプロキシ (23766、Tailscale のみ)。
    起動・裁定は acquire 申告側の責務で、ここは転送のみ。"""

    def __init__(self, governor):
        self.gov = governor

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            target_reader, target_writer = await asyncio.open_connection(
                self.gov.aproxy_target_host, self.gov.aproxy_target_port
            )
        except Exception as e:
            # サービス停止中。acquire 申告で起動してから再接続すること。
            logger.warning(f"[governor] ACE Musicプロキシ接続失敗 (停止中?): {e}")
            try:
                body = b'{"status":"error","message":"acemusic not running; POST /acquire first"}'
                writer.write(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
                )
                await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass
            return

        async def forward(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass

        t1 = asyncio.create_task(forward(reader, target_writer))
        t2 = asyncio.create_task(forward(target_reader, writer))
        done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()

