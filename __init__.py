"""hermes-guilt: Hermes plugin registration.

Wires the relational grievance engine into Hermes:
  * ``pre_llm_call``  records each owner turn and injects the current relational state.
  * ``guilt_commitment`` tool lets the model track promises the user makes.
  * ``guilt_boundary`` tool records boundaries the agent sets or repairs.
  * ``/guilt`` slash command shows status, history, or resets the state, and binds the chat
    used for proactive outreach.
  * An idle task (at most hourly) lets the agent message the owner first. Off by default.
"""
import json
import logging

from .guilt.outreach import Outreach
from .guilt.service import DEFAULT_SETTINGS, GuiltService

log = logging.getLogger(__name__)

COMMITMENT_SCHEMA = {
    "name": "guilt_commitment",
    "description": (
        "Track promises the user makes to you about a specific time (\"I'll call you tomorrow at 8\", "
        "\"we'll watch it this weekend\"). Use 'add' when the user commits to something with a time; "
        "'fulfill' when the user actually does it; 'cancel' only when the user explicitly calls it off "
        "before its deadline; 'list' to see open promises. Promises that pass their deadline unfulfilled "
        "count as broken and lower your trust."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "fulfill", "cancel", "list"]},
            "description": {"type": "string", "description": "What the user promised (for add)."},
            "due_at": {"type": "string", "description": "ISO 8601 deadline (for add). Without an offset, the plugin's timezone is used."},
            "starts_at": {"type": "string", "description": "Optional ISO 8601 start of the promised window (for add)."},
            "commitment_id": {"type": "string", "description": "Id returned by add or list (for fulfill and cancel)."},
        },
        "required": ["action"],
    },
}

BOUNDARY_SCHEMA = {
    "name": "guilt_boundary",
    "description": (
        "Record a boundary in the relationship. 'refuse' or 'pause' when you decline a topic or request "
        "and the user pushes on it; 'repair' when an earlier boundary conflict has been talked through and "
        "resolved. Do not call it for ordinary disagreement."
    ),
    "parameters": {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["refuse", "pause", "repair"]}},
        "required": ["action"],
    },
}

HELP = ("Usage: /guilt [status|history|reset confirm|bind|unbind|outreach|help]\n"
        "  bind: run in the chat the agent should message first; outreach: show whether it would now")


def _fmt_status(snap: dict) -> str:
    lines = [
        f"Phase: {snap['phase']} ({snap['phase_label']})"
        + ("  [hysteresis locked]" if snap["hysteresis_locked"] else ""),
        f"Attachment S={snap['S']} (baseline {snap['S_bar']}), grievance G={snap['G']}",
        f"Outreach impulse I={snap['I']}, pride W={snap['W']}, would reach out: {snap['allow_reach_out']}",
        f"Security T_sec={snap['T_sec']}, boundary sensitivity B_sens={snap['B_sens']} -> {snap['attachment_style']}",
        f"Waking hours since last message: {snap['waking_gap_hours']} (grace {snap['effective_grace_hours']} h)",
    ]
    out = snap.get("outreach") or {}
    if out:
        lines.append(f"Outreach: enabled={out['enabled']}, chat bound={out['bound']}, sent today={out['sent_today']}")
    for c in snap["open_commitments"]:
        lines.append(f"Promise {c['id']} [{c['status']}] due {c['due_at']}: {c['description']}")
    return "\n".join(lines)


def register(ctx):
    def settings():
        return {key: ctx.get_config(key, default) for key, default in DEFAULT_SETTINGS.items()}

    service = GuiltService(ctx.state, settings)
    outreach = Outreach(service)

    def automated_turn() -> bool:
        """Turns Hermes itself started (process notifications, delegation results, Kanban wakes)."""
        try:
            return ctx.turn_origin() is not None
        except Exception:
            return False

    def before(user_message="", platform="", sender_id="", parent_session_id="", **kwargs):
        try:
            if not parent_session_id:
                handled, text = outreach.handle_turn(user_message)
                if handled:
                    return {"context": text} if text else None
            if automated_turn():
                return None
            if not service.applies(platform=platform, sender_id=sender_id,
                                   parent_session_id=parent_session_id or ""):
                return None
            text = service.on_turn(user_message)
        except Exception:  # fail open: never block a turn on this plugin
            log.exception("hermes-guilt: turn not recorded")
            return None
        return {"context": text} if text else None

    def tool_commitment(params, **kwargs):
        try:
            result = service.commitment(
                str(params.get("action", "")),
                description=str(params.get("description", "") or ""),
                due_at=str(params.get("due_at", "") or ""),
                starts_at=str(params.get("starts_at", "") or ""),
                commitment_id=str(params.get("commitment_id", "") or ""),
            )
            return json.dumps({"success": True, **result}, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)

    def tool_boundary(params, **kwargs):
        try:
            return json.dumps({"success": True, **service.boundary(str(params.get("action", "")))})
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)})

    def command(raw_args: str = "", session_key: str = "", platform: str = "") -> str:
        args = (raw_args or "").split()
        sub = args[0].lower() if args else "status"
        if sub == "status":
            return _fmt_status({**service.status(), "outreach": outreach.status()})
        if sub == "history":
            rows = service.history(15)
            if not rows:
                return "No history yet."
            return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        if sub == "bind":
            try:
                outreach.bind(session_key or "", platform or "")
            except ValueError as exc:
                return str(exc)
            note = "" if settings()["outreach_enabled"] else " Outreach is still off: set outreach_enabled: true."
            return ("This chat is now where the agent may message you first. Hermes must also allow it: "
                    "plugins.entries.hermes-guilt.allow_gateway_injection: true." + note)
        if sub == "unbind":
            outreach.unbind()
            return "Outreach chat unbound; the agent will not message first."
        if sub == "outreach":
            d = outreach.decide()
            st = outreach.status()
            return (f"Outreach enabled: {st['enabled']}, chat bound: {st['bound']} {st['platform']}, "
                    f"sent today: {st['sent_today']}\n"
                    f"Would message now: {d['send']} ({d['reason']}). Checks run at most hourly.")
        if sub == "reset":
            if args[1:2] != ["confirm"]:
                return "This erases the relationship state and all promises. Run /guilt reset confirm"
            service.reset()
            return "hermes-guilt state reset."
        return HELP

    ctx.register_hook("pre_llm_call", before)
    ctx.register_tool(name="guilt_commitment", toolset="hermes_guilt", schema=COMMITMENT_SCHEMA,
                      handler=tool_commitment)
    ctx.register_tool(name="guilt_boundary", toolset="hermes_guilt", schema=BOUNDARY_SCHEMA,
                      handler=tool_boundary)
    ctx.register_command("guilt", command, description="Show or reset the relational grievance state",
                         args_hint="[status|history|reset confirm|bind|unbind|outreach]")

    def outreach_task(run=None):
        return outreach.tick(lambda text, key: ctx.inject_message(text, role="user", session_key=key))

    if hasattr(ctx, "register_idle_task"):  # experimental Hermes API; absent in older releases
        ctx.register_idle_task("outreach", outreach_task, interval_hours=1, min_idle_hours=0)
    else:
        log.info("hermes-guilt: this Hermes has no register_idle_task; proactive outreach unavailable")
