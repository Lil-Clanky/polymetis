# Polymetis for a panel

What a panel, such as the Polytropos dashboard, can read from Polymetis and import from it, and what it can count on. Polymetis keeps working without any panel. Every file named here holds names, scores, counts and hashes only, never message text.

The tests pin what this page promises: `test_the_functions_a_panel_may_import_keep_their_parameters` for the functions, and the tests under "status.json and live.json" for the files. A change to either is a change of this contract.

## Where

Hermes gives Polymetis one data folder per profile:

```
<HERMES_HOME>/plugin-data/agent-plugin-polymetis-1717164d/
  decisions.jsonl      the log, one line per turn; decisions.jsonl.1 is the older part after 5 MB
  index-<platform>.json  the last skill index seen per platform
  status.json          one entry per process that loaded Polymetis
  live.json            one entry per process that ran a turn
```

`<HERMES_HOME>` is the profile's home, `~/.hermes` by default. Every file has mode 0600. Polymetis writes each JSON file whole, through a temporary file and a rename, so a reader gets the old file or the new one. On Windows that rename fails while a reader has the file open; Polymetis then writes it again later, so read quickly and close the file.

With the setting `log` off, Polymetis writes only `status.json`.

## Importing Polymetis's code

Polymetis uses the standard library only. A panel in another process, such as Hermes's dashboard, can import it from the plugin's folder, `<HERMES_HOME>/plugins/polymetis/` for an install with `hermes plugins install`:

```python
import hashlib, importlib, importlib.util, sys

def import_polymetis(root, *names):
    """Polymetis's modules `names` from its plugin folder `root`, imported afresh under a package name of that
    folder's own."""
    package = "polymetis_panel_" + hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    for key in [k for k in sys.modules if k == package or k.startswith(package + ".")]:
        del sys.modules[key]  # an earlier import from this folder, which holds the code from before an update
    spec = importlib.util.spec_from_file_location(package, root / "__init__.py",
                                                  submodule_search_locations=[str(root)])
    sys.modules[package] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules[package])
    return [importlib.import_module(f"{package}.{name}") for name in names]

decide, report = import_polymetis(hermes_home / "plugins" / "polymetis", "decide", "report")
```

Import once per profile, and again after an update of the plugin, such as `hermes plugins update polymetis`. Python keeps the modules it imported: without a fresh import a panel runs the code from before the update. Each plugin folder gets a package name of its own, so two profiles never share a module. `test_the_import_recipe_gives_each_plugin_folder_its_own_code` runs this recipe as written.

An import registers no hooks and writes nothing; only `register()`, which Hermes calls, does that. In a process where Hermes loaded the plugin, it is `sys.modules["hermes_plugins.polymetis"]`, or with a suffix `__home_<12 hex>` for a second profile in the same process.

Detect a feature by its presence, as the Polytropos pack can pin an older Polymetis: `hasattr(decide, "explain")`, `hasattr(report, "summary")`, and a file's `format`.

### Stable functions

| Function | Returns |
|---|---|
| `search.rank(query, skills, *, pin=(), block=frozenset(), limit=10)` | The best skills for `query` as `[(name, score), ...]`, pinned skills in the index first, then by score; scores rounded to 2 decimals, 0 left out unless pinned. `skills` is a sequence of `catalog.Skill`. |
| `search.scale(count)` | The score scale of an index of `count` skills, below. |
| `decide.tip(settings, candidates)` | The names a tip would give for `rank`'s result: at most `max_tips`, each at least `min_score` and at least half of the best score. |
| `decide.session_level(settings, *, platform, top)` | `(level, reason)` for a new session whose best score is `top`. |
| `decide.explain(message, skills, settings=None, *, platform="")` | Why a message gets its level and tip, below. |
| `decide.session_key(session_id)` | The `session` and `chat` of a log line: the first 12 hex characters of the SHA-256 of the id's UTF-8 bytes. |
| `decide.turn_key(turn_id)` | The `turn_id` of a log line: the first 16 hex characters of the SHA-256 of the id's UTF-8 bytes, or `None` for an empty id. |
| `config.parse_settings(get)` | `(Settings, problems)`, reading every key through `get(key, default)` as Hermes's `ctx.get_config` does, with a dotted key such as `ablation.share`. |
| `config.parse_mapping(values)` | The same over the mapping under `plugins.entries.polymetis.settings` in `config.yaml`, plus a problem `"<key>: not a Polymetis setting"` for each key Polymetis does not read, such as a misspelled `min_scroe`. |
| `config.Settings`, `Settings.to_mapping()`, `config.KEYS` | The settings, as a frozen dataclass and as the mapping `config.yaml` holds; the top-level keys. |
| `catalog.parse_index(system_text)` | The skills of Hermes's index in a system prompt as `[Skill]`, or `None` without an index. |
| `catalog.Skill(name, description="", category="")` | One skill, as an `index-<platform>.json` row holds it. |
| `log.read(path)` | Every line of `decisions.jsonl.1` and `decisions.jsonl`, oldest first, leaving out lines that do not parse or have fields of other types. Raises `OSError` when the log exists but cannot be read. |
| `report.summary(all_records, *, days=30, catalogs=None, now=None)` | The report's numbers, below. |
| `report.as_text(s)` | The text that `hermes polymetis report` prints, for a summary `s`. |

