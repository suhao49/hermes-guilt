import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

T0 = 1791604800.0  # 2026-10-10 04:00 UTC
HOUR = 3600.0


class JsonStore:
    """Mimics Hermes' PluginState: values must survive a JSON round trip."""

    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return json.loads(self.data[key]) if key in self.data else default

    def set(self, key, value):
        self.data[key] = json.dumps(value, ensure_ascii=False)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def load_plugin_package(name="hermes_plugins_test.hermes_guilt"):
    """Import the plugin root the way Hermes' loader does (spec with submodule_search_locations)."""
    parent = name.rsplit(".", 1)[0]
    if parent not in sys.modules:
        import types
        pkg = types.ModuleType(parent)
        pkg.__path__ = []
        sys.modules[parent] = pkg
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
