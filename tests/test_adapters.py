import asyncio, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _helpers import governor, make_governor, patch_http, FakeComfy

class DetectDemand(unittest.TestCase):
    def test_basalt(self):
        d = governor._detect_demand
        self.assertFalse(d("basalt", None, {"reachable": True, "requests": 1}))
        self.assertTrue(d("basalt", {"requests": 1}, {"reachable": True, "requests": 2}))
        self.assertTrue(d("basalt", {"loading": False}, {"reachable": True, "loading": True}))
        self.assertTrue(d("basalt", {"in_flight": 0}, {"reachable": True, "in_flight": 1}))
        self.assertFalse(d("basalt", {"requests": 2}, {"reachable": True, "requests": 2}))
        self.assertFalse(d("basalt", {"requests": 1}, {"reachable": False, "requests": 2}))
    def test_irodori(self):
        d = governor._detect_demand
        self.assertTrue(d("irodori", {"loaded": False}, {"reachable": True, "loaded": True}))
        self.assertTrue(d("irodori", {"loading": False}, {"reachable": True, "loading": True}))
        self.assertFalse(d("irodori", {"loaded": True}, {"reachable": True, "loaded": True}))
    def test_acemusic(self):
        d = governor._detect_demand
        self.assertTrue(d("acemusic", {"busy": False}, {"reachable": True, "busy": True}))
        self.assertTrue(d("acemusic", {"queued": 0}, {"reachable": True, "queued": 1}))
        self.assertTrue(d("acemusic", {"loaded": False}, {"reachable": True, "loaded": True}))
        self.assertFalse(d("acemusic", {"loaded": True, "busy": True},
                           {"reachable": True, "loaded": True, "busy": True}))

class Probes(unittest.TestCase):
    def test_basalt_probe_shape(self):
        def fake(method, url, body=None, timeout=2.0):
            if url.endswith("/health"):
                return 200, {"loaded": True, "loading": False, "model": "m"}
            return 200, {"concurrency": {"running": 1, "queued": 0},
                         "activity": {"requests": 5, "in_flight": 1, "last_request_at": 123},
                         "last_timings": {"at": 124}}
        restore = patch_http(fake)
        try:
            out = governor._probe_basalt({"health_url": "http://x/health", "status_url": "http://x/v1/status"})
        finally: restore()
        self.assertTrue(out["reachable"]); self.assertEqual(out["requests"], 5)
        self.assertEqual(out["last_timings_at"], 124)
    def test_acemusic_probe_rejects_bad_shape(self):
        restore = patch_http(lambda *a, **k: (200, {"hello": 1}))
        try:
            out = governor._probe_acemusic({"health_url": "http://x/api/info"})
        finally: restore()
        self.assertFalse(out["reachable"])

class AcquireEvict(unittest.TestCase):
    def _gov(self, queue):
        comfy = FakeComfy()
        g = make_governor([comfy], {"external_services": []})
        calls = []
        def fake(method, url, body=None, timeout=2.0):
            calls.append((method, url))
            if url.endswith("/queue"): return 200, queue
            return 200, {}
        return g, comfy, calls, patch_http(fake)
    def test_idle_evict_hard(self):
        g, comfy, calls, restore = self._gov({"queue_running": [], "queue_pending": []})
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore()
        self.assertEqual(code, 200); self.assertEqual(res["evicted"], ["comfyui"])
        self.assertEqual(comfy.stopped, "governor_acquire:basalt")
        self.assertGreater(comfy.suppress_until, 0)
        self.assertEqual([c for c in calls if c[1].endswith("/queue")].__len__(), 2)  # double check
    def test_busy_fail_closed(self):
        g, comfy, calls, restore = self._gov({"queue_running": [[1]], "queue_pending": []})
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore()
        self.assertEqual(code, 409); self.assertIsNone(comfy.stopped)
    def test_unknown_fail_closed(self):
        comfy = FakeComfy(); g = make_governor([comfy], {"external_services": []})
        def boom(*a, **k): raise OSError("down")
        restore = patch_http(boom)
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore()
        self.assertEqual(code, 409); self.assertEqual(res["status"], "unknown")
        self.assertIsNone(comfy.stopped)
    def test_unknown_service(self):
        g = make_governor([], {})
        code, _ = asyncio.run(g.acquire("nope"))
        self.assertEqual(code, 400)

