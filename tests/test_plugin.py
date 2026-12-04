import json
import unittest

from tests.helpers import JsonStore, load_plugin_package


class FakeCtx:
    def __init__(self, settings=None):
        self.settings = settings or {}
        self.state = JsonStore()
        self.hooks, self.tools, self.commands = {}, {}, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_tool(self, name, toolset, schema, handler, **kw):
        assert schema["name"] == name
        self.tools[name] = handler

    def register_command(self, name, handler, description="", args_hint="", **kw):
        self.commands[name] = handler


class Registration(unittest.TestCase):
    def setUp(self):
        self.mod = load_plugin_package()
        self.ctx = FakeCtx({"timezone": "UTC"})
        self.mod.register(self.ctx)

    def test_registers_declared_surface(self):
        import yaml  # noqa: F401  (Hermes ships PyYAML)
        self.assertEqual(set(self.ctx.hooks), {"pre_llm_call"})
        self.assertEqual(set(self.ctx.tools), {"guilt_commitment", "guilt_boundary"})
        self.assertEqual(set(self.ctx.commands), {"guilt"})

    def test_hook_tools_and_command(self):
        before = self.ctx.hooks["pre_llm_call"]
        self.assertIsNone(before(session_id="s", user_message="hello", platform="cli", sender_id=""))
        self.ctx.settings["quiet_when_attached"] = False
        out = before(session_id="s", user_message="hello again", platform="cli", sender_id="")
        self.assertIn("Phase: close and settled", out["context"])
        self.assertIsNone(before(user_message="x", platform="cron"))
        self.assertIsNone(before(user_message="x", platform="cli", parent_session_id="p"))

        r = json.loads(self.ctx.tools["guilt_commitment"]({"action": "add", "description": "call",
                                                            "due_at": "2099-01-01T10:00:00"}))
        self.assertTrue(r["success"])
        r = json.loads(self.ctx.tools["guilt_commitment"]({"action": "fulfill", "commitment_id": "missing"}))
        self.assertFalse(r["success"])
        r = json.loads(self.ctx.tools["guilt_boundary"]({"action": "bogus"}))
        self.assertFalse(r["success"])

        cmd = self.ctx.commands["guilt"]
        self.assertIn("Phase: attached", cmd(""))
        self.assertIn("Promise", cmd("status"))
        self.assertIn("confirm", cmd("reset"))
        self.assertIn("reset", cmd("reset confirm"))
        self.assertIn("Usage", cmd("help"))

    def test_hook_fails_open(self):
        self.ctx.state.get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk"))
        with self.assertLogs(level="ERROR"):
            self.assertIsNone(self.ctx.hooks["pre_llm_call"](user_message="hi", platform="cli"))


if __name__ == "__main__":
    unittest.main()
