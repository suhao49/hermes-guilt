"""Glue between the engine, a key/value store, user settings and the text injected into turns.

The store needs only ``get(key, default)`` and ``set(key, value)`` with JSON values, which is
what Hermes' ``ctx.state`` provides. Nothing here imports Hermes, so it is testable standalone.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable

from . import clock
from .engine import Engine
from .text import (APOLOGY_WORDS, ATTACHMENT_TEXT, CONTEXT_TEXT, DEMANDING_WORDS, PHASE_TEXT,
                   render)

STATE_KEY = "relationship"
COMMITMENTS_KEY = "commitments"
COMMITMENT_LIMIT = 50

DEFAULT_SETTINGS: dict[str, Any] = {
    "owner_name": "the user",
    "owner_ids": [],
    "platforms": [],
    "exclude_platforms": ["cron"],
    "timezone": "",
    "sleep_schedule": {"enabled": False, "start": "00:30", "end": "08:00"},
    "extra_apology_words": [],
    "extra_demanding_words": [],
    "quiet_when_attached": True,
    "show_numbers": False,
    # Proactive outreach (the agent texting first). Off by default; also needs /guilt bind and
    # plugins.entries.hermes-guilt.allow_gateway_injection: true in Hermes' config.yaml.
    "outreach_enabled": False,
    "outreach_quiet_hours": {"start": "22:00", "end": "08:00"},
    "outreach_max_per_day": 4,
    "outreach_base_interval_minutes": 60,
    "outreach_min_gap_hours": 3.0,
}


def merge_settings(raw: dict | None) -> dict:
    out = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
           for k, v in DEFAULT_SETTINGS.items()}
    for key, value in (raw or {}).items():
        if key in out and value is not None:
            out[key] = value
    return out


def message_text(user_message: Any) -> str:
    """Text of a turn's user message; multimodal turns arrive as a list of content parts."""
    if isinstance(user_message, str):
        return user_message
    if isinstance(user_message, list):
        parts = []
        for part in user_message:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return str(user_message or "")