class AcemusicIdle(unittest.TestCase):
    def test_tick(self):
        g = make_governor([], {"external_services": [],
                               "acemusic_idle_shutdown": {"enabled": True, "seconds": 300}})
        idle = {"reachable": True, "loaded": True, "busy": False, "queued": 0}
        self.assertFalse(g._acemusic_idle_tick(idle, 1000.0))
        self.assertFalse(g._acemusic_idle_tick(idle, 1299.0))
        self.assertTrue(g._acemusic_idle_tick(idle, 1300.0))
        # busy resets
        self.assertFalse(g._acemusic_idle_tick(idle, 2000.0))
        self.assertFalse(g._acemusic_idle_tick({**idle, "busy": True}, 2400.0))
        self.assertFalse(g._acemusic_idle_tick(idle, 2401.0))
        # lease blocks
        g.leases["acemusic"] = {}
        self.assertFalse(g._acemusic_idle_tick(idle, 3000.0))

if __name__ == "__main__":
    unittest.main()

class SoftEvict(unittest.TestCase):
    def _gov(self, soft, ram):
        from gate_core.adapters import comfyui as comfy_mod
        comfy = FakeComfy()
        g = make_governor([comfy], {"external_services": [],
                                    "comfy_soft_evict": soft,
                                    "comfy_soft_evict_min_ram_gib": 8.0})
        def fake(method, url, body=None, timeout=2.0):
            if url.endswith("/queue"):
                return 200, {"queue_running": [], "queue_pending": []}
            return 200, {}
        orig_ram = comfy_mod._ram_available_gib
        comfy_mod._ram_available_gib = lambda: ram
        return g, comfy, patch_http(fake), lambda: setattr(
            comfy_mod, "_ram_available_gib", orig_ram)
    def test_soft_evict_keeps_process(self):
        g, comfy, restore, restore_ram = self._gov(True, 32.0)
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore(); restore_ram()
        self.assertEqual(code, 200); self.assertEqual(res["evicted"], ["comfyui"])
        self.assertIsNone(comfy.stopped); self.assertTrue(comfy.open)
        self.assertTrue(g.comfy_soft_evicted)
    def test_soft_evicted_reacquire_keeps_process(self):
        # 2026-12-14 実測: soft 退避後の再 acquire で evict が再実行され、
        # 需要側ロードで RAM 空きが減った 2 回目にハード退避へ落ちた。
        # soft 退避中は再 acquire しても evict し直さないこと。
        from gate_core.adapters import comfyui as comfy_mod
        g, comfy, restore, restore_ram = self._gov(True, 26.4)
        try:
            asyncio.run(g.acquire("basalt", "t"))
            self.assertTrue(g.comfy_soft_evicted)
            comfy_mod._ram_available_gib = lambda: 4.0
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore(); restore_ram()
        self.assertEqual(code, 200); self.assertEqual(res["evicted"], [])
        self.assertIsNone(comfy.stopped); self.assertTrue(comfy.open)
        self.assertTrue(g.comfy_soft_evicted)
    def test_soft_evict_low_ram_hard(self):
        g, comfy, restore, restore_ram = self._gov(True, 4.0)
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore(); restore_ram()
        self.assertEqual(code, 200); self.assertIsNotNone(comfy.stopped)
        self.assertFalse(g.comfy_soft_evicted)
    def test_soft_evict_default_off(self):
        g, comfy, restore, restore_ram = self._gov(False, 32.0)
        try:
            code, res = asyncio.run(g.acquire("basalt", "t"))
        finally: restore(); restore_ram()
        self.assertIsNotNone(comfy.stopped); self.assertFalse(g.comfy_soft_evicted)
    def test_soft_evicted_clears_fizgig_reason(self):
        g, comfy, restore, restore_ram = self._gov(True, 32.0)
        try:
            asyncio.run(g.acquire("basalt", "t"))
            resident, _ = asyncio.run(g._comfy_state_for_fizgig())
            self.assertFalse(resident)  # モデル解放済み: 学習再開可
            asyncio.run(g.ensure_fizgig_paused("comfyui"))
            self.assertFalse(g.comfy_soft_evicted)  # 生成需要で解除
            resident, _ = asyncio.run(g._comfy_state_for_fizgig())
            self.assertTrue(resident)
        finally: restore(); restore_ram()

