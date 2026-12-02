"""The Hermes hooks: follow each turn, decide, log, and apply what ``apply`` allows.

Every hook catches its own errors: a failing Polymetis must never stop a turn.
"""

import copy
import dataclasses
import functools
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import decide, files, log, shape
from .catalog import Skill, parse_index, text_of
from .config import LEVELS, Settings, parse_settings
from .search import rank
from .sessions import Session, Store, Turn

logger = logging.getLogger("hermes_plugins.polymetis")
STORE = Store()
FOLDER = "agent-plugin-polymetis-1717164d"  # the name Hermes gives this plugin's data folder
STATUS, LIVE = "status.json", "live.json"
KEEP_STATUS, KEEP_LIVE = 7 * 86400, 86400  # how long an entry of a process that stopped writing stays
MAX_LIVE_SESSIONS = 64
ROUTER = "polytropos-router"  # the provider that Hermes names for the requests polytropos-router takes


def _version() -> str | None:
    try:
        text = Path(__file__).with_name("plugin.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", text, re.M)
    return found.group(1) if found else None


VERSION = _version()  # from plugin.yaml, as Hermes shows it


def _default_data_dir() -> Path:
    """The folder where Hermes puts this plugin's data, for a Hermes whose plugins have no ``ctx.state``."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:  # outside Hermes
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "plugin-data" / FOLDER
    return Path(get_hermes_home()) / "plugin-data" / FOLDER


_get_config: Callable[[str, Any], Any] = lambda key, default=None: default  # noqa: E731
_data_dir: Callable[[], Path] = _default_data_dir
_settings = Settings()
_problems: list[str] = []  # those of the last settings read
ablation_ready = False  # register() sets it when it added the llm_request middleware that an ablation needs
loaded_at: float | None = None  # when register() last ran in this process
_files_lock = threading.Lock()
_saved: dict[Path, tuple] = {}  # the index last written to each file
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_REASON = re.compile(r"[a-z][a-z0-9_]*(?=\(|$)")  # Hermes's exit reasons are names; some add error text in brackets


def configure(get_config: Callable[[str, Any], Any], data_dir: Callable[[], Path] | None = None) -> None:
    global _get_config, _data_dir
    _get_config = get_config
    if data_dir is not None:
        _data_dir = data_dir


def settings() -> Settings:
    return _settings


def log_path() -> Path:
    return _data_dir() / log.NAME


def _refresh_settings() -> Settings:
    global _settings, _problems
    _settings, _problems = parse_settings(_get_config)
    for problem in _problems:
        _warn_once(problem)
    return _settings


@functools.lru_cache(maxsize=64)
def _warn_once(message: str) -> None:
    logger.warning("polymetis: %s", message)


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # never the message: it may quote request content
            _warn_once(f"{fn.__name__} failed: {type(e).__name__}")
            return None
    return wrapper


def _catalog_file(platform: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in platform or "default")[:64]
    return _data_dir() / f"index-{safe}.json"


def _catalog(session: Session) -> tuple | None:
    """The session's own index, else the last one seen on its platform, also by an earlier process, so
    that the first turn of a session can get a tip before Hermes sent its first request."""
    if session.catalog is not None:
        return session.catalog
    if session.platform not in STORE.catalogs:
        try:
            rows = json.loads(_catalog_file(session.platform).read_text(encoding="utf-8"))
            STORE.catalogs[session.platform] = tuple(Skill(**row) for row in rows)
        except (OSError, ValueError, TypeError):
            return None
    # empty: the platform's last request had no index; the session's own request decides then
    return STORE.catalogs.get(session.platform) or None


def _save_catalog(platform: str, skills: tuple) -> None:
    with STORE.lock:
        STORE.catalogs[platform] = skills
    if not _settings.log:  # the same switch as the log: with it off, Polymetis writes only status.json
        return
    path = _catalog_file(platform)
    with _files_lock:  # the sessions of one platform can send their index at the same time
        if _saved.get(path) == skills:
            return
        files.write_json(path, [dataclasses.asdict(s) for s in skills])
        _saved[path] = skills


def _ablation_state(s: Settings) -> str:
    if s.ablation_share <= 0:
        return "off"
    if not s.ablation_active():
        return "ended"
    return "running" if ablation_ready else "waiting"  # it starts when Hermes loads the plugin again


def _status_entry() -> dict:
    s, problems = _settings, list(_problems)
    sessions = STORE.sessions()
    providers = {session.provider for session in sessions if session.provider}
    if "local_tools" in s.apply and providers and ROUTER not in providers:
        problems.append(f"local_tools: no request of this process went to {ROUTER}, so no local model gets a "
                        "smaller request")
    # ppid: with plugins.isolation set, Hermes runs plugins in a host process that the gateway started
    return {"pid": os.getpid(), "ppid": os.getppid(), "version": VERSION, "loaded_at": loaded_at,
            "updated_at": round(time.time(), 3), "serving": bool(sessions), "ablation_ready": ablation_ready,
            "ablation": _ablation_state(s), "settings": s.to_mapping(),
            "problems": [{"key": key, "message": message} for key, _, message in (p.partition(": ") for p in problems)]}


@_safe
def _publish_status() -> None:
    """status.json: what this process loaded and the settings it runs with, also while ``log`` is off."""
    with _files_lock:  # a later state is written last
        with STORE.lock:
            entry = _status_entry()
        files.put(_data_dir() / STATUS, entry, keep=KEEP_STATUS)


def _live_session(session: Session) -> dict:
    return {"session": session.key, "chat": session.chat or session.key, "platform": session.platform,
            "model": session.model, "level": session.level, "level_reason": session.level_reason, "arm": session.arm,
            "chosen": list(session.chosen), "turns": session.turns, "busy": session.current is not None}


@_safe
def _publish_live() -> None:
    """live.json: this process's newest decisions as their turns started, and its open sessions; names, scores and
    counts only, as in the log."""
    if not _settings.log:
        return
    with _files_lock:  # a later state is written last
        with STORE.lock:
            entry = {"pid": os.getpid(), "updated_at": round(time.time(), 3), "decisions": list(reversed(STORE.decided)),
                     "sessions": [_live_session(s) for s in STORE.sessions() if not s.closed][:MAX_LIVE_SESSIONS]}
        files.put(_data_dir() / LIVE, entry, keep=KEEP_LIVE)


@_safe
def loaded() -> None:
    """register() calls this last, so that status.json shows this process with what register() added."""
    global loaded_at
    loaded_at = round(time.time(), 3)
    _publish_status()


@_safe
def unloaded() -> None:
    """Hermes unloads the plugin, as when ``hermes plugins disable`` reloads the gateway's plugins: this process
    leaves status.json and live.json. A process that ends keeps its entries, as Hermes ends its processes past
    ``atexit``."""
    with _files_lock:
        for name in (STATUS, LIVE):
            files.drop(_data_dir() / name, os.getpid())


def _turn(session: Session | None, turn_id: Any) -> Turn | None:
    """The session's turn in progress when a hook belongs to it. Hermes's background review shares the
    session id but runs turns of its own, after the user's turn and sometimes alongside the next one."""
    turn = session.current if session else None
    if turn is None or (turn_id and turn.turn_id and turn_id != turn.turn_id):
        return None
    return turn