A problem is a string `"<key>: <message>"`. It names the key and never quotes the value, which may hold a secret. A problem whose key starts with `ablation`, except the one about quotes, keeps the ablation from running.

### Checking settings before they are saved

`config.parse_mapping(draft)` gives Polymetis's own verdict on a draft of the settings, so a panel needs no validator of its own. A YAML date without quotes in `ablation.until` gives the problem `ablation.until: put the date in quotes, ...`: Hermes copies its config through JSON for every new session, and such a date makes every new session fail. Write the date as a string.

## The score scale

`search.scale(count)` returns, for an index of `count` skills:

```json
{"skills": 44, "rare_name_word": 4.68, "rare_description_word": 3.4, "common_word": 0.69}
```

A skill's score is the sum over the message's distinct search words of what each adds. For a skill of the index's average length, a word that only this skill has adds `rare_name_word` when it is in the skill's name, which counts double, and `rare_description_word` when it is once in its description; a word that half of the skills have adds `common_word`. A longer skill gets a little less per word, a shorter one a little more. With 44 skills a rare name word adds 4.68, with 185 skills 6.63, so the default `min_score` of 5 needs about two matching words in a small index and one rare name word in a big one.

## decide.explain

`decide.explain(message, skills, settings=None, *, platform="")` decides as Polymetis does on the first turn of a new session with this index, and writes and logs nothing. `skills` holds `catalog.Skill` objects or the rows of an `index-<platform>.json` file. `settings` is a `config.Settings`, such as the first value of `config.parse_mapping(draft)`; `None` means the defaults. `platform` is Hermes's platform name, in lower case, such as `telegram`. It returns, in JSON types:

```json
{
  "skills": [
    {"name": "github-pr-workflow", "score": 5.51, "pinned": false, "why": "tip"},
    {"name": "github-issues", "score": 1.45, "pinned": false, "why": "below_half_of_best"}
  ],
  "level": "lean",
  "level_reason": "match",
  "level_why": "The best skill scores 5.51, at least min_score 1, so the session is lean.",
  "tip": ["github-pr-workflow"],
  "tip_given": true,
  "min_score": 1.0,
  "max_tips": 1,
  "scale": {"skills": 5, "rare_name_word": 1.91, "rare_description_word": 1.39, "common_word": 0.69}
}
```

- `skills`: `search.rank`'s result, at most 10 and every pin in the index. A blocked skill is not ranked.
- `why`: `tip` when the tip names it; otherwise `level_none` when the level is `none`, which gives no tips; `below_min_score`; `below_half_of_best`; or `over_max_tips` when `max_tips` skills came before it.
- `level` and `level_reason`: `lean` with `match`, `none` with `no_match`, or the level of `platform_levels` with `platform:<name>`. `level_why` says the same in a sentence.
- `tip_given`: whether the tip would be sent, which needs `tips` in `apply`.

What `explain` does not know: a later turn keeps its session's level; a session in an ablation's `ablation` group gets `none`; a turn whose message holds image parts gets no tip; a session without a skill index in its own requests gets `none` with `no_index`. A message that Hermes's gateway wrote, such as the notice of a finished background process, is not ranked.

## report.summary and `hermes polymetis report --json`

`report.summary(log.read(path), days=30, catalogs=None)` returns the report's numbers for the last `days` days. `catalogs` maps a platform to a list of its skill names, as `hermes polymetis report` builds it: `[row["name"] for row in rows]` for the rows of each `index-<platform>.json`, never the rows themselves. With it, `unused` names the skills no turn loaded. `hermes polymetis report --json [--days N]` prints the same object with the log's path under `log`. When it cannot read the log it prints `{"error": "Polymetis cannot read its log (<error type>)", "log": "<path>"}` and exits with 1.

