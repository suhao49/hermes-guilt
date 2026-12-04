# hermes-guilt

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that gives the agent a
persistent relational state: silence, broken promises and perfunctory replies build up grievance;
the agent's tone follows it; and once things have gone cold, one casual "hey" does not fix them.
Only sincere repair sustained over several turns does.

The dynamics are the relational compartment of
[Hermes_Soul_patch](https://github.com/gejifeng/Hermes_Soul_patch) (`hermes_soul/dynamics.py`),
extracted from its standalone service and repackaged as a self-contained plugin. No external
service, database or network access is needed.

## What it does

On every turn from the owner (`pre_llm_call`) the plugin:

1. integrates the state forward over the time since the last turn;
2. marks promises whose window opened as due, and those past their deadline as broken;
3. applies the owner's message as an impulse (apology and demand cues, message length);
4. injects a short description of the current state into the user message, never the system
   prompt. While everything is calm, it injects nothing.

| Phase | Typical trigger (no sleep window) | Tone given to the model |
| --- | --- | --- |
| `attached` | normal contact | warm, relaxed |
| `missing` | > 3 waking h of silence | gently missing the user |
| `anxious` | ~12 h | hurt, a little sulky |
| `angry` | ~3 days | hardened, sets boundaries |
| `cold` | ~5 days | guarded, brief; **hysteresis lock on** |
| `detached` | ~5.5 days | withdrawn, independent; lock on |

When the user returns during `missing`, `anxious` or `angry`, one message restores warmth.
After `cold` or `detached`, the lock holds until attachment S ≥ 0.35 and grievance G ≤ 0.55:
casual messages move it slowly, demands move it backwards, and longer apologies move it fastest.
Releasing the lock after a real conflict raises long-term trust.

### State variables

| Variable | Meaning | Timescale |
| --- | --- | --- |
| `G` | grievance: accumulates per waking hour of silence beyond the grace window | hours to days |
| `S`, `S_bar` | attachment on a cusp-catastrophe double well, and its slow baseline | ~14 h / 32 h |
| `I`, `W` | outreach impulse and pride inhibitor (FitzHugh–Nagumo pair) | 1.5 h / 18 h |
| `T_sec`, `B_sens` | security reserve and boundary sensitivity; they set the grace window (1.2–6 h) and how fast grievance grows | ~15 days |

Kept promises and repaired conflicts raise `T_sec`; broken promises and refused boundaries raise
`B_sens` and lower `T_sec`, shifting the long-term attachment style between `secure_trusting`,
`balanced` and `guarded_sensitive`.

## Texting first (off by default)

The agent can message the user first. This is the plugin version of the original's reach-out loop.
Three switches must all be on:

1. Run `/guilt bind` inside the chat the agent should message (for example your Telegram DM with the bot).
2. Set the plugin setting `outreach_enabled: true`.
3. Allow the plugin to start turns, in Hermes' `config.yaml`:

   ```yaml
   plugins:
     entries:
       hermes-guilt:
         allow_gateway_injection: true
   ```

How it works:

* A Hermes idle task (`ctx.register_idle_task`, experimental in Hermes) checks at most once an hour.
* It sends only when every gate passes:
  * outside the sleep window and quiet hours (22:00–08:00 by default);
  * the user has not written in the last 15 minutes;
  * no conversation pause is active;
  * under the daily cap (4);
  * the wait since the last outreach has passed (60 min × 1.8^unanswered batches × (1 + 0.8 W), capped at 24 h);
  * a reason exists: either at least 3 waking hours of silence and the engine allows reaching out
    (`missing`, `anxious` or `angry`, impulse firing, pride below cutoff), or a promise is due or
    broken (not in `cold` or `detached`, at least 30 min after the user's last message, one nudge per promise).
* It then injects a cue, marked with a random nonce, into the bound chat. The agent's reply to that
  cue is the message the user receives.
* The plugin's own hook recognises the cue. It counts the turn as an unanswered outreach (pride up,
  impulse reset, grievance grows faster; from the second unanswered one, attachment drops), not as
  the user writing, and gives the model the tone: miss you, mild complaint, a blunt boundary, or a
  promise reminder.
* Ignored outreach backs off and stops once the relationship turns `cold`. In a simulation of 8 days
  of silence it sent at 3 h, 22 h and 76 h, then stopped.
* `/guilt outreach` shows whether it would send now and why not.

Limits, compared with the original:

* Checks run hourly at most; the original checked about every 12 minutes.
* The cue stays in the chat's history as a user-side turn the model can see. The person on Telegram
  does not see it.
* Whatever the cue's turn produces is delivered, so the decision not to send is made by the gates
  above, never by the model.
* One message per outreach; the original sent bursts of 1–3 with typing pauses.
* Hermes delivers the reply on messaging platforms and in TUI/Desktop sessions bound by key. The classic CLI
  does not display injected turns.

## Tools, command and hooks

* `guilt_commitment`: `add` (description, ISO `due_at`, optional `starts_at`), `fulfill`, `cancel`
  (only before the deadline) and `list`. The model records promises the user makes; an unfulfilled
  promise past its deadline counts as broken.
* `guilt_boundary`: `refuse`, `pause` or `repair`. Updates the long-term plasticity.
* `/guilt status | history | reset confirm`: inspect the raw state or start over.
* `/guilt bind | unbind | outreach`: choose the chat for texting first, or check whether it would send now.
* Hook: `pre_llm_call` only. Turns from subagents (`parent_session_id`), `cron`, and turns Hermes
  starts itself (background-process notifications, delegation results, Kanban wakes) never count.
* Idle task: `outreach`, hourly; it does nothing unless outreach is enabled and a chat is bound.

State lives in the plugin's profile-scoped `ctx.state` (`<HERMES_HOME>/plugin-data/…/state.json`).
It is a single relationship per Hermes profile.

## Install

```bash
hermes plugins install suhao49/hermes-guilt --enable
```

or clone this repository into `~/.hermes/plugins/hermes-guilt` and run
`hermes plugins enable hermes-guilt`.

## Settings

Set them with `hermes plugins config hermes-guilt`; they are stored under
`plugins.entries.hermes-guilt.settings`.

| Key | Default | Meaning |
| --- | --- | --- |
| `owner_name` | `the user` | how the injected text refers to the user |
| `owner_ids` | `[]` | sender ids that count (empty: everyone) |
| `platforms` | `[]` | platforms that count (empty: all) |
| `exclude_platforms` | `["cron"]` | platforms that never count |
| `timezone` | host zone | IANA zone for the sleep window and promise times |
| `sleep_schedule` | disabled | `{enabled, start: "HH:MM", end: "HH:MM"}`; silence inside it accrues no grievance |
| `extra_apology_words`, `extra_demanding_words` | `[]` | extra cue phrases |
| `quiet_when_attached` | `true` | inject nothing while calm |
| `show_numbers` | `false` | append raw S, G, I, W, T_sec and B_sens to the injected text |
| `outreach_enabled` | `false` | let the agent message first (see above) |
| `outreach_quiet_hours` | `{start: "22:00", end: "08:00"}` | no proactive messages in this window; equal start and end disables it |
| `outreach_max_per_day` | `4` | cap on proactive messages per local day |
| `outreach_base_interval_minutes` | `60` | base wait between proactive messages |
| `outreach_min_gap_hours` | `3.0` | waking hours of silence before texting first |

## Differences from Hermes_Soul_patch

* Only the relational compartment is kept. In the source, none of its seven equations reads the
  mood, energy, curiosity or sleep-pressure variables, so removing those does not change it.
  Verified numerically: with the same inputs, S, S_bar, G, I, W, T_sec and B_sens match the
  original `Dynamics` class to 0.0 difference, through every phase, the hysteresis lock, a demand
  and the repair.
* The grace-window "kick" (G floor of 0.08 and outreach impulse set to fire) runs after each
  15-minute integration step, rather than once per `advance` call. The original daemon called
  `advance` every few minutes; this plugin runs only on turns. Without the change, results would
  depend on how often the user writes.
* The waking-silence gap is accumulated exactly per step instead of estimated backwards.
* English cue words replace the original Chinese ones. Message length is counted as non-space
  characters ÷ 3 against the source's constant of 18, which was calibrated on Chinese character
  counts. Both are adaptations, not part of the source.
* Promises are recorded and fulfilled by the model through `guilt_commitment`. The source parsed
  Chinese time expressions and matched fulfilment by keywords and embeddings.
* Proactive outreach runs on Hermes' idle-task scheduler and `inject_message` instead of a daemon
  posting to bot APIs, with the limits listed under "Texting first". The daily cap defaults to 4
  (the original's was 32 messages), and the original's "share something I just read" messages are not ported.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

## License

MIT. Derived from Hermes_Soul_patch © 2026 gejifeng; see [LICENSE](LICENSE).
