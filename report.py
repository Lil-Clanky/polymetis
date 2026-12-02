"""The report: counts from the decision log, and proposals. It reads and prints; it never changes a setting.

``summary`` gives the numbers as a dict in JSON types, for a panel and ``hermes polymetis report --json``;
``render`` prints that dict as the report's text.
"""

import datetime
import time
from collections import Counter, defaultdict

DAY = 86400.0
MIN_SPAN_DAYS = 14  # proposals to disable a skill need at least this much log
ABLATION_EVERY_DAYS = 90
NEW_MODEL_DAYS = 7
ARMS = ("normal", "ablation")


def _span_days(records) -> float:
    times = [r.get("time", 0) for r in records]
    return (max(times) - min(times)) / DAY if times else 0.0


def _share(part: int, whole: int) -> str:
    return f"{part} of {whole}" if whole else "0"


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _pairs(counts: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in counts.items())


def _tokens(r) -> int:
    return (r.get("tokens_in") or 0) + (r.get("tokens_out") or 0)


def _hits(rs) -> int:
    """The turns whose model loaded a skill that their tip named."""
    return sum(bool(set(r.get("tip") or []) & set(r.get("used_skills") or [])) for r in rs)


def _proposal(all_records, now: float) -> dict | None:
    """An ablation week, when none ran in the last 90 days and a model answered for the first time lately, or
    the log goes back that far."""
    recent = [r for r in all_records if now - r.get("time", 0) <= ABLATION_EVERY_DAYS * DAY]
    if any(r.get("arm") in ARMS for r in recent):  # one runs or ran, also with no chat in its arm yet
        return None
    first_seen: dict[str, float] = {}
    for r in sorted(all_records, key=lambda r: r.get("time", 0)):
        for model in r.get("answered_by") or []:
            first_seen.setdefault(model, r.get("time", 0))
    oldest = min((r.get("time", now) for r in all_records), default=now)
    new = sorted(m for m, t in first_seen.items() if now - t <= NEW_MODEL_DAYS * DAY and t - oldest > DAY)
    if not new and now - oldest < ABLATION_EVERY_DAYS * DAY:
        return None
    until = (datetime.date.fromtimestamp(now) + datetime.timedelta(days=6)).isoformat()  # its last day: a week
    # the date in quotes: Hermes copies its config through JSON for every new session, and a YAML date breaks that
    command = f"hermes config set plugins.entries.polymetis.settings.ablation '{{share: 0.25, until: \"{until}\"}}'"
    return {"new_models": new, "share": 0.25, "until": until, "command": command}


def _group(rs) -> dict:
    n = len(rs) or 1
    return {"sessions": len({r.get("chat") or r.get("session") for r in rs}), "turns": len(rs),
            "per_turn": {"tool_errors": sum(r.get("tool_errors") or 0 for r in rs) / n,
                         "corrections": sum(bool(r.get("correction")) for r in rs) / n,
                         "repeats": sum(bool(r.get("repeat")) for r in rs) / n,
                         "failed": sum(r.get("outcome") == "failed" for r in rs) / n,
                         "tokens": sum(_tokens(r) for r in rs) / n}}


def _tasks(rs) -> dict:
    n = len({r.get("chat") or r.get("session") for r in rs})
    return {"subagents": n, "tokens_each": sum(_tokens(r) for r in rs) / (n or 1)}


def _comparison(records) -> dict | None:
    if not any(r.get("arm") == "ablation" for r in records):
        return None
    # only sessions that started while the ablation ran, up to when they left their group; a turn without a
    # request that Polymetis saw shows nothing the ablation changed, and a subagent's turn is a whole task
    grouped = [r for r in records if r.get("arm") in ARMS]
    arms, subagents = defaultdict(list), defaultdict(list)
    for r in grouped:
        if r.get("api_calls"):
            (subagents if r.get("platform") == "subagent" else arms)[r["arm"]].append(r)
    return {"groups": {name: _group(arms[name]) for name in ARMS},
            "subagents": {name: _tasks(subagents[name]) for name in ARMS} if subagents else None,
            "left_out": sum(not r.get("api_calls") for r in grouped)}


def _unused(records, used: Counter, catalogs) -> dict | None:
    names = sorted({n for names in (catalogs or {}).values() for n in names})
    if not names:
        return None
    span = _span_days(records)
    return {"log_days": span, "needs_days": MIN_SPAN_DAYS,
            "skills": [n for n in names if n not in used] if span >= MIN_SPAN_DAYS else None}