Prefer the import: every `hermes` command loads all of Hermes's plugins, and Polymetis writes its entry to `status.json` at each load. Do not run `hermes` commands in a loop.

| Key | Value |
|---|---|
| `days`, `sessions`, `turns` | The window, and the chats and turns in it. A chat counts once, also across a compression. |
| `levels` | Chats per level from their last line, `undecided` for none, sorted by name |
| `platforms` | Turns per platform, `unknown` for none, most first |
| `tips` | `matched`: turns with a tip; `sent`: of these, with the tip sent; `loaded_with_tip`: of those, turns whose model loaded a tipped skill; `not_sent` and `loaded_without_tip`: the same for tips not sent, with `apply` off or in the ablation group |
| `loaded` | `turns`: turns that loaded a skill; `without_matching_tip`: of these, those that loaded none their tip named |
| `most_loaded` | The 10 skills loaded most, with their counts |
| `local`, `local_misses` | Turns per variant prepared for a local model; of these, turns whose tip named a skill that the local request did not keep |
| `outcomes` | Turns per outcome, `unknown` for none, sorted by name |
| `tool_errors`, `corrections`, `repeats` | Sums over the turns |
| `unused` | `null` without skill names in `catalogs`; else `{"log_days", "needs_days": 14, "skills"}`, where `skills` is `null` while the log covers fewer than `needs_days` days, else the names no turn loaded |
| `comparison` | `null` without an ablation in the window; else `{"groups": {"normal": G, "ablation": G}, "subagents": null or {"normal": S, "ablation": S}, "left_out"}`, where G is `{"sessions", "turns", "per_turn": {"tool_errors", "corrections", "repeats", "failed", "tokens"}}`, S is `{"subagents", "tokens_each"}`, and `left_out` counts the turns without a request Polymetis saw |
| `ablation_proposal` | `null`, or `{"new_models", "share": 0.25, "until", "command"}`: an ablation week, with the `hermes config set` command that starts it; `new_models` is empty when the reason is 90 days without one |

## status.json