def _count(items: list) -> int:
    """How many tools a list in Hermes's hook payload holds. Bedrock ends its tools with a ``cachePoint``.
    For a large request Hermes keeps the first 50 items of a list and adds ``{"_truncated_items": n}`` for
    the rest, so a cachePoint among those counts as a tool."""
    last = items[-1] if items else None
    left_out = last.get("_truncated_items") if isinstance(last, dict) and len(last) == 1 else None
    if isinstance(left_out, int):
        items = items[:-1]
    else:
        left_out = 0
    return left_out + sum(not (isinstance(t, dict) and "cachePoint" in t) for t in items)


def _no_skill_tools(tools: Any, tool_count: Any) -> bool:
    """Whether a request surely offers none of Hermes's skill tools, without which Hermes adds no index: the agent
    has no tools, or the request has a whole tool list whose names Polymetis can all read. Hermes ends a list that
    it cut short with ``{"_truncated_items": n}``, and Bedrock's list ends with a ``cachePoint``."""
    if tool_count == 0:  # Hermes's count of the agent's tools; it then sends no tool list at all
        return True
    if not isinstance(tools, list) or (tools and isinstance(tools[-1], dict) and "_truncated_items" in tools[-1]):
        return False
    names = [shape.tool_name(t) for t in tools if not (isinstance(t, dict) and "cachePoint" in t)]
    return bool(names) and all(names) and shape.SKILL_TOOLS.isdisjoint(names)