class GuiltService:
    def __init__(self, store, settings: dict | Callable[[], dict] | None = None,
                 now: Callable[[], float] = time.time):
        self.store = store
        self._settings = settings
        self._now = now
        self._lock = threading.RLock()

    # ------------------------------------------------------------- plumbing

    @property
    def settings(self) -> dict:
        raw = self._settings() if callable(self._settings) else self._settings
        return merge_settings(raw)

    def _engine(self, s: dict) -> Engine:
        return Engine(
            sleep_schedule=s["sleep_schedule"],
            zone=clock.resolve_zone(s["timezone"] or None),
            apology_words=tuple(APOLOGY_WORDS) + tuple(s["extra_apology_words"]),
            demanding_words=tuple(DEMANDING_WORDS) + tuple(s["extra_demanding_words"]),
        )

    def _load(self, engine: Engine, now: float) -> dict:
        return engine.normalize(self.store.get(STATE_KEY, None), now)

    def _save(self, st: dict) -> None:
        self.store.set(STATE_KEY, st)

    def applies(self, *, platform: str = "", sender_id: str = "", parent_session_id: str = "") -> bool:
        """Whether a turn counts as the owner talking to the agent."""
        s = self.settings
        if parent_session_id:
            return False
        platform = str(platform or "")
        if platform in {str(p) for p in s["exclude_platforms"]}:
            return False
        if s["platforms"] and platform not in {str(p) for p in s["platforms"]}:
            return False
        if s["owner_ids"] and str(sender_id or "") not in {str(o) for o in s["owner_ids"]}:
            return False
        return True

    # ---------------------------------------------------------------- turns

    def on_turn(self, user_message: Any, now: float | None = None) -> str | None:
        """Record an owner message and return the context text for this turn (or None)."""
        now = self._now() if now is None else float(now)
        s = self.settings
        engine = self._engine(s)
        with self._lock:
            st = self._load(engine, now)
            engine.advance(st, now)
            events = self._check_commitments(engine, st, now)
            info = engine.on_owner_message(st, message_text(user_message), now)
            if info["was_locked"]:
                st["repair_turns"] = int(st.get("repair_turns", 0)) + 1
            unlocked_now = info["was_locked"] and not info["hysteresis_locked"]
            repair_turns = int(st.get("repair_turns", 0))
            if not info["hysteresis_locked"]:
                st["repair_turns"] = 0
            self._save(st)
        return self._render(engine, s, st, info, events, repair_turns, unlocked_now, now)

    # ---------------------------------------------------------- commitments

    def _commitments(self) -> list[dict]:
        items = self.store.get(COMMITMENTS_KEY, None)
        return list(items) if isinstance(items, list) else []

    def _check_commitments(self, engine: Engine, st: dict, now: float) -> list[dict]:
        """Move scheduled promises to anticipating/overdue and apply their impulses."""
        items, events = self._commitments(), []
        for c in items:
            if c["status"] == "scheduled" and c.get("starts_at") and c["starts_at"] <= now <= c["due_at"]:
                c["status"], c["updated_at"] = "anticipating", now
                engine.on_commitment_event(st, "anticipating", now)
                events.append(c)
            elif c["status"] in {"scheduled", "anticipating"} and now > c["due_at"]:
                c["status"], c["updated_at"] = "overdue", now
                engine.on_commitment_event(st, "overdue", now)
                events.append(c)
        if events:
            self.store.set(COMMITMENTS_KEY, items)
        return events

    def parse_time(self, value: str, s: dict | None = None) -> float:
        s = s or self.settings
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=clock.resolve_zone(s["timezone"] or None))
        return dt.timestamp()

    def commitment(self, action: str, *, description: str = "", due_at: str = "",
                   starts_at: str = "", commitment_id: str = "", now: float | None = None) -> dict:
        now = self._now() if now is None else float(now)
        s = self.settings
        engine = self._engine(s)
        with self._lock:
            items = self._commitments()
            if action == "list":
                return {"commitments": [self._public(c, s) for c in items
                                        if c["status"] in {"scheduled", "anticipating", "overdue"}]}
            if action == "add":
                if not description.strip() or not due_at:
                    raise ValueError("add needs description and due_at")
                due = self.parse_time(due_at, s)
                start = self.parse_time(starts_at, s) if starts_at else None
                if start is not None and start > due:
                    raise ValueError("starts_at is after due_at")
                if due <= now:
                    raise ValueError("due_at is in the past")
                item = {"id": uuid.uuid4().hex[:8], "description": description.strip()[:300],
                        "due_at": due, "starts_at": start, "status": "scheduled",
                        "created_at": now, "updated_at": now}
                items.append(item)
                items = self._trim(items)
                self.store.set(COMMITMENTS_KEY, items)
                return {"added": self._public(item, s)}
            item = next((c for c in items if c["id"] == commitment_id), None)
            if item is None:
                raise ValueError(f"no commitment with id {commitment_id!r}")
            if item["status"] not in {"scheduled", "anticipating", "overdue"}:
                raise ValueError(f"commitment {commitment_id} is already {item['status']}")
            if action == "fulfill":
                st = self._load(engine, now)
                engine.on_commitment_event(st, "fulfilled", now)
                self._save(st)
                item["status"] = "fulfilled"
            elif action == "cancel":
                if item["status"] == "overdue":
                    raise ValueError("an overdue commitment cannot be cancelled; it was already broken")
                item["status"] = "cancelled"
            else:
                raise ValueError(f"unknown action {action!r}")
            item["updated_at"] = now
            self.store.set(COMMITMENTS_KEY, items)
            return {"fulfilled" if action == "fulfill" else "cancelled": self._public(item, s)}

    @staticmethod
    def _trim(items: list[dict]) -> list[dict]:
        if len(items) <= COMMITMENT_LIMIT:
            return items
        closed = [c for c in items if c["status"] in {"fulfilled", "cancelled", "overdue"}]
        drop = {c["id"] for c in sorted(closed, key=lambda c: c["updated_at"])[:len(items) - COMMITMENT_LIMIT]}
        return [c for c in items if c["id"] not in drop]

    def _public(self, c: dict, s: dict) -> dict:
        zone = clock.resolve_zone(s["timezone"] or None)
        fmt = lambda ts: datetime.fromtimestamp(ts, zone).isoformat(timespec="minutes") if ts else None
        return {"id": c["id"], "description": c["description"], "status": c["status"],
                "starts_at": fmt(c.get("starts_at")), "due_at": fmt(c["due_at"])}

    # ------------------------------------------------------------ boundaries

    def boundary(self, action: str, now: float | None = None) -> dict:
        now = self._now() if now is None else float(now)
        s = self.settings
        engine = self._engine(s)
        with self._lock:
            st = self._load(engine, now)
            engine.on_boundary_event(st, action, now)
            if action == "pause":
                st["last_pause_at"] = now
            self._save(st)
            return {"recorded": action, "attachment_style": engine.classify_attachment_style(st["T_sec"], st["B_sens"])}

    # ---------------------------------------------------------------- admin

    def status(self, now: float | None = None) -> dict:
        now = self._now() if now is None else float(now)
        s = self.settings
        engine = self._engine(s)
        with self._lock:
            st = self._load(engine, now)
            engine.advance(st, now)
            self._check_commitments(engine, st, now)
            self._save(st)
            snap = engine.snapshot(st, now)
        snap["phase_label"] = render(PHASE_TEXT[snap["phase"]][0], s["owner_name"])
        snap["min_outreach_interval_seconds"] = engine.min_outreach_interval(st)
        snap["open_commitments"] = self.commitment("list", now=now)["commitments"]
        return snap

    def history(self, limit: int = 10) -> list[dict]:
        st = self.store.get(STATE_KEY, None) or {}
        return list(st.get("history") or [])[-limit:]

    def reset(self) -> None:
        with self._lock:
            self.store.set(STATE_KEY, None)
            self.store.set(COMMITMENTS_KEY, [])

    # -------------------------------------------------------------- rendering

    def _render(self, engine: Engine, s: dict, st: dict, info: dict, events: list[dict],
                repair_turns: int, unlocked_now: bool, now: float) -> str | None:
        owner = s["owner_name"]
        t = CONTEXT_TEXT
        phase = st["phase"]
        style = engine.classify_attachment_style(st["T_sec"], st["B_sens"])
        overdue = [c for c in self._commitments() if c["status"] == "overdue" and now - c["updated_at"] < 72 * 3600]
        due = [c for c in events if c["status"] == "anticipating"]
        notable_gap = info["waking_gap_hours"] >= engine.effective_params(st)["grace_hours"]
        quiet = (phase == "attached" and not info["hysteresis_locked"] and not unlocked_now
                 and info["pre_phase"] == "attached" and not overdue and not due
                 and not notable_gap and style == "balanced")
        if quiet and s["quiet_when_attached"]:
            return None

        label, tone = PHASE_TEXT[phase]
        pre_label = PHASE_TEXT[info["pre_phase"]][0]
        lines = [t["header"], t["phase"].format(label=label, phase=phase), t["tone"].format(tone=tone)]
        if info["hours_since"] is None:
            lines.append(t["first"])
        elif notable_gap:
            lines.append(t["gap"].format(hours=round(info["hours_since"], 1), waking=round(info["waking_gap_hours"], 1)))
        if info["pre_phase"] != phase:
            lines.append(t["shift"].format(pre=pre_label, post=label))
        if info["hysteresis_locked"]:
            lines.append(t["locked"].format(turns=repair_turns))
        elif unlocked_now:
            lines.append(t["unlocked_now"])
        if style != "balanced":
            lines.append(t["attachment"].format(style=style, desc=ATTACHMENT_TEXT[style]))
        if overdue:
            lines.append(t["overdue"].format(items="; ".join(f'"{c["description"]}"' for c in overdue[:3])))
        if due:
            lines.append(t["due"].format(items="; ".join(f'"{c["description"]}"' for c in due[:3])))
        if s["show_numbers"]:
            snap = engine.snapshot(st, now)
            nums = ", ".join(f"{k}={snap[k]}" for k in ("S", "S_bar", "G", "I", "W", "T_sec", "B_sens"))
            lines.append(t["numbers"].format(numbers=nums))
        return render("\n".join(lines), owner)
