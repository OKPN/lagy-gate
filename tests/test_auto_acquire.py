import asyncio, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _helpers import make_governor, FakeComfy

class AutoAcquireTickTest(unittest.TestCase):
    def _gov(self):
        comfy = FakeComfy()
        g = make_governor([comfy], {
            "external_services": [
                {"name": "basalt", "base_url": "http://127.0.0.1:8089"},
                {"name": "irodori", "base_url": "http://127.0.0.1:8088"},
                {"name": "acemusic", "base_url": "http://127.0.0.1:23765"},
            ],
            "auto_acquire": {"enabled": True, "services": ["basalt", "irodori", "acemusic"]},
        })
        g.services = {"comfyui": comfy}
        return g

    def test_tick_runs_without_nameerror_and_fires_on_demand(self):
        g = self._gov()
        fired = []
        async def fake_acquire(service, reason=""):
            fired.append(service)
            return 200, {"status": "granted"}
        g.acquire = fake_acquire
        states = {
            "basalt": [{"reachable": True, "loaded": False, "loading": False, "requests": 1, "in_flight": 0},
                       {"reachable": True, "loaded": False, "loading": True, "requests": 2, "in_flight": 1}],
            "irodori": [{"reachable": True, "loaded": False, "loading": False}] * 2,
            "acemusic": [{"reachable": False}] * 2,
        }
        probes = {k: (lambda cfg, v=v: v.pop(0) if len(v) > 1 else v[0])
                  for k, v in states.items()}
        asyncio.run(g._auto_acquire_tick(probes))  # baseline
        asyncio.run(g._auto_acquire_tick(probes))  # basalt demand transition
        self.assertEqual(fired, ["basalt"])

    def test_tick_no_fire_when_comfy_not_resident(self):
        g = self._gov()
        g.services["comfyui"].open = False
        fired = []
        async def fake_acquire(service, reason=""):
            fired.append(service)
            return 200, {}
        g.acquire = fake_acquire
        probes = {s: (lambda cfg: {"reachable": True, "loaded": True, "loading": True,
                                   "requests": 99, "in_flight": 1})
                  for s in ("basalt", "irodori", "acemusic")}
        asyncio.run(g._auto_acquire_tick(probes))
        asyncio.run(g._auto_acquire_tick(probes))
        self.assertEqual(fired, [])

if __name__ == "__main__":
    unittest.main()