```json
{
  "format": 1,
  "processes": [
    {
      "pid": 4242,
      "ppid": 4100,
      "version": "0.1.0",
      "loaded_at": 1764680000.125,
      "updated_at": 1764680312.5,
      "serving": true,
      "ablation_ready": false,
      "ablation": "off",
      "settings": {"apply": ["tips"], "log": true, "min_score": 5.0, "max_tips": 2, "pin": [], "block": [],
                   "platform_levels": {}, "local_tools": ["clarify", "memory", "read_file", "search_files",
                   "terminal", "web_search", "write_file"], "ablation": {"share": 0.0, "until": null}},
      "problems": [{"key": "min_score", "message": "expected a number from 0 to 1000"}]
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `pid`, `ppid` | The process that loaded Polymetis, and its parent |
| `version` | Polymetis's version, from the `plugin.yaml` of the code that runs. A newer version on disk means the process has not loaded the update yet. |
| `loaded_at` | Unix time when Hermes last loaded the plugin in this process |
| `updated_at` | Unix time when this process last wrote its entry: when it changed, and at a turn's start once it is 3.5 days old. It is no heartbeat: a process that starts no turn writes nothing. |
| `serving` | Whether the process has started a turn since the load. A `hermes` command never does. |
| `ablation_ready` | Whether the load added what an ablation needs: an `llm_request` middleware, while which Hermes copies every request, and a `pre_tool_call` hook |
| `ablation` | `off`: no ablation set, or one with a problem. `waiting`: set, but the process loaded the plugin before; it starts at the next load. `running`: it runs in this process. `ended`: its day `until` has passed. With `ended` or `off` and `ablation_ready` true, the middleware stays until the next load, so a restart ends the copying. |
| `settings` | The settings in effect in this process, as `Settings.to_mapping()`: a wrong value shows its default |
| `problems` | `{"key", "message"}` per problem of the settings, as `config.parse_settings` names them, never with the value; and `local_tools` when `local_tools` is on and none of the process's requests went to the provider `polytropos-router` |

Polymetis writes its entry when Hermes loads the plugin, and at the start of a turn when anything in it changed or it is 3.5 days old, also with `log` off. When Hermes unloads the plugin, as `hermes plugins disable` does in a running gateway, the entry goes. A process that ends leaves its entry: Hermes ends its processes past `atexit`. Entries of other processes stay for 7 days after their last write; at most 32 stay, those with `serving` first, then the newest.

Which entry is the gateway's: take the entry whose `pid` is the pid of the gateway that serves the profile, as Hermes reports it (`gateway.pid` or `gateway_state.json` in the profile's home, or the multiplexer's process for a served profile), or whose `ppid` is, when `plugins.isolation` runs plugins in a host process. Without a match, that gateway has not loaded this Polymetis: it is disabled there, it was enabled while no gateway answered, or the gateway runs a Polymetis from before `status.json`. Or its entry dropped out, and comes back at the gateway's next turn: two processes wrote at the same moment; the gateway started no turn for 7 days; or 32 processes that loaded the plugin after the gateway, such as `hermes` commands, wrote the file before the gateway's first turn. Do not test a pid with `os.kill(pid, 0)`: on Windows that ends the process.

## live.json

```json
{
  "format": 1,
  "processes": [
    {
      "pid": 4242,
      "updated_at": 1764680312.5,
      "decisions": [{"time": 1764680312.49, "session": "3f2a9c01b7de", "chat": "3f2a9c01b7de", "turn": 3,
                     "turn_id": "9b1c0e5f2a7d4c11", "platform": "telegram", "level": "lean", "outcome": null,
                     "tip": ["github-pr-workflow"], "tip_given": true, "...": "the other fields of a log line"}],
      "sessions": [{"session": "3f2a9c01b7de", "chat": "3f2a9c01b7de", "platform": "telegram", "model": "m",
                    "level": "lean", "level_reason": "match", "arm": null, "chosen": ["github-pr-workflow"],
                    "turns": 3, "busy": true}]
    }
  ]
}
```

The process that runs a turn writes its entry at the turn's start, while `log` is on; nothing is written at a turn's end.

- `decisions`: the process's last 10 decisions, newest first, each with the fields of a log line as the turn starts. `outcome` is `null`, `time` is the start, and what the turn has not done yet is empty or 0: `answered_by`, `used_skills`, `used_tools`, `tool_errors`, `api_calls`, `tokens_in` and `tokens_out`; `local`, `offered_skills` and `offered_tools` are `null`. `provider` is the one of the session's previous request. On the first turn of a platform without a saved index, `level` is `null` until the turn's first request; the log line then has the level.
- `sessions`: the sessions the process has open, newest first, at most 64, without those Hermes closed, as at `/new`. `busy` says whether a turn was in progress at the write; `arm` is the ablation group; `chosen` holds the skills a `lean` local request keeps.

Join a decision to its log line on `turn_id` when it is not `null`, else on `chat` and `turn`. Not on `session`: a compression during the turn moves the session to a new id, and its line has the new one, while `chat` stays. A line holds the settings its turn started with, as its decision does. Once the log has the line, the turn has ended: show the line. An entry stays for a day after its last write, and goes when Hermes unloads the plugin. Show `live.json` only for a process whose entry in `status.json` has `log` on.

## The log

`decisions.jsonl` has one JSON object per line; the README's table under Files names the fields. A panel joins a line to `polytropos-router`'s trace, which keeps the raw ids, by hashing them: `session` is `decide.session_key(trace_session_id)`, `turn_id` is `decide.turn_key(trace_turn_id)`. Lines written before Polymetis logged them lack `turn_id`, `min_score`, `max_tips` and `pin`.

## What a panel writes

Polymetis reads its settings from `plugins.entries.polymetis.settings` in the profile's `config.yaml` at the start of every turn and never writes them. A panel writes them as Hermes's own settings form does, and `config.parse_mapping` checks them first. When each change counts, and how the modes map to `apply` and `ablation`, is in the README under [Modes](../README.md#modes) and [Settings](../README.md#settings). In short:

- `apply`, `log`, `max_tips`, `block` and `local_tools`: from the next turn;
- `min_score`: tips from the next turn, the level of a session from the next session;
- `pin`: the ranking and tips from the next turn, the skills a session keeps for local requests from the next session;
- `platform_levels`: from the next session;
- `ablation`: from the next load of the plugin in each process, then for new sessions; `status.json` shows `waiting` until then. Its end, by `until` or a share of 0, counts from the next turn;
- on and off: through Hermes, as `hermes plugins enable` and `disable` or the dashboard's plugin API. An enable loads Polymetis in the running gateway at once. A disable from the command line unloads it there at once; a disable through the dashboard only changes `config.yaml` and answers `restart_required`, and the gateway keeps Polymetis until it restarts.
