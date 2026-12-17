import asyncio, os, sys, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _helpers import governor, make_governor, patch_http

CFG = {"external_services": [{"name": "basalt", "health_url": "http://x/health",
                              "status_url": "http://x/v1/status",
                              "unload_url": "http://x/unload"}],
       "comfy_demand": {"busy_wait_seconds": 3.0, "quiet_grace_seconds": 0.4,
                        "poll_seconds": 0.05}}

def run_scenario(states):
    """states: list of (loaded, in_flight, last_request_offset) consumed per probe;
    last state repeats. Returns (code, res, elapsed, unload_calls)."""
    g = make_governor([], CFG)
    idx = {"i": 0}; unloads = []; base = time.time()
    def fake(method, url, body=None, timeout=2.0):
        if url.endswith("/unload"):
            unloads.append(time.time()); return 200, {}
        s = states[min(idx["i"], len(states) - 1)]
        loaded = s[0] and not unloads
        if url.endswith("/health"):
            return 200, {"loaded": loaded, "loading": False, "model": "m"}
        idx["i"] += 1
        return 200, {"concurrency": {"running": s[1], "queued": 0},
                     "activity": {"requests": 1, "in_flight": s[1],
                                  "last_request_at": base + s[2]}}
    restore = patch_http(fake)
    t0 = time.time()
    try:
        code, res = asyncio.run(g.acquire_comfy_demand())
    finally: restore()
    return code, res, time.time() - t0, unloads

class ComfyDemand(unittest.TestCase):
    def test_busy_then_quiet_unloads(self):
        # busy x3, then idle with old last_request -> unload after grace already met
        code, res, elapsed, unloads = run_scenario(
            [(True, 1, 0), (True, 1, 0), (True, 1, 0), (True, 0, -10)])
        self.assertEqual(code, 200); self.assertEqual(res["evicted"], ["basalt"])
        self.assertEqual(len(unloads), 1)
    def test_quiet_grace_waits(self):
        # idle but just active: must wait ~grace before unload
        code, res, elapsed, unloads = run_scenario([(True, 0, 0)])
        self.assertEqual(code, 200); self.assertGreaterEqual(elapsed, 0.35)
    def test_timeout_busy_409(self):
        code, res, elapsed, unloads = run_scenario([(True, 1, 0)])
        self.assertEqual(code, 409); self.assertEqual(res["status"], "busy")
        self.assertEqual(unloads, []); self.assertGreaterEqual(elapsed, 2.9)
    def test_not_loaded_granted(self):
        code, res, elapsed, unloads = run_scenario([(False, 0, -10)])
        self.assertEqual(code, 200); self.assertEqual(res["evicted"], [])

if __name__ == "__main__":
    unittest.main()
