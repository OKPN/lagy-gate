import asyncio, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _helpers import governor, make_governor

FP = {"fizgig_pause": {"enabled": True,
                       "pause_for": ["comfyui", "basalt", "irodori", "game", "acemusic"],
                       "hold_seconds": 300, "resume_clear_seconds": 30,
                       "comfy_evict_idle_seconds": 30}}

class DesiredReasons(unittest.TestCase):
    def test_reasons(self):
        r = governor._desired_fizgig_reasons(
            {"reachable": True, "loaded": True}, {}, True, False,
            ["comfyui", "basalt"], acemusic={"reachable": True, "loaded": True})
        self.assertEqual(r, {"comfyui", "basalt"})
        r = governor._desired_fizgig_reasons({}, {}, False, True, ["game"],
                                             acemusic={"reachable": True, "loading": True})
        self.assertEqual(r, {"game"})
    def test_game_candidate(self):
        excl = {"chrome.exe"}
        self.assertIsNone(governor._game_candidate(
            {"name": "chrome.exe", "exe": "C:\\chrome.exe", "fullscreen": True},
            [], excl, True, True))
        self.assertEqual(governor._game_candidate(
            {"name": "game.exe", "exe": "D:\\Steam\\steamapps\\common\\g\\game.exe",
             "fullscreen": False}, [], excl, True, True)["via"], "steam")
        self.assertIsNone(governor._game_candidate(
            {"name": "tool.exe", "exe": "C:\\tool.exe", "fullscreen": False},
            [], excl, True, True))

class HoldsAndResume(unittest.TestCase):
    def test_hold_handoff_and_expiry(self):
        g = make_governor([], FP)
        now = 10000.0
        g._fp_holds = {"comfyui": now + 300}
        # cold start: not resident yet, hold keeps reason past resume window
        self.assertEqual(g._fp_desired_reasons({}, {}, False, False, now + 60), {"comfyui"})
        # resident: env takes over, hold dropped
        self.assertEqual(g._fp_desired_reasons({}, {}, True, False, now + 70), {"comfyui"})
        self.assertEqual(g._fp_holds, {})
        # expired hold dropped
        g._fp_holds = {"comfyui": now + 10}
        self.assertEqual(g._fp_desired_reasons({}, {}, False, False, now + 20), set())
    def test_transition_no_early_resume(self):
        g = make_governor([], FP)
        state = {"run": {"running": True, "state": "running"}}; calls = []
        hook = governor.fizgig_hook
        orig = (hook.get_run_info, hook.pause_training_if_running, hook.send_pause, hook.send_resume)
        try:
            hook.get_run_info = lambda: dict(state["run"])
            def wait_pause():
                calls.append("wait_pause"); state["run"] = {"running": False, "state": "paused"}; return True
            hook.pause_training_if_running = wait_pause
            hook.send_pause = lambda: calls.append("send_pause") or True
            def resume():
                calls.append("resume"); state["run"] = {"running": True, "state": "running"}; return True
            hook.send_resume = resume
            async def scenario():
                t0 = 20000.0
                assert await g.ensure_fizgig_paused("comfyui") is True
                for dt in (2, 31, 120):  # cold start > resume window
                    await g._fp_tick({}, {}, False, False, t0 + dt)
                    assert "resume" not in calls
                await g._fp_tick({}, {}, True, False, t0 + 130)   # resident
                await g._fp_tick({}, {}, False, False, t0 + 140)  # evicted
                await g._fp_tick({}, {}, False, False, t0 + 169)
                assert "resume" not in calls
                await g._fp_tick({}, {}, False, False, t0 + 171)
                assert calls.count("resume") == 1, calls
            asyncio.run(scenario())
        finally:
            (hook.get_run_info, hook.pause_training_if_running,
             hook.send_pause, hook.send_resume) = orig
    def test_comfy_evict_for_resume(self):
        g = make_governor([], FP)
        g.fp_paused_by_governor = True; g.fp_reasons = {"comfyui"}
        calls = []
        hook = governor.fizgig_hook; orig = hook.get_run_info
        try:
            hook.get_run_info = lambda: {"running": False, "state": "paused"}
            async def fake_acquire(service, reason=""):
                calls.append(service); return 200, {"status": "granted", "evicted": ["comfyui"]}
            g.acquire = fake_acquire
            async def scenario():
                await g._fp_tick({}, {}, True, False, 30000.0, comfy_queue_empty=False)
                await g._fp_tick({}, {}, True, False, 30060.0, comfy_queue_empty=False)
                assert calls == []
                await g._fp_tick({}, {}, True, False, 30062.0, comfy_queue_empty=True)
                await g._fp_tick({}, {}, True, False, 30093.0, comfy_queue_empty=True)
                assert calls == ["manual"], calls
            asyncio.run(scenario())
        finally:
            hook.get_run_info = orig

if __name__ == "__main__":
    unittest.main()
