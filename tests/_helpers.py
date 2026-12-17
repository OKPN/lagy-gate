import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import governor  # noqa: E402

def make_governor(services=None, cfg=None):
    g = governor.Governor(services or [], {"governor": cfg or {}})
    g._fp_state_path = os.path.join(tempfile.mkdtemp(), "reasons.json")
    if hasattr(g, "fizgig"):
        g.fizgig.state_path = g._fp_state_path
    return g

def patch_http(fn):
    """Patch the http_json implementation wherever it currently lives."""
    try:
        from gate_core import http_util
        orig = http_util.http_json
        http_util.http_json = fn
        governor._http_json = fn
        return lambda: (setattr(http_util, "http_json", orig),
                        setattr(governor, "_http_json", orig))
    except ImportError:
        orig = governor._http_json
        governor._http_json = fn
        return lambda: setattr(governor, "_http_json", orig)

class FakeComfy:
    name = "comfyui"; listen_port = 8188; target_port = 18188
    active_connections = 0; idle_timeout = 600; process = None
    def __init__(self):
        self.open = True; self.stopped = None; self.last_activity = 0
        self.suppress_until = 0.0
    def is_target_open(self): return self.open
    def stop_service(self, reason="idle"):
        self.stopped = reason; self.open = False
