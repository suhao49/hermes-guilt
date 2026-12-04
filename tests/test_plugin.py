import json
import unittest

from tests.helpers import JsonStore, load_plugin_package


class FakeCtx:
    def __init__(self, settings=None):
        self.settings = settings or {}
        self.state = JsonStore()
        self.hooks, self.tools, self.commands, self.idle = {}, {}, {}, {}
        self.injected, self.origin = [], None

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_tool(self, name, toolset, schema, handler, **kw):
        assert schema["name"] == name
        self.tools[name] = handler

    def register_command(self, name, handler, description="", args_hint="", **kw):
        self.commands[name] = handler

    def register_idle_task(self, name, fn, *, interval_hours, min_idle_hours=2.0, first_run="defer"):
        assert interval_hours >= 1 and min_idle_hours == 0
        self.idle[name] = fn

    def inject_message(self, content, role="user", *, session_key=None, origin=None):
        self.injected.append((content, role, session_key))
        return True

    def turn_origin(self):
        return self.origin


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
        self.assertEqual(set(self.ctx.idle), {"outreach"})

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

    def test_automated_turns_do_not_count(self):
        self.ctx.origin = "process_notification"
        self.assertIsNone(self.ctx.hooks["pre_llm_call"](user_message="done", platform="cli"))
        self.assertIsNone(self.ctx.state.get("relationship"))

    def test_outreach_end_to_end(self):
        cmd, before, task = self.ctx.commands["guilt"], self.ctx.hooks["pre_llm_call"], self.ctx.idle["outreach"]
        self.assertIn("run /guilt bind inside the chat", cmd("bind"))
        self.assertIn("still off", cmd("bind", session_key="agent:main:telegram:dm:1", platform="telegram"))
        self.assertIn("disabled", task(None))
        self.ctx.settings.update({"outreach_enabled": True, "outreach_quiet_hours": {"start": "00:00", "end": "00:00"}})
        before(user_message="hi", platform="telegram")
        rel = self.ctx.state.get("relationship")
        rel["last_user_at"] -= 5 * 3600   # pretend the owner wrote five hours ago
        rel["updated_at"] -= 5 * 3600
        self.ctx.state.set("relationship", rel)
        self.assertIn("Would message now: True", cmd("outreach"))
        self.assertIn("queued", task(None))
        content, role, key = self.ctx.injected[-1]
        self.assertEqual((role, key), ("user", "agent:main:telegram:dm:1"))
        out = before(user_message=content, platform="telegram", sender_id="someone")
        self.assertIn("texting the user first", out["context"])
        self.assertIn("sent today=1", cmd("status"))
        self.assertIn("unbound", cmd("unbind"))

    def test_hook_fails_open(self):
        self.ctx.state.get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk"))
        with self.assertLogs(level="ERROR"):
            self.assertIsNone(self.ctx.hooks["pre_llm_call"](user_message="hi", platform="cli"))


if __name__ == "__main__":
    unittest.main()
