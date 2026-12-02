# Polymetis

Polymetis is a plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that decides per session which of Hermes's skills a model gets. On every turn it ranks the skills in Hermes's skill index against the user's message, on this machine and without a model, and it logs what it decided. By default it changes nothing that a model gets. Two features can be turned on: a short tip that names the matching skill, and a smaller request for local models behind `polytropos-router`.

It works on its own and needs no other plugin. [Polytropos](https://github.com/Lil-Clanky/polytropos), a plugin pack for Hermes, installs it too from its first release after v0.2.1, and the pack's model router works together with it.

## Install

```sh
hermes plugins install Lil-Clanky/polymetis
```

In a terminal, Hermes asks whether to enable it, and the default answer is no; without a terminal it leaves it off. Enable it later with `hermes plugins enable polymetis`. The Polytropos pack installs and enables it with the default settings, which only decide and log. Polymetis needs Hermes 0.23.2 or newer.

Update it with `hermes plugins update polymetis`. An install pinned to a commit, as with `--ref` or the pack, does not update that way; move it with `hermes plugins install Lil-Clanky/polymetis --force --ref <40-character commit>`, because `--force` alone reinstalls the commit it had.

Remove it with `hermes plugins remove polymetis`. Hermes then also drops its settings from `config.yaml`. Its log and its saved skill indexes stay in its data folder, see [Files](#files), until you delete that folder.

## What it does

- **Search.** Hermes lists every enabled skill in its system prompt, with a name, a category and a short description. Polymetis reads this list from Hermes's "## Skills" section, but not from a request that shows none of Hermes's skill tools: Hermes adds the list only with those tools, and a model without them cannot load a skill, as after a switch to skills off in a running chat. A big request, which Hermes passes to plugins only in short form, shows no tools, so there Polymetis reads the list as it is. Two known limits: a copy of that section in a context file or in memory, with at least as many skills, can count instead of Hermes's own; and a skill description with lines that look like the section's header or tags can hide other skills, which then also stay in the requests of an ablation's sessions and of local models. Polymetis ranks these skills against the turn's message with BM25, a word-matching score, and keeps the 10 best. A word in a skill's name counts double. Nothing leaves the machine for this. A notice that Hermes's gateway marks as not written by the user, such as the end of a background process, is not ranked. Other turns that Hermes starts by itself, such as the next step toward a `/goal`, are ranked and logged like the user's messages. A skill that is added or removed during a session, which Hermes announces in a note in the user's message, is ranked from the next session on, and only then counts among the loaded skills.
- **Level.** A session gets a level on its first turn that has a skill index to rank: `lean` when a skill reaches `min_score`, otherwise `none`. A session whose own requests carry no index, as with Hermes's `skills` toolset off, gets `none` at its first request. `full` comes only from `platform_levels`. The level stays for the session, so that a local model gets the same request on every turn and its prompt cache holds. When Hermes continues a chat in a new process, as after a restart or with the CLI's `--continue`, Polymetis takes the chat's turn count and level from its last line in the log. A session that started at `none` because nothing matched moves to `lean` once, on the first later turn that matches a skill.
- **Log.** One line per turn with names, scores, counts and reasons, never message text.

With the default settings this is all it does. The setting `apply` turns on what it may change, and an ablation has keys of its own.

## Modes

Polymetis runs in one of these modes. Hermes's `plugins enable` and `disable` and the settings `apply` and `ablation` switch between them, so a panel can too.

| Mode | How | What changes | From when |
|---|---|---|---|
| Off | `hermes plugins disable polymetis` | Nothing: Hermes does not load Polymetis, which then decides, logs and writes nothing. | See below. |
| Watch | `apply: []`, the default | Nothing that a model gets. Polymetis ranks, gives each session a level and logs. A level changes no request in this mode. | The next turn |
| Tips | `apply: [tips]` | A turn whose best skill reaches `min_score` gets a hint in its user message, for every model, in the cloud or local. | The next turn |
| Smaller local requests | `apply: [local_tools]` | A request that `polytropos-router` sends to a local model gets the variant of the session's level; other models get Hermes's request. Without that router nothing changes, and `status.json` names the problem. | The next turn. A running session keeps its level and skills, so a new `platform_levels` or `pin` counts from the next session. |
| Experiment | `ablation: {share: 0.25, until: "2026-12-31"}` | A share of new sessions runs without skills, for every model, and the report compares both groups. The other new sessions get what `apply` says. | The next load of the plugin, then each new session. It ends after the day `until` or with a share of 0, and its sessions get their skills back from their next turn. |

`apply: [tips, local_tools]` turns on both features. `log` is a switch apart from the modes: with `false` Polymetis keeps no log, live file or saved index from the next turn, and writes only `status.json`, so the report and a panel get nothing new.

Off and on: `hermes plugins enable polymetis`, on the command line or in Hermes's dashboard, loads Polymetis at once in the running gateway and in the Desktop app's or dashboard's backend; a CLI chat that is already open gets it at its next start. `hermes plugins disable polymetis` on the command line asks the running gateway to reload its plugins, so the gateway drops Polymetis at once. A disable in Hermes's dashboard only changes `config.yaml`: the running gateway keeps Polymetis until it restarts. An open TUI or CLI chat keeps it until it ends.

An ablation starts only in a process that loads the plugin while the ablation is set: a start or restart of Hermes or the gateway, or a reload of the gateway's plugins, as `hermes plugins disable` and `enable` cause. Until then `status.json` shows it as `waiting` for that process, and its log as a warning. From the load on, each new session gets a group. See [Ablation](#ablation).

## Settings

Polymetis reads its settings from `plugins.entries.polymetis.settings` in the profile's `config.yaml` at the start of every turn, so a change counts from the next turn. A turn in progress goes on deciding with the settings it started with, also when another chat's turn reads a change, and its log line names those. A session keeps its level and the skills that its `lean` requests keep, so a change to `platform_levels` or a new `pin` counts there from the next session. A `block` removes a skill from them from the next turn on, for the rest of the session, also once it is unblocked. Only the start of an ablation waits until Hermes loads the plugin again, see [Ablation](#ablation). Edit them with `hermes config edit`, or set one with `hermes config set plugins.entries.polymetis.settings.<key> <value>`. Hermes's Desktop app shows them as a form under Settings > Plugins, and so does its TUI, from the `config_schema` in `plugin.yaml`; newer Hermes versions also have `hermes plugins config polymetis`. For example:

```yaml
plugins:
  entries:
    polymetis:
      settings:
        apply: [tips]
        platform_levels:
          whatsapp: none
```

| Key | Default | Meaning |
|---|---|---|
| `apply` | `[]` | What Polymetis may change: `tips`, `local_tools`, or both. Empty means decide and log only, apart from an ablation. |
| `log` | `true` | Write the log, the live file and the last skill index per platform. With `false` Polymetis writes none of them, only `status.json`, so the first turn after a start, without a saved index, gets no tip. |
| `min_score` | `5` | The score a skill needs for a tip and for a `lean` session, from 0 to 1000. The default comes from the offline measurement in `evals/`. |
| `max_tips` | `2` | The most skills one tip names, a whole number from 0 to 5 |
| `pin` | `[]` | Skills that always rank first, and that a `lean` request for a local model keeps when the index has them |
| `block` | `[]` | Skills that are never ranked or tipped, nor kept in a `lean` request, also when `pin` names them |
| `platform_levels` | `{}` | A fixed level per gateway platform, such as `whatsapp: none` or `cli: full` |
| `local_tools` | `clarify`, `memory`, `read_file`, `search_files`, `terminal`, `web_search`, `write_file` | The tools a local model keeps at `lean` and `none` |
| `ablation.share` | `0` | The share of new sessions that run without skills, from 0 to 1. It starts when Hermes next loads the plugin, as after a restart of Hermes or the gateway. |
| `ablation.until` | none | The last day of the ablation, in quotes, such as `"2026-12-31"`: Hermes copies its config through JSON for every new session, and a date without quotes makes every new session fail. Without it the ablation runs until `share` is 0 again. |

A key with a dot is nested: `ablation.share` is `share` under `ablation`, as in `ablation: {share: 0.25, until: "2026-12-31"}`. A wrong value keeps its default, and Hermes's log names the key without the value. An ablation with a wrong value or key does not run. Hermes hands Polymetis only the keys it asks for, so a misspelled key, such as `min_scroe`, is ignored without a log line.

### Tips

With `apply: [tips]`, a turn whose best skill reaches `min_score` gets a hint such as

```
<skill-hint>Relevant skill: github. Load one with skill_view if you need it.</skill-hint>
```

The hint names at most `max_tips` skills, and only skills that score at least half of the best one. Polymetis returns it from Hermes's `pre_llm_call` hook. Hermes appends it to the user message of that turn, and later requests repeat it. The model decides whether to load the skill. A session at `none` gets no tips. A session whose requests carry no skill index, as with Hermes's `skills` toolset off or `hermes -t terminal`, can get one only on its first turn: until the session's first request, that turn is ranked against the last index seen on its platform; the next new session on its platform then gets none on its first turn. A turn whose message holds image parts when it starts, as in Hermes's `native` image mode, gets no tip, because on such a turn Hermes keeps the hint in the message the user sees. That holds also when Hermes then describes the image in text for a model without vision. In the default `auto` mode a model without vision gets a text description of the image instead, and that turn can get a tip as usual. Until a session's first request, its first turn is ranked against the last index seen on its platform, which can be out of date just after a change to the skills.

Whether tips help is still open. In a small live test with four free cloud models, tasks that a skill fits ran 15 times with a tip and 15 times without. With a tip the model loaded the tipped skill in 13 of the 15 runs, without one in 9, and the answers were not better. Skills for one field, such as `p5js`, the models mostly loaded without a tip too, because Hermes's prompt lists every skill. Process skills, such as `requesting-code-review`, they loaded only after a tip: Hermes's own prompt tells the model not to load general process skills for work it already knows how to do. Where a model followed such a tip, the turn used up to 8 times as many tokens, for at most a slightly better answer. A skill in `block` gets no tips, and is not ranked at all. An [ablation](#ablation) and the report measure it on your own sessions.

### Smaller requests for local models

With `apply: [local_tools]` and [`polytropos-router`](https://github.com/Lil-Clanky/polytropos) as the model provider, the router asks Polymetis for the request that a local model gets. Polymetis finds the session by the request's system prompt and user messages, as Hermes sent them in that turn, and returns one of four variants. Other requests, such as those of Hermes's background review, go to the model as they are. Only a router from the Polytropos releases after v0.2.1 asks; with an older one, `local_tools` does nothing and the log's `local` stays empty.

| Variant | Tools | Skill index |
|---|---|---|
| `full` | all of Hermes's tools | Hermes's own |
| `lean` | `local_tools` and `skill_view` | only the session's skills: the pins, and the skills tipped on the turn that set the level |
| `none` | `local_tools` | none, and no sentences that point at `skill_view` or name `skill_manage` |
| `bare` | none | none |

The variant starts at the session's level, or at `full` while the session has none. A `lean` session without skills of its own gets the same request as `none`. When a variant does not fit the local model's window by the router's own count, Polymetis takes the next one down, with `bare` as the last. Every variant except `full` also drops the tips from the user messages, and the sentences that name `skill_manage`, a tool it leaves out.

Only local models get these variants. More requests fit a local model this way, so more turns can run on one. The router's memory guard still checks every local call. The variants steer the model and restrict nothing: Hermes runs a call to any of its tools, also one that a variant left out. Without `polytropos-router` this feature does nothing.

### Ablation

An ablation measures whether skills help. While `ablation.share` is above 0 and `ablation.until` has not passed, that share of new sessions, picked by a hash of the session id, runs without skills. An `llm_request` middleware removes the skill index, the sentences that point at `skill_view` or name `skill_manage`, and the tools `skills_list`, `skill_view` and `skill_manage` from the requests of those sessions' turns. Hermes runs a call to any of its tools, also one that a request left out, so a `pre_tool_call` hook blocks the calls to those three tools in those turns. It reads the formats Hermes sends to chat completions, Anthropic, the Responses API and Bedrock; a request in another format keeps its skills. Hermes's `codex_app_server` mode sends no request through the middleware. The log marks these sessions with `arm: ablation` and the other new sessions with `arm: normal`, and the report compares both groups.

Only a session that starts while the ablation runs gets a group: a session is new when it has no history yet. One that Polymetis first sees on a later turn may have used its skills already, so it gets none. A subagent that `delegate_task` starts gets its parent's group while the ablation runs, if Polymetis knows the parent, and none otherwise. When Hermes compresses a conversation and gives it a new session id, Polymetis follows it through Hermes's `post_compaction` hook, so the session keeps its group, level and turn count, and logs its later turns under the new id. A session leaves its group, and has its skills from then on, when the ablation ends or when Polymetis loses track of it: after a restart of Hermes or the gateway, or when it is not among the last 256 sessions that Polymetis saw. Its later turns, like those of every session without a group, have `arm: null`. The report compares both groups up to that point.

While a plugin has an `llm_request` middleware, Hermes deep-copies every request several times, so Polymetis adds its middleware, and its `pre_tool_call` hook, only when Hermes loads it while an ablation is set. After setting `ablation.share`, restart Hermes or the gateway; until Hermes loads the plugin again, its log says that the ablation waits for a restart. When the ablation ends, by `until` or a `share` of 0, its sessions get their skills back from their next turn. The middleware stays until Hermes loads the plugin again, and with it the copying, so restart after an ablation too; while it stays, a new ablation starts at once. A reload of the plugins, as `hermes plugins disable` and `enable` cause in a running gateway, counts as a load. For the same reason `hermes plugins validate` warns that `pre_tool_call` is declared but not registered.

## Files

Polymetis writes only in the data folder that Hermes gives it in the profile, `<HERMES_HOME>/plugin-data/agent-plugin-polymetis-1717164d/`, and with `log` off only `status.json`. The report ends with the log's path. Every file has mode 0600 and holds no message text.

- `decisions.jsonl`: one line per turn, written when Hermes ends the turn with its `on_session_end` hook. Hermes ends some turns without that hook: after a request that failed for good, and every turn in its `codex_app_server` mode. Such a turn gets its line, with the time of its last request or tool call, when the session's next turn starts, when the `delegate_task` call of a subagent returns, or when Hermes closes the session with its `on_session_finalize` hook, as at `/new`. Hermes's gateway closes a chat that no client shows any more after `sessions.orphan_end_grace_s`, 5 minutes by default, as after a one-shot run. A gateway that stops before then, and a cron job, leave such a turn without a line, so the report counts fewer failed turns than there were. A turn that is still running when the gateway stops gets its line as `interrupted`, or as `failed` when its last request failed, as while Hermes waits to retry it. At 5 MB the log moves to `decisions.jsonl.1`, which replaces the older one.
- `index-<platform>.json`: the names, categories and descriptions of the skills in the last index that Hermes sent on that platform. With it, the first turn of a new session can be ranked before Hermes sends that session's first request, also after a restart.
- `status.json`: one entry per process that loaded Polymetis. Hermes loads it in the gateway, the TUI, a CLI chat, and in every `hermes` command. An entry holds the process id, Polymetis's version, when Hermes loaded it, whether an ablation runs in that process, the settings in effect and their problems, such as a wrong value or `local_tools` without requests to `polytropos-router`. It is written when Hermes loads the plugin, and at the start of a turn when one of these changed or the entry is 3.5 days old, also with `log` off. An unload, as when `hermes plugins disable` reloads the gateway's plugins, takes the entry out; a process that ends leaves its entry, for 7 days.
- `live.json`: one entry per process that ran a turn, written at the start of every turn while `log` is on: its last 10 decisions as their turns started, with the fields of a log line and no outcome yet, and the sessions it has open, with their level, group, skills and turn count. An entry stays for a day.

[docs/poly-panel.md](docs/poly-panel.md) gives the formats of these files for a panel, such as the Polytropos dashboard.

A line of `decisions.jsonl` has these fields.

| Field | Meaning |
|---|---|
| `time` | Unix time at the end of the turn |
| `session`, `chat` | 12 hex characters of a SHA-256 of Hermes's session id: `session` of the id the turn ran under, `chat` of the id the chat started with. A compression can give a chat a new id, and the report counts sessions by `chat`. |
| `turn` | The turn's number in the session, as Polymetis counted it |
| `turn_id` | 16 hex characters of a SHA-256 of Hermes's turn id, as UTF-8, or `null` without one. `polytropos-router` keeps the raw id in its trace, so a panel hashes that the same way to find the requests of a turn. |
| `platform`, `provider`, `model` | From Hermes's hooks |
| `answered_by` | The models that the provider reported as answering, at most 3 |
| `level`, `level_reason` | The session's level, `null` before it has one, and why: `match`, `no_match`, `no_index`, `upgrade`, `platform:<name>` or `ablation` |
| `arm` | The group of a session that started while an ablation ran, `normal` or `ablation`, until it leaves the group; otherwise `null` |
| `apply` | The features that were on as the turn started |
| `min_score`, `max_tips`, `pin` | The other settings that the turn's search and tip followed, as the turn started, so that a line can be explained after a change |
| `offered_skills`, `offered_tools` | How many skills the index held, and how many tools the request had after any middleware. For a request that Hermes passes on only in short form, it is Hermes's count of the agent's tools. |
| `candidates` | The 5 best skills with their scores |
| `tip`, `tip_given` | The skills a tip would name, and whether it was sent |
| `local`, `chosen` | The variant prepared for a local model, whether or not the router then sent the request there, and the skills a `lean` local request keeps |
| `used_skills`, `used_tools`, `tool_errors` | The skills from the index that the model loaded with `skill_view`, by name or by a path such as `category/name`, leaving out loads that failed; the tool calls per tool, where a name that does not look like a tool's counts as `other`; and how many calls failed, as Hermes judges it, so a command that exits with an error code counts. A call to a tool that Hermes does not have is not counted, because Hermes runs no hook for it |
| `api_calls`, `tokens_in`, `tokens_out` | The requests Hermes started in the turn, and the token counts the provider reported. A retry, fallback or compression within one request, by Hermes or the provider's library, is not counted. The requests of a subagent that `delegate_task` starts count in the subagent's own lines. |
| `duration_ms`, `outcome` | The turn's length, and `completed`, `failed`, `interrupted` or the name of Hermes's exit reason, such as `max_iterations_reached`, without the error text that some reasons carry. A turn whose last request failed is `failed`. A turn that Hermes ended without saying how is `unknown`, and one still in progress when Hermes closes the session, as when the gateway stops, is `interrupted`. |
| `correction`, `repeat` | Whether the message starts like a correction, with words such as "no", "actually", "that's wrong", "I meant", "nee" or "klopt niet", but not "no thanks" or "no worries", and whether it and the message before share at least 70% of their search words; a message with fewer than three, such as "merge my PR", counts as no repeat. The first turn of a chat that Hermes continues in a new process has no message before it. |

Polymetis keeps the text of the current and the previous message in memory only, for the search and these two fields. It makes no network calls. Hermes's background review, which looks back at a turn with the same session id, counts in no turn.

## Report

```sh
hermes polymetis report --days 30
```

The command is there while the plugin is enabled. The report reads the log and prints counts: session levels, turns per platform, how often the model loaded a matching skill with a tip and without one, the most loaded skills, the variants prepared for local models, outcomes, tool errors, corrections and repeats. It also makes proposals, and changes nothing itself:

- skills that no turn loaded, to leave out with Hermes's `skills.disabled`, once the log covers 14 days or more;
- an ablation week, as a `hermes config set` command, when no ablation ran in the last 90 days and either a model answered for the first time in the last 7 days, at least a day after the log began, or the log goes back 90 days or more;
- during and after an ablation, a comparison of both groups per turn: tool errors, corrections, repeats, failed turns and tokens. It counts only the sessions that started while the ablation ran, up to when they left their group, and leaves out turns without a request that Polymetis saw. Subagents that `delegate_task` started get lines of their own, because each of their turns is a whole task.

With `--json` it prints the same numbers and proposals as one JSON object, for scripts and panels, with the log's path under `log`; [docs/poly-panel.md](docs/poly-panel.md) lists the keys. When it cannot read the log, it prints `{"error": ..., "log": ...}` and exits with 1.

## Measurements

- `docs/spikes/2026-11-24-skill-exposure.md`: how two small Ollama models react to a skill index without tools, and where Ollama puts tool definitions in the prompt.
- `evals/README.md`: how often the search finds the right skill, in English and Dutch, over 44 to 185 skills.

## Development

The repository's root is the plugin, as Hermes installs it; `tests/conftest.py` loads it as the package `polymetis`. The tests use pytest and pyyaml:

```sh
python -m pytest -q
python evals/retrieval.py
```

## License

MIT, see [LICENSE](LICENSE).
