"""gate_core: lazy-gate governor の切り出しモジュール (2026-12-14)。
挙動は切り出し前 governor.py と同一。判断は Governor、実行は各アダプタ。
"""

import asyncio
import json


async def handle_admin(gov, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        lines = header.decode("utf-8", errors="replace").split("\r\n")
        method, path = lines[0].split(" ", 2)[:2]
        content_length = 0
        for line in lines[1:]:
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
        body = b""
        if content_length:
            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=5.0)
        payload = json.loads(body.decode("utf-8")) if body else {}

        if method == "GET" and path == "/health":
            code, result = 200, {"status": "ok", "service": "lazy-gate-governor"}
        elif method == "GET" and path == "/status":
            code, result = 200, await gov.status()
        elif method == "POST" and path == "/acquire":
            code, result = await gov.acquire(
                str(payload.get("service", "")), str(payload.get("reason", "")),
                wait_ready=bool(payload.get("wait_ready", False)),
            )
        elif method == "POST" and path == "/release":
            code, result = await gov.release(str(payload.get("service", "")))
        else:
            code, result = 404, {"status": "error", "message": f"no route: {method} {path}"}
    except Exception as e:
        code, result = 500, {"status": "error", "message": str(e)}

    data = json.dumps(result, ensure_ascii=False).encode("utf-8")
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 409: "Conflict", 500: "Internal Server Error"}.get(code, "OK")
    writer.write(
        f"HTTP/1.1 {code} {reason}\r\nContent-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode("utf-8") + data
    )
    try:
        await writer.drain()
    finally:
        writer.close()