def _search(s: Settings, session: Session, turn: Turn) -> None:
    catalog = _catalog(session)
    if catalog is None:
        return
    turn.candidates = rank(session.text, catalog, pin=s.pin, block=s.block)
    top = max((score for _, score in turn.candidates), default=float("-inf"))  # no match stays below min_score 0
    names = {skill.name for skill in catalog}
    if session.level is None:
        session.level, session.level_reason = decide.session_level(s, platform=session.platform, top=top)
        session.chosen = decide.chosen_for_session(s, turn.candidates, names) if session.level != "none" else ()
    elif session.level == "none" and session.level_reason == "no_match" and not session.upgraded \
            and top >= s.min_score:
        session.level, session.level_reason, session.upgraded = "lean", "upgrade", True
        session.chosen = decide.chosen_for_session(s, turn.candidates, names)
    turn.tip = decide.tip(s, turn.candidates) if session.level != "none" else []


@_safe
def on_pre_llm_call(session_id: str = "", turn_id: str = "", user_message: Any = None, platform: str = "",
                    model: str = "", is_first_turn: Any = None, parent_session_id: Any = "",
                    conversation_history: Any = None, **kwargs) -> dict | None:
    if not session_id:
        return None
    s = _refresh_settings()
    if s.ablation_active() and not ablation_ready:
        _warn_once("ablation: restart Hermes to start it, the plugin adds what it needs when Hermes loads it")
    out = stale = None
    # a chat with history that this process has not seen yet, as after a restart or with the CLI's --continue
    earlier = log.last(log_path(), decide.session_key(session_id)) \
        if is_first_turn is False and s.log and STORE.get(session_id) is None else None
    with STORE.lock:
        session = STORE.get(session_id)
        if session is not None and session.current is not None:  # Hermes ended that turn without on_session_end
            turn = session.current
            stale = _finish(session, turn, "failed" if turn.failed else "unknown", end=turn.seen)
        if session is None:
            if parent_session_id:  # a subagent that delegate_task started: its parent's group, if Polymetis knows it
                parent = STORE.get(parent_session_id)
                arm = parent.arm if parent is not None and s.ablation_active() else None
            else:  # only a new chat gets a group: one that Polymetis first sees later may have used its skills
                arm = decide.arm(s, session_id) if ablation_ready and is_first_turn else None
            session = STORE.add(session_id, Session(key=decide.session_key(session_id), platform=platform or "",
                                                    model=model or "", arm=arm))
            if session.arm == "ablation":  # known before any index: the middleware removes it
                session.level, session.level_reason = "none", "ablation"
            elif earlier is not None:
                _carry_on(session, earlier)
        elif session.arm and not s.ablation_active():  # it ended for both groups, and the skills come back
            if session.arm == "ablation":
                session.level, session.level_reason = None, ""
            session.arm = None
        text = text_of(user_message)
        if decide.is_internal(text):  # no user wrote it: nothing to rank, and no correction or repeat
            text = ""
        session.chosen = tuple(n for n in session.chosen if n not in s.block)  # a block counts from the next turn
        session.turns += 1
        session.text, session.closed = text, False
        session.current = turn = Turn(turn_id=turn_id or "", number=session.turns, settings=s)
        turn.correction = session.turns > 1 and decide.is_correction(text)
        turn.repeat = decide.is_repeat(session.last_text, text)
        _search(s, session, turn)
        # a message with parts, such as an image, would keep the hint in what the user sees; Hermes passes the
        # typed text as user_message, and the message itself as the last one of the history
        message = conversation_history[-1] if isinstance(conversation_history, list) and conversation_history else {}
        parts = message.get("content") if isinstance(message, dict) and message.get("role") == "user" else None
        if "tips" in s.apply and turn.tip and session.arm != "ablation" and isinstance(user_message, str) \
                and not isinstance(parts, list):
            turn.tip_given = True
            out = {"context": decide.hint(turn.tip)}
        if s.log:  # for live.json, as the turn starts; a copy, as the turn's lists grow
            STORE.decided.append(copy.deepcopy(_record(session, turn, None)))
    if stale is not None and s.log:
        log.write(log_path(), stale)
    _publish_status()
    _publish_live()
    return out