class StatusShape(unittest.TestCase):
    def test_status_keys(self):
        g = make_governor([FakeComfy()], {"external_services": []})
        hook = governor.fizgig_hook; orig = hook.get_run_info
        try:
            hook.get_run_info = lambda: {"running": False, "state": "completed"}
            def fake(method, url, body=None, timeout=2.0):
                return 200, {"queue_running": [], "queue_pending": []}
            restore = patch_http(fake)
            try:
                st = asyncio.run(g.status())
            finally: restore()
        finally: hook.get_run_info = orig
        self.assertEqual(list(st.keys()), [
            "status", "gate_services", "external_services", "basalt_proxy",
            "comfy_demand", "acemusic_proxy", "fizgig_pause", "leases",
            "acemusic_idle", "auto_acquire", "recent_decisions"])
        self.assertEqual(st["comfy_demand"]["quiet_grace_seconds"], 5.0)

class AceMusicShutdownAndBasaltEvict(unittest.TestCase):
    def _gov(self, ace_state):
        comfy = FakeComfy(); comfy.open = False
        g = make_governor([comfy], {
            "external_services": [
                {"name": "acemusic", "health_url": "http://127.0.0.1:23765/api/info",
                 "shutdown_url": "http://127.0.0.1:23765/api/shutdown"}],
            "acemusic_evict_on_basalt_demand": True,
        })
        g.services = {"comfyui": comfy}
        g.proxy_busy_wait_seconds = 0.1
        calls = []
        adapter = g.adapters["acemusic"]
        adapter.probe_raw = lambda: dict(ace_state)
        async def fake_shutdown(reason):
            calls.append(reason)
            return True
        adapter.shutdown = fake_shutdown
        return g, calls

    def test_shutdown_posts_and_waits_unreachable(self):
        from gate_core import http_util
        from gate_core.adapters.acemusic import AceMusicAdapter
        import gate_core.adapters.acemusic as ace_mod
        records = []
        adapter = AceMusicAdapter(
            {"health_url": "http://127.0.0.1:23765/api/info",
             "shutdown_url": "http://127.0.0.1:23765/api/shutdown"},
            record_cb=lambda *a: records.append(a))
        posts = []
        orig_http = http_util.http_json
        orig_probe = ace_mod.probe_acemusic
        try:
            http_util.http_json = lambda m, u, b=None, timeout=2.0: posts.append((m, u)) or (202, {})
            ace_mod.probe_acemusic = lambda cfg: {"reachable": False}
            ok = asyncio.run(adapter.shutdown("test"))
        finally:
            http_util.http_json = orig_http
            ace_mod.probe_acemusic = orig_probe
        self.assertTrue(ok)
        self.assertEqual(posts, [("POST", "http://127.0.0.1:23765/api/shutdown")])
        self.assertEqual(records[-1][2], "released")

    def test_basalt_acquire_evicts_idle_acemusic(self):
        g, calls = self._gov({"reachable": True, "loaded": True, "loading": False,
                              "busy": False, "queued": 0})
        code, res = asyncio.run(g.acquire("basalt", "t"))
        self.assertEqual(code, 200)
        self.assertEqual(calls, ["basalt demand"])
        self.assertIn("acemusic", res["evicted"])

    def test_basalt_acquire_busy_acemusic_409(self):
        g, calls = self._gov({"reachable": True, "loaded": True, "loading": False,
                              "busy": True, "queued": 0})
        code, res = asyncio.run(g.acquire("basalt", "t"))
        self.assertEqual(code, 409)
        self.assertEqual(res["status"], "busy")
        self.assertEqual(calls, [])

    def test_basalt_acquire_leased_acemusic_409(self):
        g, calls = self._gov({"reachable": True, "loaded": True, "loading": False,
                              "busy": False, "queued": 0})
        g.leases["acemusic"] = {"acquired_at": "x", "reason": "gen"}
        code, res = asyncio.run(g.acquire("basalt", "t"))
        self.assertEqual(code, 409)
        self.assertEqual(calls, [])
