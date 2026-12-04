"""Relational compartment of the Hermes_Soul_patch dynamics, as a standalone engine.

State variables (time unit: hours):
    S      in [-1.2, 1.2] : attachment / security potential (bistable, cusp-catastrophe normal form)
    S_bar  in [-1.2, 1.2] : slow habituation baseline of S
    G      in [0.0, 3.0]  : grievance: accumulated neglect tension (slow control parameter of S)
    I      in [-2.0, 2.0] : outreach impulse (FitzHugh-Nagumo fast excitable variable)
    W      in [0.0, 3.5]  : pride / self-respect inhibitor (FitzHugh-Nagumo slow variable)
    T_sec  in [-1.0, 1.0] : ultra-slow security reserve (raised by kept promises and repair)
    B_sens in [0.0, 1.0]  : ultra-slow boundary sensitivity (raised by broken promises and refusals)

In the source, no equation for these seven variables reads the mood, energy, curiosity or
sleep-pressure variables (V, P_V, A, C, H, eta), so the subsystem is extracted unchanged: the
constants, right-hand side, phase thresholds, hysteresis rules and event impulses are the
source's. The engine works on a plain JSON-serialisable dict, so any store can persist it.

Deliberate differences from the source:
  * The waking-silence gap seen by each RK4 sub-step is accumulated exactly from the owner's last
    message, instead of being estimated backwards from the total gap.
  * Event impulses drop their effects on the removed mood variables (V, P_V, C).
  * Legacy state-migration and bootstrap code is omitted.
"""
from __future__ import annotations

import time
from datetime import tzinfo, timezone

from . import clock
from .text import APOLOGY_WORDS, DEMANDING_WORDS, PHASE_FLAGS

KEYS = ("S", "S_bar", "G", "I", "W", "T_sec", "B_sens")
BOUNDS = {
    "S": (-1.2, 1.2), "S_bar": (-1.2, 1.2), "G": (0.0, 3.0), "I": (-2.0, 2.0),
    "W": (0.0, 3.5), "T_sec": (-1.0, 1.0), "B_sens": (0.0, 1.0),
}
HISTORY_LIMIT = 50


def clamp(val, lo, hi):
    return max(lo, min(hi, float(val)))


def message_weight(text: str) -> float:
    """Message length in the units of the source's length factor (``weight / 18``).

    The source constant was calibrated on character counts of short chat messages in a script
    where one character carries roughly what three Latin characters do, so non-space characters
    are counted at 1/3. This scaling is an adaptation, not taken from the source.
    """
    return sum(1 for ch in text if not ch.isspace()) / 3.0