@_safe
def on_pre_api_request(session_id: str = "", turn_id: str = "", platform: str = "", model: str = "",
                       provider: str = "", system_prompt: Any = None, request_messages: Any = None,
                       request: Any = None, tool_count: Any = None, api_call_count: Any = None, **kwargs) -> None:
    session = STORE.get(session_id) if session_id else None
    turn = _turn(session, turn_id)
    if turn is None:  # between turns, or a request of the background review
        return
    # Polymetis removed the index from the ablation arm's requests itself, so what is left there is no index, even
    # an example in a context file. Any other request without an index means a session without skills, as with
    # Hermes's skills toolset off.
    known = session.arm != "ablation"
    found = parse_index(text_of(system_prompt)) if known else None
    body = request.get("body") if isinstance(request, dict) else None
    body = body if isinstance(body, dict) else {}
    config = body.get("toolConfig")
    tools = config.get("tools") if isinstance(config, dict) else body.get("tools")  # Bedrock's, or the others'
    if found is not None and _no_skill_tools(tools, tool_count):
        found = None  # a copy, as in a context file or memory with skills off, or an index the model cannot use
    with STORE.lock:
        session.provider, session.model = provider or session.provider, model or session.model
        first = session.catalog is None  # the session's first request in this process
        if known:
            session.catalog = tuple(found or ())
        STORE.remember_request(request_messages, session_id)
        turn.seen = time.monotonic()
        # Hermes's number of the request in the turn, which its retries, fallbacks and compressions keep
        turn.api_calls = max(turn.api_calls, api_call_count) if isinstance(api_call_count, int) else turn.api_calls + 1
        turn.offered_skills = len(found) if found is not None else 0
        # the request's own tools, after any middleware; tool_count, Hermes's count of the agent's tools,
        # for a request Hermes passes on only in short form
        turn.offered_tools = _count(tools) if isinstance(tools, list) else \
            tool_count if isinstance(tool_count, int) else None
        if session.level is None:  # no index was known when the turn began; decide with this one
            _search(turn.settings, session, turn)
        if known and first and found is None and session.level_reason in ("match", "no_match"):
            # no index in the session's own request, as with skills off: a level from ranking does not fit it
            session.level, session.level_reason, session.chosen = "none", "no_index", ()
    if known:
        _save_catalog(session.platform, session.catalog)


@_safe
def on_post_api_request(session_id: str = "", turn_id: str = "", response_model: Any = None, response: Any = None,
                        usage: Any = None, **kwargs) -> None:
    turn = _turn(STORE.get(session_id) if session_id else None, turn_id)
    if turn is None:
        return
    response = response if isinstance(response, dict) else {}
    usage = usage if isinstance(usage, dict) else response.get("usage")  # Hermes cuts a big response short, not this
    with STORE.lock:
        turn.failed, turn.seen = False, time.monotonic()
        answered = str(response_model or response.get("model") or "")
        if answered and answered not in turn.answered_by and len(turn.answered_by) < 3:
            turn.answered_by.append(answered)
        if isinstance(usage, dict):
            prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            out = usage.get("output_tokens") or usage.get("completion_tokens")
            if out is None and usage.get("total_tokens") is not None:
                out = int(usage["total_tokens"]) - prompt
            turn.tokens_in += prompt
            turn.tokens_out += int(out or 0)


def _skill_names(args: Any, result: Any) -> list[str]:
    """The names a skill_view call may have loaded its skill by: the one in the call, and the one that Hermes
    resolved a path such as ``category/name`` to. None when the load failed."""
    names = [args.get("name") if isinstance(args, dict) else None]
    try:
        parsed = json.loads(result) if isinstance(result, str) else None
    except ValueError:  # not JSON, such as a result that Hermes moved to a file: the name in the call
        parsed = None
    if isinstance(parsed, dict):
        if not parsed.get("success"):
            return []
        names.append(parsed.get("name"))
    return [n for n in names if isinstance(n, str)]


