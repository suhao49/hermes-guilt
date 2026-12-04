"""Proactive outreach: the agent messaging the owner first.

Ported from Hermes_Soul_patch ``Runtime.reach_out_contact``, ``Runtime.reach_out`` and
``Expressions.delivery_block``. The source ran its own daemon and posted to the Telegram/QQ bot APIs.
Here a Hermes idle task calls :meth:`Outreach.tick` (at most hourly), and a message is sent by
injecting a marked cue into the owner's bound chat session. The agent's reply to that cue is the
message the owner receives. The ``pre_llm_call`` hook recognises the cue through
:meth:`Outreach.handle_turn`, counts it as an unanswered outreach instead of an owner message, and
supplies the tone.

Nothing is sent unless all of these hold: ``outreach_enabled`` is true, a chat is bound with
``/guilt bind``, and Hermes allows the plugin to inject (``allow_gateway_injection``).
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any, Callable

from . import clock
from .service import GuiltService, message_text
from .text import OUTREACH_CONTEXT, OUTREACH_INSTRUCTION, PHASE_TEXT, render

OUTREACH_KEY = "outreach"
MARKER_RE = re.compile(r"\[hermes-guilt outreach ([0-9a-f]{16})\]")
PENDING_TTL_SECONDS = 2 * 3600       # a cue whose turn has not run by then is forgotten
RECENT_OWNER_SECONDS = 15 * 60       # source: no proactive message right after an exchange
PROMISE_OWNER_SECONDS = 30 * 60      # source: promise nudges wait 30 min after the owner's message
PROMISE_EVENT_WINDOW = 72 * 3600     # source: a due/overdue promise stays nudge-worthy for 72 h
PAUSE_SECONDS = 30 * 60              # source: a conversation pause lasts at most 30 min


class Outreach:
    def __init__(self, service: GuiltService):
        self.svc = service

    # ---------------------------------------------------------------- state

    def _state(self) -> dict:
        st = self.svc.store.get(OUTREACH_KEY, None)
        return dict(st) if isinstance(st, dict) else {}

    def _save(self, st: dict) -> None:
        self.svc.store.set(OUTREACH_KEY, st)

    def bind(self, session_key: str, platform: str = "", now: float | None = None) -> dict:
        if not session_key:
            raise ValueError("no chat session here; run /guilt bind inside the chat the agent should message")
        now = self.svc._now() if now is None else float(now)
        with self.svc._lock:
            st = self._state()
            st.update({"session_key": str(session_key), "platform": str(platform or ""), "bound_at": now})
            st.pop("pending", None)
            self._save(st)
        return st

    def unbind(self) -> None:
        with self.svc._lock:
            st = self._state()
            for key in ("session_key", "platform", "bound_at", "pending"):
                st.pop(key, None)
            self._save(st)

    # ------------------------------------------------------------- decision

    def decide(self, now: float | None = None) -> dict:
        """Whether to message the owner now, with the reason. Advances and saves the relational state."""
        now = self.svc._now() if now is None else float(now)
        s = self.svc.settings
        engine = self.svc._engine(s)
        zone = clock.resolve_zone(s["timezone"] or None)
        with self.svc._lock:
            rel = self.svc._load(engine, now)
            engine.advance(rel, now)
            self.svc._check_commitments(engine, rel, now)
            self.svc._save(rel)
            out = self._state()
            snap = engine.snapshot(rel, now)

            def no(reason: str) -> dict:
                return {"send": False, "reason": reason, "phase": rel["phase"]}

            if not s["outreach_enabled"]:
                return no("outreach is disabled (setting outreach_enabled)")
            if not out.get("session_key"):
                return no("no chat bound; run /guilt bind in the chat to message")
            if clock.is_asleep(s["sleep_schedule"], now, zone):
                return no("inside the sleep window")
            quiet = s["outreach_quiet_hours"] or {}
            if quiet.get("start") and quiet.get("end") and quiet["start"] != quiet["end"] and clock.is_asleep(
                    {"enabled": True, "start": quiet["start"], "end": quiet["end"]}, now, zone):
                return no("inside quiet hours")
            last_user = rel.get("last_user_at")
            if not last_user:
                return no("the owner has not written yet")
            if now - float(last_user) < RECENT_OWNER_SECONDS:
                return no("the owner wrote less than 15 minutes ago")
            if now - float(rel.get("last_pause_at") or 0) < PAUSE_SECONDS:
                return no("a conversation pause is active")
            pending = out.get("pending")
            if pending and now - float(pending.get("at", 0)) < PENDING_TTL_SECONDS:
                return no("an earlier outreach has not run yet")
            today = datetime.fromtimestamp(now, zone).date().isoformat()
            sent_today = int(out.get("count_today", 0)) if out.get("day") == today else 0
            if sent_today >= int(s["outreach_max_per_day"]):
                return no("daily outreach limit reached")
            last_out = out.get("last_at")
            interval = engine.min_outreach_interval(rel, int(float(s["outreach_base_interval_minutes"]) * 60))
            if last_out and now - float(last_out) < interval:
                return no(f"refractory: next outreach allowed in {int((interval - (now - float(last_out))) / 60)} min")

            waking = snap["waking_gap_hours"]
            if waking >= float(s["outreach_min_gap_hours"]) and snap["allow_reach_out"]:
                return {"send": True, "reason": "gap", "phase": rel["phase"], "promise": None}
            if rel["phase"] not in {"cold", "detached"} and now - float(last_user) >= PROMISE_OWNER_SECONDS:
                for c in self.svc._commitments():
                    if (c["status"] in {"anticipating", "overdue"} and not c.get("nudged")
                            and now - float(c["updated_at"]) < PROMISE_EVENT_WINDOW):
                        return {"send": True, "reason": "promise", "phase": rel["phase"],
                                "promise": {"id": c["id"], "status": c["status"], "description": c["description"]}}
            if waking < float(s["outreach_min_gap_hours"]):
                return no(f"silence of {waking:.1f} waking h is below outreach_min_gap_hours")
            return no(f"not reaching out in phase {rel['phase']} (impulse I={snap['I']}, pride W={snap['W']})")

    # ----------------------------------------------------------------- send

    def tick(self, inject: Callable[[str, str], bool], now: float | None = None) -> str:
        """Run one outreach check; ``inject(text, session_key)`` queues the cue. Returns a summary."""
        now = self.svc._now() if now is None else float(now)
        decision = self.decide(now)
        if not decision["send"]:
            self._record(now, decision)
            return "no outreach: " + decision["reason"]
        nonce = secrets.token_hex(8)
        s = self.svc.settings
        with self.svc._lock:
            out = self._state()
            key = out["session_key"]
        text = render(OUTREACH_INSTRUCTION.format(nonce=nonce), s["owner_name"])
        accepted = bool(inject(text, key))
        with self.svc._lock:
            out = self._state()
            if accepted:
                out["pending"] = {"nonce": nonce, "at": now, "reason": decision["reason"],
                                  "promise": decision.get("promise")}
                decision = {**decision, "result": "queued"}
            else:
                decision = {**decision, "send": False, "result": "refused",
                            "reason": "Hermes refused the injection; set plugins.entries.hermes-guilt."
                                      "allow_gateway_injection: true and check the bound chat"}
            self._save(out)
        self._record(now, decision)
        return ("outreach queued: " if accepted else "outreach not sent: ") + decision["reason"]

    def _record(self, now: float, decision: dict) -> None:
        with self.svc._lock:
            out = self._state()
            out["last_decision"] = {"at": now, **{k: v for k, v in decision.items() if k != "promise"}}
            self._save(out)

    # ------------------------------------------------------------------ turn

    def handle_turn(self, user_message: Any, now: float | None = None) -> tuple[bool, str | None]:
        """If this turn is the plugin's own outreach cue, account for it and return its context.

        Returns ``(True, context)`` for a recognised cue, ``(False, None)`` for any other turn.
        """
        text = message_text(user_message)
        match = MARKER_RE.search(text)
        if not match:
            return False, None
        now = self.svc._now() if now is None else float(now)
        s = self.svc.settings
        engine = self.svc._engine(s)
        zone = clock.resolve_zone(s["timezone"] or None)
        with self.svc._lock:
            out = self._state()
            pending = out.get("pending") or {}
            if pending.get("nonce") != match.group(1) or now - float(pending.get("at", 0)) > PENDING_TTL_SECONDS:
                return False, None
            rel = self.svc._load(engine, now)
            hours = (now - float(rel["last_user_at"])) / 3600.0 if rel.get("last_user_at") else 0.0
            engine.on_reach_out(rel, 1, now)
            self.svc._save(rel)
            today = datetime.fromtimestamp(now, zone).date().isoformat()
            out["count_today"] = (int(out.get("count_today", 0)) if out.get("day") == today else 0) + 1
            out["day"] = today
            out["last_at"] = now
            out.pop("pending", None)
            self._save(out)
            promise = pending.get("promise")
            if promise:
                items = self.svc._commitments()
                for c in items:
                    if c["id"] == promise["id"]:
                        c["nudged"] = True
                self.svc.store.set("commitments", items)
        return True, self._context(engine, s, rel, hours, promise, now)

    def _context(self, engine, s: dict, rel: dict, hours: float, promise: dict | None, now: float) -> str:
        t = OUTREACH_CONTEXT
        label, tone = PHASE_TEXT[rel["phase"]]
        lines = [t["header"], f"Phase: {label} ({rel['phase']}).", f"How to sound: {tone}"]
        lines.append(t["gap"].format(hours=round(hours, 1), waking=round(engine.waking_gap_hours(rel, now), 1),
                                     unanswered=max(0, int(rel.get("unanswered", 0)) - 1)))
        if promise:
            lines.append(t["overdue" if promise["status"] == "overdue" else "due"].format(item=promise["description"]))
        elif rel["phase"] in {"missing", "anxious", "angry"}:
            lines.append(t[rel["phase"]])
        lines.append(t["repeat"])
        return render("\n".join(lines), s["owner_name"])

    def status(self) -> dict:
        out = self._state()
        s = self.svc.settings
        return {
            "enabled": bool(s["outreach_enabled"]),
            "bound": bool(out.get("session_key")),
            "platform": out.get("platform", ""),
            "sent_today": out.get("count_today", 0),
            "last_at": out.get("last_at"),
            "pending": bool(out.get("pending")),
            "last_decision": out.get("last_decision"),
        }