def summary(all_records, *, days: int = 30, catalogs: dict[str, list[str]] | None = None,
            now: float | None = None) -> dict:
    """The report's numbers and proposals for the last ``days`` days, in JSON types. ``catalogs`` holds the skill
    names per platform, as ``hooks.catalogs()`` reads them, for the proposal of unused skills."""
    now = time.time() if now is None else now
    records = [r for r in all_records if now - r.get("time", 0) <= days * DAY]
    chats = {}
    for r in records:
        chats[r.get("chat") or r.get("session")] = r  # the last record of a chat holds its final level
    tipped = [r for r in records if r.get("tip")]
    sent = [r for r in tipped if r.get("tip_given")]
    quiet = [r for r in tipped if not r.get("tip_given")]  # with apply off, or in the ablation arm
    loaded = [r for r in records if r.get("used_skills")]
    used = Counter(name for r in records for name in r.get("used_skills") or [])
    local = Counter(r.get("local") for r in records if r.get("local"))
    return {
        "days": days, "sessions": len(chats), "turns": len(records),
        "levels": dict(sorted(Counter(r.get("level") or "undecided" for r in chats.values()).items())),
        "platforms": dict(Counter(r.get("platform") or "unknown" for r in records).most_common()),
        "tips": {"matched": len(tipped), "sent": len(sent), "loaded_with_tip": _hits(sent),
                 "not_sent": len(quiet), "loaded_without_tip": _hits(quiet)},
        "loaded": {"turns": len(loaded), "without_matching_tip": sum(
            not set(r.get("used_skills") or []) & set(r.get("tip") or []) for r in loaded)},
        "most_loaded": dict(used.most_common(10)),
        "local": dict(local.most_common()),
        "local_misses": sum(1 for r in records if r.get("local") and set(r.get("tip") or []) - set(r.get("chosen") or [])),
        "outcomes": dict(sorted(Counter(r.get("outcome") or "unknown" for r in records).items())),
        "tool_errors": sum(r.get("tool_errors") or 0 for r in records),
        "corrections": sum(bool(r.get("correction")) for r in records),
        "repeats": sum(bool(r.get("repeat")) for r in records),
        "unused": _unused(records, used, catalogs),
        "comparison": _comparison(records),
        "ablation_proposal": _proposal(all_records, now),
    }


def _comparison_lines(c: dict | None) -> list[str]:
    if c is None:
        return []
    lines = ["", "Ablation comparison (per turn unless noted):",
             f"  {'group':<10} {'sessions':>8} {'turns':>6} {'tool errors':>11} {'corrections':>11} "
             f"{'repeats':>7} {'failed':>6} {'tokens':>8}"]
    for name, g in c["groups"].items():
        p = g["per_turn"]
        lines.append(f"  {name:<10} {g['sessions']:>8} {g['turns']:>6} {p['tool_errors']:>11.2f} "
                     f"{p['corrections']:>11.2f} {p['repeats']:>7.2f} {p['failed']:>6.2f} {p['tokens']:>8.0f}")
    if c["subagents"]:
        lines.append("  Subagents that delegate_task started, apart from the turns above:")
        for name, t in c["subagents"].items():
            lines.append(f"  {name:<10} {t['subagents']:>8} subagents, {t['tokens_each']:.0f} tokens each")
    if c["left_out"]:
        lines.append(f"  Left out: {_n(c['left_out'], 'turn')} without a request that Polymetis saw.")
    lines.append("  Few sessions give noisy numbers; compare again after a full week.")
    return lines


def _proposal_lines(p: dict | None) -> list[str]:
    if p is None:
        return []
    why = (f"new model(s) since {NEW_MODEL_DAYS} days: {', '.join(p['new_models'])}" if p["new_models"]
           else f"no ablation in the last {ABLATION_EVERY_DAYS} days")
    return ["", f"Proposal: run an ablation week ({why}). A quarter of new sessions then runs without skills,",
            "and this report compares both groups. Set it with this command, then restart Hermes or the gateway:",
            "  " + p["command"]]


def as_text(s: dict) -> str:
    """A ``summary`` as the report's text."""
    days = s["days"]
    if not s["turns"]:
        return (f"Polymetis logged no turns in the last {days} days. It writes one line per turn while the "
                "setting `log` is on and the plugin is enabled.")
    tips, loaded, unused = s["tips"], s["loaded"], s["unused"]
    out = [f"Polymetis report, last {days} days: {_n(s['sessions'], 'session')}, {_n(s['turns'], 'turn')}.",
           "Session levels: " + _pairs(s["levels"]) + ".",
           "Turns per platform: " + _pairs(s["platforms"]) + ".",
           f"Tips: a skill matched in {_n(tips['matched'], 'turn')}, and {tips['sent']} of these got a tip. The model "
           f"loaded a matching skill in {_share(tips['loaded_with_tip'], tips['sent'])} turns with a tip, and in "
           f"{_share(tips['loaded_without_tip'], tips['not_sent'])} turns without one.",
           f"Skills loaded: in {_n(loaded['turns'], 'turn')}, {loaded['without_matching_tip']} of them without a "
           "matching tip."]
    if s["most_loaded"]:
        out.append("Most loaded skills: " + _pairs(s["most_loaded"]) + ".")
    if s["local"]:
        out.append("Requests prepared for a local model, sent there or not: " + _pairs(s["local"])
                   + f". Turns whose best skill was not in the local set: {s['local_misses']}.")
    out.append("Outcomes: " + _pairs(s["outcomes"]) + f". Tool errors: {s['tool_errors']}. Messages that read as a "
               f"correction: {s['corrections']}, as a repeat: {s['repeats']}.")
    if unused and unused["skills"] is None:
        out.append(f"Unused skills: the log covers {unused['log_days']:.0f} days; this needs "
                   f"{unused['needs_days']} days or more.")
    elif unused and unused["skills"]:
        names = unused["skills"]
        out += ["", f"Proposal: {_n(len(names), 'skill')} {'was' if len(names) == 1 else 'were'} not loaded in the "
                f"last {days} days. Hermes lists every enabled skill in each prompt. To leave one out, add it to "
                "`skills.disabled` in config.yaml:", "  " + ", ".join(names)]
    return "\n".join(out + _comparison_lines(s["comparison"]) + _proposal_lines(s["ablation_proposal"]))


def render(all_records, *, days: int = 30, catalogs: dict[str, list[str]] | None = None,
           now: float | None = None) -> str:
    return as_text(summary(all_records, days=days, catalogs=catalogs, now=now))