@_safe
def on_post_tool_call(tool_name: str = "", args: Any = None, result: Any = None, session_id: str = "",
                      turn_id: str = "", status: str = "", **kwargs) -> None:
    session = STORE.get(session_id) if session_id else None
    turn = _turn(session, turn_id)
    if turn is None or not isinstance(tool_name, str) or not tool_name:
        return
    loaded = _skill_names(args, result) if tool_name == "skill_view" and status not in ("error", "blocked") else []
    with STORE.lock:
        turn.seen = time.monotonic()
        # the model writes these names, so the log takes only a tool name's shape and the index's skill names
        turn.used_tools[tool_name if _TOOL_NAME.fullmatch(tool_name) else "other"] += 1
        if status == "error":
            turn.tool_errors += 1
        known = {skill.name for skill in session.catalog or ()}
        name = next((n for n in loaded if n in known), None)
        if name is not None and name not in turn.used_skills:
            turn.used_skills.append(name)


def _record(session: Session, turn: Turn, outcome: str | None, end: float | None = None) -> dict:
    """The turn's log line, with the settings the turn started with, which another turn's start may have changed
    since; ``end`` is the monotonic time the turn ended, by default now."""
    s, now = turn.settings, time.monotonic()
    end = now if end is None else end
    return {
        "time": round(time.time() - (now - end), 3), "session": session.key, "chat": session.chat or session.key,
        "turn": turn.number, "turn_id": decide.turn_key(turn.turn_id),
        "platform": session.platform, "provider": session.provider, "model": session.model,
        "answered_by": turn.answered_by, "level": session.level, "level_reason": session.level_reason,
        "arm": session.arm, "apply": sorted(s.apply), "min_score": s.min_score, "max_tips": s.max_tips,
        "pin": list(s.pin), "offered_skills": turn.offered_skills,
        "offered_tools": turn.offered_tools, "candidates": [[n, sc] for n, sc in turn.candidates[:5]],
        "tip": turn.tip, "tip_given": turn.tip_given, "local": turn.local, "chosen": list(session.chosen),
        "used_skills": turn.used_skills, "used_tools": dict(turn.used_tools), "tool_errors": turn.tool_errors,
        "api_calls": turn.api_calls, "tokens_in": turn.tokens_in, "tokens_out": turn.tokens_out,
        "duration_ms": int((end - turn.started) * 1000), "outcome": outcome,
        "correction": turn.correction, "repeat": turn.repeat,
    }


def _finish(session: Session, turn: Turn, outcome: str, end: float | None = None) -> dict:
    """End the session's turn in progress; its text stays until the next turn, for the repeat signal."""
    session.current = None
    session.last_text, session.text = session.text, ""
    return _record(session, turn, outcome, end)


def _carry_on(session: Session, record: dict) -> None:
    """Go on with a chat from its last line in the log: its turn count, and its level unless that came from the
    ablation arm, which a chat leaves when a new process first sees it. The log holds no text, so the repeat
    check of the first turn has no message before it."""
    if isinstance(record.get("turn"), int):
        session.turns = record["turn"]
    if isinstance(record.get("chat"), str):
        session.chat = record["chat"]
    if record.get("level") in LEVELS and record.get("level_reason") != "ablation":
        session.level, session.level_reason = record["level"], record.get("level_reason") or ""
        session.upgraded = session.level_reason == "upgrade"
        session.chosen = tuple(record.get("chosen") or ())


@_safe
def on_api_request_error(session_id: str = "", turn_id: str = "", **kwargs) -> None:
    """A request of the turn failed. After its last retry Hermes ends the turn without ``on_session_end``."""
    turn = _turn(STORE.get(session_id) if session_id else None, turn_id)
    if turn is None:
        return
    with STORE.lock:
        turn.failed, turn.seen = True, time.monotonic()


@_safe
def on_session_end(session_id: str = "", turn_id: str = "", completed: Any = None, failed: Any = None,
                   interrupted: Any = None, turn_exit_reason: Any = None, **kwargs) -> None:
    """Hermes fires this after every turn (one ``run_conversation``); the turn's record is written here."""
    session = STORE.get(session_id) if session_id else None
    with STORE.lock:
        turn = _turn(session, turn_id)
        if turn is None:  # no turn in progress, or the late end of another one
            return
        if turn.failed and not completed:  # Hermes gave up on its request, or stopped while it waited to retry
            outcome = "failed"
        else:
            name = _REASON.match(turn_exit_reason) if isinstance(turn_exit_reason, str) else None
            # the reason's name only: its error text can quote a message
            outcome = ("interrupted" if interrupted else "failed" if failed else "completed" if completed
                       else name.group(0) if name else "unknown")
        # a failed turn ends at its last request, also when Hermes's TUI closes the session much later
        record = _finish(session, turn, outcome, end=turn.seen if turn.failed and not completed else None)
    if _settings.log:
        log.write(log_path(), record)