class Engine:
    """Fast-slow jump-ODE for grievance, attachment hysteresis, pride and trust plasticity."""

    TAU_S = 14.0          # attachment relaxation timescale (h)
    TAU_S_BAR = 32.0      # habituation timescale (h)
    ALPHA_G = 0.48        # coupling of grievance G into the attachment potential
    BETA_0 = 0.18         # baseline attachment bias at G = 0

    GRACE_HOURS = 3.0     # waking hours of silence before G starts accumulating
    MU_G = 0.022          # base accumulation rate of G per waking hour of silence
    ETA_UNANSWERED = 0.18 # rate multiplier per unanswered proactive message
    GAMMA_G = 0.12        # passive decay rate of G inside the grace window
    G_MAX = 3.0

    TAU_I = 1.5
    TAU_W = 18.0
    I_THRESHOLD = 0.15    # firing threshold for proactive outreach
    W_CUTOFF = 2.2        # pride ceiling above which outreach shuts down

    TAU_PLASTICITY = 360.0  # ~15-day drift of T_sec and B_sens back to baseline

    MAX_HORIZON_SECONDS = 14 * 86400
    STEP_SECONDS = 900.0    # 15-minute RK4 sub-steps

    def __init__(self, *, sleep_schedule: dict | None = None, zone: tzinfo | None = None,
                 apology_words=APOLOGY_WORDS, demanding_words=DEMANDING_WORDS):
        self.sleep_schedule = sleep_schedule or {}
        self.zone = zone or timezone.utc
        self.apology_words = tuple(w.lower() for w in apology_words)
        self.demanding_words = tuple(w.lower() for w in demanding_words)

    # ------------------------------------------------------------------ state

    def default_state(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        return {
            "S": 0.95, "S_bar": 0.95, "G": 0.0, "I": -0.6, "W": 0.0,
            "T_sec": 0.0, "B_sens": 0.15,
            "phase": "attached",
            "bursts_since_reply": 0,
            "unanswered": 0,
            "hysteresis_locked": False,
            "last_user_at": None,
            "updated_at": now,
            "history": [],
        }

    def normalize(self, st: dict | None, now: float | None = None) -> dict:
        base = self.default_state(now)
        if not isinstance(st, dict) or "S" not in st:
            return base
        out = {**base, **st}
        out["S_bar"] = st.get("S_bar", out["S"])
        out["history"] = list(st.get("history") or [])
        return out

    def _asleep(self, ts: float) -> bool:
        return clock.is_asleep(self.sleep_schedule, ts, self.zone)

    def waking_gap_hours(self, st: dict, now: float) -> float:
        last = st.get("last_user_at")
        if not last:
            return 0.0
        return clock.waking_seconds(self.sleep_schedule, float(last), float(now), self.zone) / 3600.0

    def effective_params(self, st: dict) -> dict:
        """Map plasticity coordinates (T_sec, B_sens) onto the relational ODE's geometry."""
        t_sec = float(st.get("T_sec", 0.0))
        excess_b = max(0.0, float(st.get("B_sens", 0.15)) - 0.15)
        grace = clamp(self.GRACE_HOURS + 2.4 * t_sec - 0.8 * excess_b, 1.2, 6.0)
        mu_g = self.MU_G * clamp(1.0 - 0.42 * t_sec + 0.35 * excess_b, 0.45, 1.75)
        beta_0 = clamp(self.BETA_0 + 0.10 * t_sec, 0.05, 0.30)
        return {"grace_hours": grace, "mu_g": mu_g, "beta_0": beta_0}

    # ------------------------------------------------------------ classifiers

    @staticmethod
    def classify_phase(S, G, waking_hours=0.0, bursts=0, hysteresis_locked=False, grace_hours=3.0):
        if S <= -0.72 or (S <= -0.55 and G >= 2.1):
            return "detached"
        if S <= -0.22 or (hysteresis_locked and S < 0.20) or bursts >= 6:
            return "cold"
        if S <= 0.35 or G >= 1.15 or bursts >= 4:
            return "angry"
        if G >= 0.52 or waking_hours >= max(8.0, 4.0 * grace_hours) or bursts >= 2:
            return "anxious"
        if G >= 0.06 or waking_hours >= grace_hours:
            return "missing"
        return "attached"

    @staticmethod
    def classify_attachment_style(T_sec, B_sens):
        if T_sec >= 0.22 and B_sens <= 0.25:
            return "secure_trusting"
        if T_sec <= -0.20 or B_sens >= 0.42:
            return "guarded_sensitive"
        return "balanced"

    # ------------------------------------------------------------------- ODE

    def _drive_I(self, S, G, W, waking_hours, bursts, grace_hours):
        if waking_hours < grace_hours or G < 0.05:
            return -0.4
        if S <= -0.22 or W >= self.W_CUTOFF or bursts >= 6:
            return -1.2
        return 0.65 + 0.55 * min(G, 1.5) + 0.25 * S

    def _rhs(self, y: dict, *, asleep: bool, gap_h: float, unanswered: int, bursts: int, locked: bool):
        S, S_bar, G, I, W, T_sec, B_sens = (y[k] for k in KEYS)
        params = self.effective_params(y)
        grace_h, mu_g, beta_0 = params["grace_hours"], params["mu_g"], params["beta_0"]

        if asleep:
            dG = dS = dS_bar = 0.0
        else:
            if gap_h >= grace_h:
                rate = mu_g * (1.0 + self.ETA_UNANSWERED * min(unanswered, 12))
                dG = rate * max(0.0, 1.0 - G / self.G_MAX)
            elif locked:
                dG = 0.0
            else:
                dG = -self.GAMMA_G * G
            dS = (S - S ** 3 - self.ALPHA_G * G + beta_0) / self.TAU_S
            dS_bar = (S - S_bar) / self.TAU_S_BAR

        j_drive = self._drive_I(S, G, W, gap_h, bursts, grace_h)
        dI = (I - I ** 3 / 3.0 - W + j_drive) / self.TAU_I
        if gap_h >= grace_h:
            dW = (max(0.0, I) - 0.35 * (W - 0.22 * bursts)) / self.TAU_W
        else:
            dW = -0.50 * W / self.TAU_W

        dT_sec = -T_sec / self.TAU_PLASTICITY
        dB_sens = (0.15 - B_sens) / self.TAU_PLASTICITY
        return (dS, dS_bar, dG, dI, dW, dT_sec, dB_sens)

    def advance(self, st: dict, now: float | None = None) -> dict:
        """Integrate from ``st['updated_at']`` to ``now`` (RK4, 15-minute sub-steps, 14-day cap)."""
        now = time.time() if now is None else float(now)
        last_t = float(st.get("updated_at", now))
        if now <= last_t:
            return self._finalize(st, now, self.waking_gap_hours(st, now))

        t = max(last_t, now - self.MAX_HORIZON_SECONDS)
        last_user = st.get("last_user_at")
        gap_s = clock.waking_seconds(self.sleep_schedule, float(last_user), t, self.zone) if last_user else 0.0
        unanswered = int(st.get("unanswered", 0))
        bursts = int(st.get("bursts_since_reply", 0))
        locked = bool(st.get("hysteresis_locked", False))

        while t < now:
            dt_sec = min(self.STEP_SECONDS, now - t)
            dt_h = dt_sec / 3600.0
            asleep = self._asleep(t + 0.5 * dt_sec)
            sub_gap = ((gap_s + (0.0 if asleep else 0.5 * dt_sec)) / 3600.0) if last_user else 0.0

            def f(vec):
                return self._rhs(dict(zip(KEYS, vec)), asleep=asleep, gap_h=sub_gap,
                                 unanswered=unanswered, bursts=bursts, locked=locked)

            y0 = [float(st[k]) for k in KEYS]
            k1 = f(y0)
            k2 = f([y0[i] + 0.5 * dt_h * k1[i] for i in range(len(KEYS))])
            k3 = f([y0[i] + 0.5 * dt_h * k2[i] for i in range(len(KEYS))])
            k4 = f([y0[i] + dt_h * k3[i] for i in range(len(KEYS))])
            for i, k in enumerate(KEYS):
                lo, hi = BOUNDS[k]
                st[k] = clamp(y0[i] + (dt_h / 6.0) * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]), lo, hi)
            if last_user and not asleep:
                gap_s += dt_sec
            t += dt_sec
            if last_user:
                self._grace_kick(st, gap_s / 3600.0, bursts)

        gap_h = self.waking_gap_hours(st, now)
        self._grace_kick(st, gap_h, bursts)
        return self._finalize(st, now, gap_h)

    def _grace_kick(self, st: dict, gap_h: float, bursts: int) -> None:
        """Source rule: respond as soon as the waking gap crosses the grace window.

        The source applies this once per ``advance`` call, which its daemon made every few
        minutes. Applying it after every 15-minute sub-step reproduces that and makes the result
        independent of how often ``advance`` is called.
        """
        grace_h = self.effective_params(st)["grace_hours"]
        if gap_h < grace_h:
            return
        if st["G"] < 0.08:
            st["G"] = round(min(self.G_MAX, 0.08 + 0.02 * (gap_h - grace_h)), 4)
        if st["S"] > -0.22 and st["W"] < self.W_CUTOFF and bursts == 0 and st["I"] < self.I_THRESHOLD:
            st["I"] = round(self.I_THRESHOLD + 0.12, 4)

    def _finalize(self, st: dict, now: float, waking_gap_hours: float) -> dict:
        old_phase = st.get("phase", "attached")
        params = self.effective_params(st)
        new_phase = self.classify_phase(
            st["S"], st["G"], waking_gap_hours, st.get("bursts_since_reply", 0),
            st.get("hysteresis_locked", False), grace_hours=params["grace_hours"],
        )
        if new_phase in {"cold", "detached"}:
            st["hysteresis_locked"] = True
        elif st["S"] >= 0.45 and st["G"] <= 0.45:
            st["hysteresis_locked"] = False
        st["phase"] = new_phase
        st["updated_at"] = now
        if old_phase != new_phase:
            self._log(st, now, "phase_transition", {"from": old_phase, "to": new_phase,
                                                    "waking_gap_hours": round(waking_gap_hours, 1)})
        return st

    @staticmethod
    def _log(st: dict, now: float, kind: str, data: dict) -> None:
        hist = st.setdefault("history", [])
        hist.append({"at": now, "kind": kind, "S": round(st["S"], 3), "G": round(st["G"], 3), **data})
        del hist[:-HISTORY_LIMIT]

    # ---------------------------------------------------------------- events

    def on_owner_message(self, st: dict, text: str = "", now: float | None = None) -> dict:
        """Impulse when the owner writes. Implements the bistable hysteresis of the source.

        Integrates up to ``now`` first, then applies the jump, then records ``now`` as the
        owner's last message. Returns a summary of the transition.
        """
        now = time.time() if now is None else float(now)
        gap_h = self.waking_gap_hours(st, now)
        hours = (now - float(st["last_user_at"])) / 3600.0 if st.get("last_user_at") else None
        self.advance(st, now)
        pre_phase, pre_S, pre_G = st["phase"], st["S"], st["G"]
        was_locked = bool(st.get("hysteresis_locked", False))

        clean = (text or "").strip()
        lowered = clean.lower()
        length_factor = min(1.6, max(0.35, message_weight(clean) / 18.0))
        apology = any(w in lowered for w in self.apology_words)
        demanding = any(w in lowered for w in self.demanding_words) and not apology

        if pre_phase in {"cold", "detached"} or was_locked or pre_S <= -0.20:
            # Negative basin: one short or demanding message cannot cross the saddle barrier.
            if demanding:
                dS, dG = -0.08, -0.05
            else:
                dS = (0.22 if apology else 0.12) * length_factor
                dG = -(0.35 if apology else 0.18) * length_factor
            st["S"] = clamp(st["S"] + dS, -1.2, 1.2)
            st["G"] = clamp(st["G"] + dG, 0.0, self.G_MAX)
            st["bursts_since_reply"] = max(0, st.get("bursts_since_reply", 0) - (2 if apology else 1))
            st["W"] = clamp(st["W"] * 0.75, 0.0, 3.5)
            st["I"] = -0.6
            if st["S"] >= 0.35 and st["G"] <= 0.55 and st["bursts_since_reply"] == 0:
                st["hysteresis_locked"] = False
                st["S_bar"] = clamp(0.5 * st["S_bar"] + 0.5 * st["S"], -1.2, 1.2)
                if was_locked:  # genuine repair builds the slow security reserve
                    st["T_sec"] = clamp(st["T_sec"] + 0.06, -1.0, 1.0)
            else:
                st["hysteresis_locked"] = True
        else:
            # Positive basin: recovery.
            st["S"] = clamp(max(0.65, st["S"] + 0.35), -1.2, 1.2)
            st["S_bar"] = clamp(0.6 * st["S_bar"] + 0.4 * st["S"], -1.2, 1.2)
            st["G"] = clamp(st["G"] * 0.25 if pre_phase == "angry" else 0.0, 0.0, self.G_MAX)
            st["W"] = 0.0
            st["I"] = -0.6
            st["bursts_since_reply"] = 0
            st["hysteresis_locked"] = False

        st["last_user_at"] = now
        st["unanswered"] = 0
        self._finalize(st, now, 0.0)
        info = {
            "pre_phase": pre_phase,
            "post_phase": st["phase"],
            "pre_S": round(pre_S, 3), "post_S": round(st["S"], 3),
            "pre_G": round(pre_G, 3), "post_G": round(st["G"], 3),
            "waking_gap_hours": round(gap_h, 2),
            "hours_since": None if hours is None else round(hours, 2),
            "apology": apology, "demanding": demanding,
            "was_locked": was_locked,
            "hysteresis_locked": bool(st["hysteresis_locked"]),
            "fully_resolved": not st["hysteresis_locked"] and st["phase"] in {"attached", "missing"},
        }
        self._log(st, now, "owner_message", {"from": pre_phase, "to": st["phase"],
                                             "apology": apology, "demanding": demanding,
                                             "locked": info["hysteresis_locked"]})
        return info

    def on_reach_out(self, st: dict, count: int = 1, now: float | None = None) -> dict:
        """Impulse when the agent sends an unanswered proactive message burst of ``count`` messages."""
        now = time.time() if now is None else float(now)
        self.advance(st, now)
        bursts = int(st.get("bursts_since_reply", 0)) + 1
        st["bursts_since_reply"] = bursts
        st["unanswered"] = int(st.get("unanswered", 0)) + max(0, int(count))
        st["I"] = -1.15
        st["W"] = clamp(st["W"] + 0.26 * (1.0 + 0.15 * bursts), 0.0, 3.5)
        st["G"] = clamp(st["G"] + 0.10 * min(count, 4), 0.0, self.G_MAX)
        if bursts >= 2:
            st["S"] = clamp(st["S"] - 0.10 * min(bursts, 5), -1.2, 1.2)
        return self._finalize(st, now, self.waking_gap_hours(st, now))

    def on_commitment_event(self, st: dict, event_kind: str, now: float | None = None) -> dict:
        """Impulse and plasticity jump when a promise becomes due, is kept, or is broken."""
        now = time.time() if now is None else float(now)
        self.advance(st, now)
        if event_kind == "anticipating":
            if st["S"] > 0.15 and st["W"] < self.W_CUTOFF:
                st["I"] = clamp(max(st["I"], self.I_THRESHOLD + 0.12), -2.0, 2.0)
        elif event_kind == "fulfilled":
            st["T_sec"] = clamp(st["T_sec"] + 0.10, -1.0, 1.0)
            st["B_sens"] = clamp(st["B_sens"] - 0.04, 0.0, 1.0)
            st["S"] = clamp(st["S"] + 0.18, -1.2, 1.2)
            st["G"] = clamp(st["G"] - 0.35, 0.0, self.G_MAX)
        elif event_kind == "overdue":
            st["T_sec"] = clamp(st["T_sec"] - 0.14, -1.0, 1.0)
            st["B_sens"] = clamp(st["B_sens"] + 0.10, 0.0, 1.0)
            st["G"] = clamp(st["G"] + 0.42, 0.0, self.G_MAX)
            st["S"] = clamp(st["S"] - 0.14, -1.2, 1.2)
            if st["S"] > -0.15 and st["W"] < self.W_CUTOFF:
                st["I"] = clamp(max(st["I"], self.I_THRESHOLD + 0.18), -2.0, 2.0)
        else:
            raise ValueError(f"unknown commitment event {event_kind!r}")
        self._log(st, now, "commitment", {"event": event_kind})
        return self._finalize(st, now, self.waking_gap_hours(st, now))

    def on_boundary_event(self, st: dict, action: str, now: float | None = None) -> dict:
        """Plasticity update when a boundary is asserted (refuse/pause) or repaired."""
        now = time.time() if now is None else float(now)
        self.advance(st, now)
        if action in {"refuse", "pause"}:
            st["B_sens"] = clamp(st["B_sens"] + 0.10, 0.0, 1.0)
            st["T_sec"] = clamp(st["T_sec"] - 0.06, -1.0, 1.0)
        elif action == "repair":
            st["B_sens"] = clamp(st["B_sens"] - 0.06, 0.0, 1.0)
            st["T_sec"] = clamp(st["T_sec"] + 0.05, -1.0, 1.0)
        else:
            raise ValueError(f"unknown boundary action {action!r}")
        self._log(st, now, "boundary", {"action": action})
        return self._finalize(st, now, self.waking_gap_hours(st, now))

    # --------------------------------------------------------------- outputs

    def allow_reach_out(self, st: dict) -> bool:
        return bool(PHASE_FLAGS[st["phase"]]["allow_reach_out"] and st["S"] > -0.22
                    and st["W"] < self.W_CUTOFF and st["I"] >= self.I_THRESHOLD)

    def min_outreach_interval(self, st: dict, base_seconds: int = 3600) -> int:
        """Refractory period between proactive messages; grows with bursts and pride W."""
        factor = (1.8 ** min(int(st.get("bursts_since_reply", 0)), 4)) * (1.0 + 0.8 * float(st.get("W", 0.0)))
        return min(86400, max(base_seconds, int(base_seconds * factor)))

    def snapshot(self, st: dict, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        params = self.effective_params(st)
        return {
            "phase": st["phase"],
            **{k: round(float(st[k]), 3) for k in KEYS},
            "effective_grace_hours": round(params["grace_hours"], 2),
            "attachment_style": self.classify_attachment_style(st["T_sec"], st["B_sens"]),
            "hysteresis_locked": bool(st.get("hysteresis_locked")),
            "bursts_since_reply": int(st.get("bursts_since_reply", 0)),
            "waking_gap_hours": round(self.waking_gap_hours(st, now), 2),
            "allow_reach_out": self.allow_reach_out(st),
        }