@_safe
def on_session_finalize(session_id: str = "", **kwargs) -> None:
    """Hermes closes a session: at ``/new``, when a client closes it, for a chat that no client shows any more after
    ``sessions.orphan_end_grace_s`` in the gateway, and for the sessions still busy when the gateway stops. The turn
    it left in progress gets its line here, such as one that failed for good or waits to retry a request. Hermes
    ends its processes past ``atexit``."""
    session = STORE.get(session_id) if session_id else None
    with STORE.lock:
        if session is not None:
            session.closed = True
        turn = session.current if session is not None else None
        if turn is None:
            return
        record = _finish(session, turn, "failed" if turn.failed else "interrupted", end=turn.seen)
    if _settings.log:
        log.write(log_path(), record)


@_safe
def on_subagent_stop(child_session_id: Any = None, **kwargs) -> None:
    """A subagent that ``delegate_task`` started has returned. Hermes closes its session no other way, so a turn
    of it that failed for good gets its line here."""
    if isinstance(child_session_id, str) and child_session_id:
        on_session_finalize(session_id=child_session_id)


@_safe
def on_post_compaction(session_id: str = "", old_session_id: str = "", **kwargs) -> None:
    """A compression can move the conversation to a new session id, also in the middle of a turn. Polymetis
    follows it there, so the session keeps its level, its group and the turn in progress."""
    if not session_id or not old_session_id:  # compacted in place
        return
    with STORE.lock:
        session = STORE.get(old_session_id)
        if session is not None and STORE.get(session_id) is None:
            STORE.add(session_id, session)
            # a new process goes on with the chat under its newest id, and the report counts it as one chat
            session.chat, session.key = session.chat or session.key, decide.session_key(session_id)


@_safe
def on_llm_request(request: Any = None, session_id: str = "", turn_id: str = "", **kwargs) -> dict | None:
    """``llm_request`` middleware: the user's turns of a session in the ablation arm get no skills at all."""
    session = STORE.get(session_id) if session_id else None
    if session is None or session.arm != "ablation" or not isinstance(request, dict) or _turn(session, turn_id) is None:
        return None
    return {"request": shape.without_skills(request), "source": "polymetis", "reason": "ablation"}


@_safe
def on_pre_tool_call(tool_name: str = "", session_id: str = "", turn_id: str = "", **kwargs) -> dict | None:
    """With an ablation: a session in the ablation arm cannot call the skill tools, which its requests leave out.
    Hermes runs a call to a tool that the request did not offer, so the middleware alone does not stop it."""
    if tool_name not in shape.SKILL_TOOLS:
        return None
    session = STORE.get(session_id) if session_id else None
    if session is None or session.arm != "ablation" or _turn(session, turn_id) is None:
        return None
    return {"action": "block", "message": f"Tool '{tool_name}' is not available in this session."}


@_safe
def shape_local(request: Any, slot: Any) -> dict | None:
    """The router's ``local_request`` hook: the session's fixed variant for a local model, one step
    smaller at a time while it does not fit the model's window."""
    fits = slot.get("fits") if isinstance(slot, dict) else None
    if not isinstance(request, dict) or not callable(fits):
        return None
    found = STORE.session_of(request.get("messages"))
    if found is None:
        return None
    _, session = found
    with STORE.lock:
        s = session.current.settings if session.current is not None else _settings  # those its log line names
        level, chosen = session.level or "full", session.chosen
    if "local_tools" not in s.apply:
        return None
    # outside the lock, which other sessions' hooks wait for: the variants of a big request take a while
    name, shaped = shape.fit(request, level, fits, skills=chosen, local_tools=s.local_tools)
    with STORE.lock:
        if session.current is not None:
            session.current.local = name
    return None if name == "full" else {"request": shaped, "variant": name}


def catalogs() -> dict[str, list[str]]:
    """The skill names of the last index seen per platform, from the files Polymetis keeps."""
    out = {}
    for path in sorted(_data_dir().glob("index-*.json")):
        try:
            names = [row["name"] for row in json.loads(path.read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError, KeyError):
            continue
        out[path.stem[len("index-"):]] = [n for n in names if isinstance(n, str)]
    return out
