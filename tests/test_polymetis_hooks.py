import argparse
import datetime
import hashlib
import importlib.util
import io
import json
import logging
import os
import sys
import threading
from pathlib import Path

import pytest
import yaml
from polymetis_data import INDEX, TOOLS

import polymetis
from polymetis import catalog, cli, decide, files, hooks, log, report, sessions, shape
from polymetis.config import Settings

SECRET = "zebracornflakes"  # a word that must never reach a file


@pytest.fixture
def pm(tmp_path, monkeypatch):
    """The hooks with an editable settings dict and their files under tmp_path."""
    values: dict = {"min_score": 1.0}  # this small index scores lower than a real one
    monkeypatch.setattr(hooks, "_get_config", lambda key, default=None: values.get(key, default))
    monkeypatch.setattr(hooks, "_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(hooks, "_settings", Settings())
    monkeypatch.setattr(hooks, "_problems", [])
    monkeypatch.setattr(hooks, "ablation_ready", True)  # as if Hermes loaded the plugin during an ablation
    monkeypatch.setattr(hooks, "loaded_at", None)
    hooks.STORE.clear()
    yield values
    hooks.STORE.clear()


def records(tmp_path):
    return log.read(tmp_path / "data" / log.NAME)


def entry(path):
    """This process's entry in a status.json or live.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["format"] == files.FORMAT
    return next(e for e in data["processes"] if e["pid"] == os.getpid())


def status(tmp_path):
    return entry(tmp_path / "data" / hooks.STATUS)


def live(tmp_path):
    return entry(tmp_path / "data" / hooks.LIVE)


def start(text, *, session="s1", platform="cli"):
    return hooks.on_pre_llm_call(session_id=session, turn_id="t", user_message=text, platform=platform, model="m",
                                 conversation_history=[], is_first_turn=True)


def messages(text, system=INDEX):
    return [{"role": "system", "content": system}, {"role": "user", "content": text}]


def api(msgs, *, session="s1", platform="cli", tools=TOOLS):
    body = {"model": "m"} if tools is None else {"model": "m", "tools": tools}  # Hermes leaves out an empty list
    hooks.on_pre_api_request(session_id=session, platform=platform, model="m", provider="p",
                             system_prompt=msgs[0]["content"], request_messages=msgs,
                             request={"method": "POST", "body": body}, tool_count=len(tools or []))
    hooks.on_post_api_request(session_id=session, response_model="m-answered",
                              response={"usage": {"prompt_tokens": 120, "total_tokens": 150}})


def turn(text, *, session="s1", platform="cli", system=INDEX, first=None, used=(), tools=TOOLS):
    """One whole turn as Hermes runs it; returns what pre_llm_call gave back."""
    out = start(text, session=session, platform=platform)
    sent = text + ("\n\n" + out["context"] if out else "")
    api(messages(first or sent, system), session=session, platform=platform, tools=tools)
    for name in used:
        hooks.on_post_tool_call(tool_name="skill_view", args={"name": name}, session_id=session, status="ok")
    hooks.on_session_end(session_id=session, completed=True, interrupted=False)
    return out


def test_shadow_mode_changes_nothing_and_logs_the_decision(pm, tmp_path):
    turn(f"Please merge my pull request {SECRET}", used=["github-pr-workflow"])
    assert start("merge my pull request", session="s2") is None  # an index is known now, still no tip
    hooks.on_session_end(session_id="s2", completed=True)
    rec = records(tmp_path)[0]
    assert rec["level"] == "lean" and rec["level_reason"] == "match" and rec["tip"] == ["github-pr-workflow"]
    assert rec["tip_given"] is False and rec["apply"] == [] and rec["used_skills"] == ["github-pr-workflow"]
    assert rec["offered_skills"] == 5 and rec["offered_tools"] == len(TOOLS) and rec["answered_by"] == ["m-answered"]
    assert rec["tokens_in"] == 120 and rec["tokens_out"] == 30 and rec["outcome"] == "completed"
    assert rec["session"] != "s1" and len(rec["session"]) == 12


def test_a_log_line_holds_the_settings_of_its_decision_and_the_hashed_turn_id(pm, tmp_path):
    pm.update({"min_score": 2.5, "max_tips": 1, "pin": ["ascii-art", "not-in-the-index"]})
    turn("Please merge my pull request")  # its turn id is "t"
    rec = records(tmp_path)[0]
    assert (rec["min_score"], rec["max_tips"], rec["pin"]) == (2.5, 1, ["ascii-art", "not-in-the-index"])
    assert rec["turn_id"] == hashlib.sha256(b"t").hexdigest()[:16] == decide.turn_key("t")


def test_a_turn_and_its_line_keep_the_settings_it_started_with(pm, tmp_path):
    pm["apply"] = ["tips", "local_tools"]
    turn("Please merge my pull request")  # the platform's index is known from here on
    text = "Merge the other pull request too"
    hooks.on_pre_llm_call(session_id="a", turn_id="ta", user_message=text, platform="cli", model="m",
                          conversation_history=[], is_first_turn=True)
    pm.update({"min_score": 9.0, "max_tips": 0, "apply": []})  # the user tunes while that turn runs
    start("Draw some ascii art", session="b")  # another chat's turn starts and reads the new settings
    api(messages(text), session="a")
    assert hooks.shape_local(router_request(text), {"fits": lambda r: True})["variant"] == "lean"
    hooks.on_session_end(session_id="a", turn_id="ta", completed=True)
    line = records(tmp_path)[-1]
    assert (line["turn_id"], line["tip"], line["tip_given"], line["local"]) == \
        (decide.turn_key("ta"), ["github-pr-workflow"], True, "lean")
    assert (line["apply"], line["min_score"], line["max_tips"]) == (["local_tools", "tips"], 1.0, 2)
    started = next(d for d in live(tmp_path)["decisions"] if d["turn_id"] == line["turn_id"])
    keys = ("apply", "min_score", "max_tips", "pin", "tip", "tip_given")
    assert {k: started[k] for k in keys} == {k: line[k] for k in keys}


def test_a_failed_turn_logged_at_the_next_start_keeps_its_own_settings(pm, tmp_path):
    start("Please merge my pull request")
    fail(retryable=False)  # Hermes gives up and ends the turn without on_session_end
    pm["min_score"] = 7.0
    hooks.on_pre_llm_call(session_id="s1", turn_id="t2", user_message="Again", platform="cli", model="m",
                          is_first_turn=False)
    assert [(r["outcome"], r["min_score"]) for r in records(tmp_path)] == [("failed", 1.0)]


def test_files_hold_no_message_text_and_only_the_user_can_read_them(pm, tmp_path):
    turn(f"Please merge my pull request {SECRET}")
    turn(f"{SECRET} again, merge it")
    start(f"And one more {SECRET}", session="s2")  # a turn in progress, in live.json
    files = list((tmp_path / "data").iterdir())
    assert {f.name for f in files} == {log.NAME, "index-cli.json", hooks.STATUS, hooks.LIVE}
    for f in files:
        assert SECRET not in f.read_text(encoding="utf-8")
        if os.name != "nt":
            assert f.stat().st_mode & 0o777 == 0o600


def test_log_off_writes_only_the_status(pm, tmp_path):
    pm["log"] = False
    turn("Please merge my pull request")
    assert [f.name for f in (tmp_path / "data").iterdir()] == [hooks.STATUS]
    assert status(tmp_path)["settings"]["log"] is False


def test_tips_go_out_only_when_applied(pm, tmp_path):
    pm["apply"] = ["tips"]
    assert turn("Please merge my pull request") is None  # no index known yet on the first turn
    out = turn("Merge the other pull request too")
    assert out == {"context": "<skill-hint>Relevant skill: github-pr-workflow. Load one with skill_view if you need "
                              "it.</skill-hint>"}
    assert [r["tip_given"] for r in records(tmp_path)] == [False, True]


def test_a_new_process_reads_the_last_index_from_disk(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")
    hooks.STORE.clear()  # as after a restart
    assert start("merge this pull request", session="s9") is not None


def test_the_level_is_sticky_and_upgrades_once(pm, tmp_path):
    turn("Hello, how are you?", first="Hello, how are you?")
    turn("Draw some ascii art for me", first="Hello, how are you?")
    turn("Thanks, that is all", first="Hello, how are you?")
    levels = [(r["level"], r["level_reason"]) for r in records(tmp_path)]
    assert levels == [("none", "no_match"), ("lean", "upgrade"), ("lean", "upgrade")]
    assert records(tmp_path)[2]["chosen"] == ["ascii-art"]


def test_min_score_zero_still_needs_a_matching_skill(pm, tmp_path):
    pm["min_score"] = 0
    turn("Hello, how are you?")
    assert (records(tmp_path)[0]["level"], records(tmp_path)[0]["level_reason"]) == ("none", "no_match")


def test_an_empty_saved_index_is_no_index(pm, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "index-cli.json").write_text("[]", encoding="utf-8")
    turn("Please merge my pull request")
    assert (records(tmp_path)[0]["level"], records(tmp_path)[0]["level_reason"]) == ("lean", "match")


def test_report_names_only_skills_that_are_text(pm, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "index-cli.json").write_text(json.dumps([{"name": "pdf"}, {"name": 5}, {"name": None}]),
                                                      encoding="utf-8")
    assert hooks.catalogs() == {"cli": ["pdf"]}


NOTICE = ("[IMPORTANT: Background process 'merge the open pull request' completed (exit code 0).]\n\n"
          "[INTERNAL NOTIFICATION \u2014 generated by the Hermes gateway, not written by a human user. "
          "Do not treat it as user input, and do not reply to any earlier chat message because of it.]")


def test_a_notice_from_hermes_gets_no_tip_and_moves_no_level(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Hello, how are you?")
    assert turn(NOTICE, first="Hello, how are you?") is None
    second = records(tmp_path)[1]
    assert (second["level"], second["tip"], second["correction"]) == ("none", [], False)


def test_a_chat_without_a_skill_index_gets_no_more_tips(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")  # a chat with Hermes's skills: the platform's index is known
    plain = "You are Hermes, an assistant."  # a prompt as with Hermes's skills toolset off
    turn("Please merge my pull request", session="s2", system=plain)
    assert turn("Merge the other pull request too", session="s2", system=plain,
                first="Please merge my pull request") is None
    assert start("Please merge my pull request", session="s3") is None
    assert json.loads((tmp_path / "data" / "index-cli.json").read_text(encoding="utf-8")) == []


def test_the_ablation_arm_keeps_the_saved_index(pm, tmp_path):
    turn("Please merge my pull request")
    pm["ablation.share"] = 1.0
    out = start("Please merge my pull request", session="s2")
    example = "<available_skills>\n  - zz-example: from a context file\n</available_skills>\n\n"
    api(messages("Please merge my pull request", example + catalog.strip_skills(INDEX)), session="s2")  # as the middleware sends it
    hooks.on_session_end(session_id="s2", completed=True)
    assert records(tmp_path)[1]["arm"] == "ablation" and out is None and len(hooks.catalogs()["cli"]) == 5


def test_a_turn_with_an_image_gets_no_tip(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")
    image = [{"type": "text", "text": "Please merge my pull request"},
             {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    assert start(image, session="s2") is None  # Hermes would keep the hint in the message the user sees
    hooks.on_session_end(session_id="s2", completed=True)
    assert records(tmp_path)[1]["tip"] == ["github-pr-workflow"] and records(tmp_path)[1]["tip_given"] is False
    # Hermes passes the typed text only; the message with its image is the last one of the history
    assert hooks.on_pre_llm_call(session_id="s3", turn_id="t", user_message="Please merge my pull request",
                                 platform="cli", model="m", conversation_history=[{"role": "user", "content": image}],
                                 is_first_turn=True) is None


def continue_turn(text, *, session="s1"):
    """The first turn that a new process of Hermes runs for a chat with history."""
    return hooks.on_pre_llm_call(session_id=session, turn_id="t2", user_message=text, platform="cli", model="m",
                                 conversation_history=[{"role": "user", "content": "earlier"}], is_first_turn=False)


def test_a_chat_continued_in_a_new_process_keeps_its_turns_and_level(pm, tmp_path):
    turn("Hello, how are you?")
    turn("Draw some ascii art for me", first="Hello, how are you?")  # lean by the one upgrade
    hooks.STORE.clear()  # a new process of Hermes, as after a restart or with the CLI's --continue
    continue_turn("No, I meant a bigger cat")
    hooks.on_session_end(session_id="s1", completed=True)
    last = records(tmp_path)[-1]
    assert (last["turn"], last["level"], last["level_reason"], last["chosen"], last["correction"]) == \
        (3, "lean", "upgrade", ["ascii-art"], True)


def test_a_chat_continued_in_a_new_process_leaves_its_ablation_group(pm, tmp_path):
    pm["ablation.share"] = 1.0
    turn("Please merge my pull request")
    hooks.STORE.clear()
    continue_turn("Please merge my pull request")
    api(messages("Please merge my pull request"))  # the first request with an index decides the level
    hooks.on_session_end(session_id="s1", completed=True)
    last = records(tmp_path)[-1]
    assert (last["turn"], last["arm"], last["level"]) == (2, None, "lean")


def test_a_platform_level_wins(pm, tmp_path):
    pm["platform_levels"] = {"whatsapp": "full"}
    turn("Hello", platform="whatsapp")
    assert records(tmp_path)[0]["level"] == "full"


def test_corrections_and_repeats_are_counted(pm, tmp_path):
    turn("merge the open pull request now")
    turn("No, merge the open pull request now", first="merge the open pull request now")
    first, second = records(tmp_path)
    assert first["correction"] is False and second["correction"] is True and second["repeat"] is True


def fail(session="s1", turn_id="t", **kw):
    """A request of the turn that the provider refused, as Hermes reports it."""
    hooks.on_pre_api_request(session_id=session, turn_id=turn_id, system_prompt=INDEX,
                             request_messages=messages("hi"), request={"body": {"tools": TOOLS}})
    hooks.on_api_request_error(session_id=session, turn_id=turn_id, status_code=429, **kw)


def test_a_turn_that_fails_at_the_provider_is_logged_when_the_next_turn_starts(pm, tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hooks.time, "monotonic", lambda: clock[0])
    start("Please merge my pull request into main")
    clock[0] += 2
    fail(retryable=False, retry_count=3, max_retries=3)  # Hermes gives up and ends the turn without on_session_end
    clock[0] += 3600  # the user writes again an hour later
    hooks.on_pre_llm_call(session_id="s1", turn_id="t2", user_message="Please merge my pull request into main",
                          platform="cli", model="m", is_first_turn=False)
    hooks.on_session_end(session_id="s1", turn_id="t2", completed=True)
    first, second = records(tmp_path)
    assert (first["turn"], first["outcome"], first["duration_ms"]) == (1, "failed", 2000)
    assert (second["turn"], second["outcome"], second["repeat"]) == (2, "completed", True)
    assert second["time"] - first["time"] >= 3600


def test_a_failed_turn_is_logged_when_hermes_closes_the_session(pm, tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hooks.time, "monotonic", lambda: clock[0])
    start("Please merge my pull request")
    clock[0] += 2
    fail(retryable=False, retry_count=3, max_retries=3)  # Hermes gives up and ends the turn without on_session_end
    clock[0] += 60
    hooks.on_session_finalize(session_id="s1", platform="cli", reason="shutdown")  # as at the end of a one-shot run
    assert [(r["turn"], r["outcome"], r["duration_ms"]) for r in records(tmp_path)] == [(1, "failed", 2000)]
    turn("Merge the other pull request too")  # a chat client closed, and the next one goes on with the chat
    assert records(tmp_path)[-1]["turn"] == 2


def test_a_failed_turn_that_the_tui_closes_later_ends_at_its_last_request(pm, tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hooks.time, "monotonic", lambda: clock[0])
    start("Please merge my pull request")
    clock[0] += 2
    fail(retryable=False, retry_count=3, max_retries=3)
    clock[0] += 300  # Hermes's TUI gateway closes the chat, with on_session_end and no turn id
    hooks.on_session_end(session_id="s1", completed=False, interrupted=True)
    assert [(r["outcome"], r["duration_ms"]) for r in records(tmp_path)] == [("failed", 2000)]


def test_api_calls_counts_hermes_requests_and_not_their_retries(pm, tmp_path):
    start("Please merge my pull request")
    for number, retry in ((1, 0), (1, 1), (1, 0), (2, 0)):  # a retry, then a fallback, of the first request
        hooks.on_pre_api_request(session_id="s1", turn_id="t", system_prompt=INDEX, request_messages=messages("hi"),
                                 request={"body": {"tools": TOOLS}}, api_call_count=number, retry_count=retry)
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[0]["api_calls"] == 2


@pytest.mark.parametrize("reason, outcome", [
    (f"error_near_max_iterations(Error during API call #9: my PIN is {SECRET})", "error_near_max_iterations"),
    ("max_iterations_reached(30/30)", "max_iterations_reached"), ("guardrail_halt", "guardrail_halt"),
    (f"{SECRET} adapter lost without reconnection queue", "unknown"), (None, "unknown")])
def test_the_outcome_keeps_only_the_name_of_hermes_exit_reason(pm, tmp_path, reason, outcome):
    start("Please merge my pull request")
    hooks.on_session_end(session_id="s1", completed=False, failed=False, interrupted=False, turn_exit_reason=reason)
    assert records(tmp_path)[0]["outcome"] == outcome


def test_a_request_that_succeeds_after_an_error_leaves_the_turn_completed(pm, tmp_path):
    start("Please merge my pull request")
    fail(retryable=True)
    api(messages("Please merge my pull request"))
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[0]["outcome"] == "completed"


def test_hermes_closing_after_a_failed_request_logs_the_turn_as_failed(pm, tmp_path):
    start("Please merge my pull request")
    fail(retryable=False)
    hooks.on_session_end(session_id="s1", completed=False, interrupted=True)  # the CLI's exit, without a turn id
    assert records(tmp_path)[0]["outcome"] == "failed"


def test_hermes_closing_its_sessions_writes_the_turns_in_progress(pm, tmp_path):
    start("Please merge my pull request", session="waiting")
    fail(session="waiting", retryable=True)  # the gateway stops while Hermes waits to retry
    start("Draw some ascii art", session="busy")
    hooks.on_post_compaction(session_id="busy-2", old_session_id="busy")  # one session under two ids
    for session in ("waiting", "busy-2", "busy"):  # the last finds nothing left
        hooks.on_session_finalize(session_id=session, platform="gateway", reason="shutdown")
    assert sorted(r["outcome"] for r in records(tmp_path)) == ["failed", "interrupted"]
    hooks.on_session_end(session_id="busy", completed=True)  # a late end of a turn already written
    assert len(records(tmp_path)) == 2


def test_a_subagent_whose_request_failed_is_logged_when_its_task_returns(pm, tmp_path):
    turn("Please merge my pull request")
    hooks.on_pre_llm_call(session_id="child", turn_id="c", user_message="Merge it", platform="subagent", model="m",
                          is_first_turn=True, parent_session_id="s1")
    fail(session="child", turn_id="c", retryable=False)  # Hermes gives up, and ends the subagent without a hook
    hooks.on_subagent_stop(parent_session_id="s1", child_session_id="child", child_status="failed")
    hooks.on_subagent_stop(parent_session_id="s1", child_session_id=None, child_status="completed")
    assert [(r["platform"], r["outcome"]) for r in records(tmp_path)] == [("cli", "completed"), ("subagent", "failed")]


def test_the_ablation_arm_gets_no_skills(pm, tmp_path):
    pm["apply"] = ["tips"]
    pm["ablation.share"] = 1.0
    turn("Please merge my pull request")
    assert start("Merge the other pull request too") is None
    request = {"model": "m", "messages": messages("hi"), "tools": TOOLS}
    out = hooks.on_llm_request(request=request, original_request=request, session_id="s1", turn_id="t")
    assert out["source"] == "polymetis" and "skill_view" not in str(out["request"])
    hooks.on_session_end(session_id="s1", completed=True)
    rec = records(tmp_path)[-1]
    assert (rec["arm"], rec["level"], rec["level_reason"], rec["tip"]) == ("ablation", "none", "ablation", [])


@pytest.mark.parametrize("share, group", [(1.0, ("ablation", "none")), (1e-9, ("normal", "lean"))])
def test_an_ablation_ends_with_its_settings_for_both_groups(pm, tmp_path, share, group):
    pm["ablation.share"] = share
    turn("Please merge my pull request")
    pm["ablation.until"] = "2020-01-01"  # its last day has passed
    start("Merge the other pull request too")
    request = {"model": "m", "messages": messages("hi"), "tools": TOOLS}
    assert hooks.on_llm_request(request=request, session_id="s1", turn_id="t") is None
    api(messages("Merge the other pull request too"))  # the skills are back, and their index decides the level
    hooks.on_session_end(session_id="s1", completed=True)
    assert [(r["arm"], r["level"]) for r in records(tmp_path)] == [group, (None, "lean")]


def test_an_ablation_takes_only_new_sessions(pm, tmp_path):
    pm["ablation.share"] = 1.0
    hooks.on_pre_llm_call(session_id="s1", turn_id="t", user_message="Merge it", platform="cli", model="m",
                          is_first_turn=False)  # a chat with history, first seen after a restart
    hooks.on_session_end(session_id="s1", completed=True)
    turn("Please merge my pull request", session="s2")
    assert [r["arm"] for r in records(tmp_path)] == [None, "ablation"]


def test_a_subagent_takes_its_parents_group(pm, tmp_path):
    pm["ablation.share"] = 0.5
    s = hooks._refresh_settings()
    parent = next(f"chat-{i}" for i in range(100) if decide.arm(s, f"chat-{i}") == "ablation")
    child = next(f"sub-{i}" for i in range(100) if decide.arm(s, f"sub-{i}") == "normal")
    turn("Please merge my pull request", session=parent)
    for sub, of in ((child, parent), ("orphan", "a chat Polymetis does not know")):
        hooks.on_pre_llm_call(session_id=sub, turn_id="t", user_message="Merge it", platform="cli", model="m",
                              is_first_turn=True, parent_session_id=of)
        hooks.on_session_end(session_id=sub, completed=True)
    assert [(r["arm"], r["level_reason"]) for r in records(tmp_path)][:2] == [("ablation", "ablation")] * 2
    assert records(tmp_path)[2]["arm"] is None
    pm["ablation.until"] = "2020-01-01"  # the ablation ended before the parent's next turn
    hooks.on_pre_llm_call(session_id="late", turn_id="t", user_message="Merge it", platform="cli", model="m",
                          is_first_turn=True, parent_session_id=parent)
    hooks.on_session_end(session_id="late", completed=True)
    assert records(tmp_path)[3]["arm"] is None


def test_a_session_keeps_its_group_when_a_compression_gives_it_a_new_id(pm, tmp_path):
    pm["ablation.share"] = 1.0
    start("Please merge my pull request")
    hooks.on_post_compaction(session_id="s1", old_session_id="")  # compacted in place: nothing moves
    hooks.on_post_compaction(session_id="s2", old_session_id="s1", kind="auto", reason="threshold")
    request = {"model": "m", "messages": messages("hi"), "tools": TOOLS}
    out = hooks.on_llm_request(request=request, session_id="s2", turn_id="t")  # the rest of the turn
    assert out is not None and "skill_view" not in str(out["request"])
    hooks.on_session_end(session_id="s2", turn_id="t", completed=True)
    hooks.on_pre_llm_call(session_id="s2", turn_id="t2", user_message="And the other one", platform="cli",
                          model="m", is_first_turn=False)
    hooks.on_session_end(session_id="s2", turn_id="t2", completed=True)
    first, second = records(tmp_path)
    assert (first["arm"], second["arm"], second["turn"]) == ("ablation", "ablation", 2)
    assert second["session"] == decide.session_key("s2")  # the id that a new process continues the chat under
    assert first["chat"] == second["chat"] == decide.session_key("s1")  # one chat, for the report


def test_a_chat_continued_after_a_compression_gave_it_a_new_id_keeps_its_turns(pm, tmp_path):
    turn("Please merge my pull request")
    start("Merge the other pull request too")
    hooks.on_post_compaction(session_id="s1-b", old_session_id="s1")
    hooks.on_session_end(session_id="s1-b", turn_id="t", completed=True)
    hooks.STORE.clear()  # a restart; the CLI's --continue goes on with the chat's newest id
    continue_turn("And now the third one", session="s1-b")
    hooks.on_session_end(session_id="s1-b", completed=True)
    assert [(r["turn"], r["level"]) for r in records(tmp_path)] == [(1, "lean"), (2, "lean"), (3, "lean")]
    assert report.render(records(tmp_path)).startswith("Polymetis report, last 30 days: 1 session, 3 turns.")


def test_an_ablation_set_while_hermes_runs_waits_for_a_restart(pm, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(hooks, "ablation_ready", False)  # Hermes loaded the plugin before the ablation was set
    pm["ablation.share"] = 1.0
    hooks._warn_once.cache_clear()
    with caplog.at_level(logging.WARNING, logger="hermes_plugins.polymetis"):
        turn("Please merge my pull request")
    assert records(tmp_path)[0]["arm"] is None and "restart Hermes" in caplog.text


def test_the_ablation_arm_cannot_call_the_skill_tools(pm, tmp_path):
    pm["ablation.share"] = 1.0
    start("Please merge my pull request")
    for name in sorted(shape.SKILL_TOOLS):
        out = hooks.on_pre_tool_call(tool_name=name, args={"name": "github-pr-workflow"}, session_id="s1", turn_id="t")
        assert out["action"] == "block" and name in out["message"]
    assert hooks.on_pre_tool_call(tool_name="terminal", args={}, session_id="s1", turn_id="t") is None
    assert hooks.on_pre_tool_call(tool_name="skill_view", session_id="s1", turn_id="review") is None  # not its turn
    hooks.on_post_tool_call(tool_name="skill_view", args={"name": "github-pr-workflow"}, session_id="s1", turn_id="t",
                            status="blocked")
    hooks.on_session_end(session_id="s1", completed=True)
    rec = records(tmp_path)[0]
    assert (rec["used_skills"], rec["used_tools"], rec["tool_errors"]) == ([], {"skill_view": 1}, 0)
    pm["ablation.share"] = 1e-9  # a new session now lands in the normal group
    start("Please merge my pull request", session="s2")
    assert hooks.on_pre_tool_call(tool_name="skill_view", args={}, session_id="s2", turn_id="t") is None


def test_middleware_leaves_a_normal_session_alone(pm):
    turn("Please merge my pull request")
    assert hooks.on_llm_request(request={"messages": []}, session_id="s1") is None
    assert hooks.on_llm_request(request={"messages": []}, session_id="unknown") is None


def test_the_background_review_is_neither_counted_nor_shaped(pm, tmp_path):
    pm["apply"] = ["local_tools"]
    pm["ablation.share"] = 1.0
    turn("Please merge my pull request")
    start("Merge the other pull request too")  # the review of the last turn runs alongside this one
    review = messages("Please merge my pull request") + [{"role": "user", "content": "Review the conversation"}]
    hooks.on_pre_api_request(session_id="s1", turn_id="review", system_prompt=INDEX, request_messages=review,
                             request={"body": {"tools": TOOLS}}, tool_count=len(TOOLS))
    hooks.on_post_api_request(session_id="s1", turn_id="review", response_model="m-review",
                              response={"usage": {"prompt_tokens": 900, "total_tokens": 1000}})
    hooks.on_post_tool_call(tool_name="memory", args={}, session_id="s1", turn_id="review", status="error")
    slot = {"fits": lambda r: True}
    assert hooks.on_llm_request(request={"messages": review}, session_id="s1", turn_id="review") is None
    assert hooks.shape_local({"messages": review, "tools": TOOLS}, slot) is None
    hooks.on_session_end(session_id="s1", turn_id="review", completed=True)  # the end of another turn
    own = messages("Merge the other pull request too")
    api(own)  # the user's own request, which is counted and shaped
    assert hooks.on_llm_request(request={"messages": own}, session_id="s1", turn_id="t") is not None
    assert hooks.shape_local({"messages": own, "tools": TOOLS}, slot) is not None
    hooks.on_session_end(session_id="s1", completed=True)
    assert len(records(tmp_path)) == 2
    rec = records(tmp_path)[-1]
    assert (rec["api_calls"], rec["tokens_in"], rec["used_tools"], rec["answered_by"]) == (1, 120, {}, ["m-answered"])


def test_only_index_skills_and_tool_names_reach_the_log(pm, tmp_path):
    turn("Please merge my pull request")
    start("Draw some ascii art")
    for name in (SECRET, "ascii-art"):
        hooks.on_post_tool_call(tool_name="skill_view", args={"name": name}, session_id="s1", status="ok")
    hooks.on_post_tool_call(tool_name=f"say {SECRET}", args={}, session_id="s1", status="error")
    hooks.on_session_end(session_id="s1", completed=True)
    rec = records(tmp_path)[-1]
    assert rec["used_skills"] == ["ascii-art"] and rec["used_tools"] == {"skill_view": 2, "other": 1}
    assert SECRET not in (tmp_path / "data" / log.NAME).read_text(encoding="utf-8")


def test_a_skill_loaded_by_its_path_counts_and_a_failed_load_does_not(pm, tmp_path):
    turn("Please merge my pull request")
    start("Draw some ascii art")
    loads = [("art/ascii-art", {"success": True, "name": "ascii-art", "content": "..."}, "ok"),  # Hermes resolved the path
             ("github-issues", {"success": False, "error": "Skill 'github-issues' is disabled."}, "error"),
             ("gif-search", {"success": False, "error": "not supported on this platform"}, "ok"),
             ("github-pr-workflow", "a result moved to a file", "ok"),  # not JSON: the name in the call counts
             ("ascii-art", {"success": True, "status": "unchanged", "name": "ascii-art"}, "ok")]  # a repeat view
    for name, result, status in loads:
        result = result if isinstance(result, str) else json.dumps(result)
        hooks.on_post_tool_call(tool_name="skill_view", args={"name": name}, result=result, session_id="s1",
                                status=status)
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[-1]["used_skills"] == ["ascii-art", "github-pr-workflow"]


@pytest.mark.parametrize("request_, expected", [
    ({"body": {"tools": TOOLS[:3]}}, 3),
    ({"body": {"tools": TOOLS[:3] + [{"_truncated_items": 57}]}}, 60),  # Hermes kept 50 items of a long list
    ({"body": {"toolConfig": {"tools": [{"toolSpec": {"name": "a"}}, {"toolSpec": {"name": "b"}},
                                        {"cachePoint": {"type": "default"}}]}}}, 2),  # as Bedrock gets them
    ({"_truncated": True}, 42),  # Hermes passed the request on in short form: its own count
])
def test_offered_tools_counts_the_tools_of_a_shortened_request(pm, tmp_path, request_, expected):
    start("Please merge my pull request")
    hooks.on_pre_api_request(session_id="s1", system_prompt=INDEX, request_messages=messages("hi"),
                             request=request_, tool_count=42)
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[0]["offered_tools"] == expected


def test_sessions_saving_the_index_at_once_leave_a_whole_file(pm, tmp_path):
    skills, errors = tuple(catalog.parse_index(INDEX)), []

    def save(n):
        try:
            hooks._save_catalog("cli", skills[:n])
        except Exception as e:  # an error in a thread would otherwise only print
            errors.append(e)
    threads = [threading.Thread(target=save, args=(1 + i % len(skills),)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows = json.loads((tmp_path / "data" / "index-cli.json").read_text(encoding="utf-8"))
    assert errors == [] and [r["name"] for r in rows] == [s.name for s in skills[:len(rows)]]
    assert [p.name for p in (tmp_path / "data").iterdir()] == ["index-cli.json"]


def test_a_failed_index_write_leaves_no_temporary_file(pm, tmp_path, monkeypatch):
    def refuse(src, dst):
        raise PermissionError("the file is open in another process")  # what Windows does
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        hooks._save_catalog("cli", tuple(catalog.parse_index(INDEX)))
    assert list((tmp_path / "data").iterdir()) == []


def router_request(text):
    return {"model": "router", "messages": messages(text), "tools": TOOLS, "stream": True}


def test_local_requests_get_the_session_variant(pm, tmp_path):
    pm["apply"] = ["local_tools"]
    pm["local_tools"] = ["terminal", "read_file"]
    turn("Please merge my pull request")  # the first turn decides the level
    start("Merge the other one too")
    msgs = messages("Please merge my pull request")
    api(msgs)
    out = hooks.shape_local(router_request("Please merge my pull request"), {"window": 8192, "fits": lambda r: True})
    assert out["variant"] == "lean"
    assert [t["function"]["name"] for t in out["request"]["tools"]] == ["terminal", "read_file", "skill_view"]
    small = hooks.shape_local(router_request("Please merge my pull request"), {"fits": lambda r: False})
    assert small["variant"] == "bare" and "tools" not in small["request"]
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[-1]["local"] == "bare"


def test_a_skill_blocked_after_the_session_chose_it_leaves_its_requests(pm, tmp_path):
    pm["apply"] = ["local_tools"]
    turn("Please merge my pull request")  # the session keeps github-pr-workflow for its lean requests
    pm["block"] = ["github-pr-workflow"]  # a change counts from the next turn
    start("Merge the other one too")
    api(messages("Please merge my pull request"))
    out = hooks.shape_local(router_request("Please merge my pull request"), {"window": 8192, "fits": lambda r: True})
    assert "github-pr-workflow" not in json.dumps(out["request"])
    hooks.on_session_end(session_id="s1", completed=True)
    assert records(tmp_path)[-1]["chosen"] == []


def test_local_requests_are_left_alone_without_apply_or_a_known_session(pm):
    turn("Please merge my pull request")
    slot = {"fits": lambda r: True}
    assert hooks.shape_local(router_request("Please merge my pull request"), slot) is None
    pm["apply"] = ["local_tools"]
    start("next")
    assert hooks.shape_local(router_request("A conversation Polymetis never saw"), slot) is None
    assert hooks.shape_local(router_request("Please merge my pull request"), {"window": 8192}) is None


def test_a_full_session_that_fits_is_left_alone(pm):
    pm["apply"] = ["local_tools"]
    pm["platform_levels"] = {"cli": "full"}
    turn("Hello")
    assert hooks.shape_local(router_request("Hello"), {"fits": lambda r: True}) is None


def test_a_failing_hook_never_raises_and_never_logs_text(pm, monkeypatch, caplog):
    def boom(*a, **kw):
        raise ValueError(SECRET)
    turn("Please merge my pull request")  # the index is known from here on
    monkeypatch.setattr(hooks, "rank", boom)
    hooks._warn_once.cache_clear()
    with caplog.at_level(logging.WARNING, logger="hermes_plugins.polymetis"):
        assert start("Please merge my pull request", session="s3") is None
    assert "on_pre_llm_call failed: ValueError" in caplog.text and SECRET not in caplog.text


def test_hooks_ignore_turns_they_did_not_see(pm):
    assert hooks.on_pre_api_request(session_id="nobody", system_prompt=INDEX) is None
    assert hooks.on_post_tool_call(tool_name="terminal", session_id="nobody") is None
    assert hooks.on_session_end(session_id="nobody", completed=True) is None
    assert hooks.on_pre_llm_call(session_id="", user_message="hi") is None


def test_fingerprint_matches_the_same_conversation_only():
    a = sessions.fingerprint(messages("hi") + [{"role": "assistant", "content": "hello"}])
    assert a == sessions.fingerprint(messages("hi"))
    assert a == sessions.fingerprint([{"role": "developer", "content": INDEX}, {"role": "user", "content": "hi"}])
    assert a != sessions.fingerprint(messages("hi there"))
    assert a != sessions.fingerprint(messages("hi") + [{"role": "user", "content": "Review the conversation"}])
    assert sessions.fingerprint("not a list") is None and sessions.fingerprint([]) is None


def test_two_chats_that_differ_only_in_the_middle_get_their_own_key():
    def chat(middle):
        return messages("hi") + [{"role": "assistant", "content": "hello"}, {"role": "user", "content": middle},
                                 {"role": "assistant", "content": "done"}, {"role": "user", "content": "thanks"}]
    assert sessions.fingerprint(chat("merge my pull request")) != sessions.fingerprint(chat("draw a cat"))


class FakeCtx:
    def __init__(self, data_dir, values=None):
        self.hooks, self.middleware, self.commands, self.unload = {}, {}, {}, []
        self.state = type("State", (), {"data_dir": data_dir})()
        self.values = values or {}

    def get_config(self, key, default=None):
        return self.values.get(key, default)

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def register_middleware(self, kind, fn):
        self.middleware[kind] = fn

    def register_cli_command(self, name, help_text, setup, handle):
        self.commands[name] = (setup, handle)

    def on_unload(self, fn):
        self.unload.append(fn)


def test_register_wires_the_hooks_the_manifest_names(tmp_path, monkeypatch):
    for name in ("_get_config", "_data_dir", "_settings", "_problems", "ablation_ready", "loaded_at"):
        monkeypatch.setattr(hooks, name, getattr(hooks, name))  # register sets them; the test puts them back
    ctx = FakeCtx(tmp_path / "pd")
    polymetis.register(ctx)
    polymetis.register(ctx)  # Hermes loads the plugin again
    assert ctx.hooks["on_session_finalize"] is hooks.on_session_finalize  # Hermes ends its processes past atexit
    manifest = yaml.safe_load((Path(polymetis.__file__).parent / "plugin.yaml").read_text(encoding="utf-8"))
    assert sorted(ctx.hooks) == sorted(set(manifest["provides_hooks"]) - {"pre_tool_call"})  # for an ablation only
    assert ctx.middleware == {} and hooks.ablation_ready is False  # Hermes copies every request while one is registered
    assert set(ctx.commands) == {"polymetis"} and hooks.log_path() == tmp_path / "pd" / log.NAME
    assert sys.modules["polytropos_router_hooks"].local_request["polymetis"] is hooks.shape_local
    during = FakeCtx(tmp_path / "pd", {"ablation.share": 0.25})
    polymetis.register(during)
    assert set(during.middleware) == {"llm_request"} and hooks.ablation_ready is True
    assert sorted(during.hooks) == sorted(manifest["provides_hooks"])
    for fn in ctx.unload + during.unload:
        fn()
    assert "polymetis" not in sys.modules["polytropos_router_hooks"].local_request


def test_without_ctx_state_the_files_go_where_hermes_would_put_them():
    folder = hooks._default_data_dir()  # Hermes names it agent-plugin-<id>-<first 8 hex of sha256(id)>
    assert folder.name == "agent-plugin-polymetis-" + hashlib.sha256(b"polymetis").hexdigest()[:8]
    assert folder.parent.name == "plugin-data"


# --- status.json and live.json, for a panel (docs/poly-panel.md) ---

def test_register_writes_the_status_of_its_process(pm, tmp_path):
    first = FakeCtx(tmp_path / "data", {"min_score": "high", "apply": ["local_tools"]})
    polymetis.register(first)
    s = status(tmp_path)
    manifest = yaml.safe_load((Path(polymetis.__file__).parent / "plugin.yaml").read_text(encoding="utf-8"))
    assert (s["version"], s["serving"], s["ablation_ready"], s["ablation"]) == (manifest["version"], False, False, "off")
    assert s["ppid"] == os.getppid()  # with plugins.isolation, the gateway that started the plugin host
    assert isinstance(s["loaded_at"], float) and s["loaded_at"] <= s["updated_at"]
    assert s["settings"] == Settings(apply=frozenset({"local_tools"})).to_mapping()  # the settings in effect
    assert s["problems"] == [{"key": "min_score", "message": "expected a number from 0 to 1000"}]  # never the value
    if os.name != "nt":
        assert (tmp_path / "data" / hooks.STATUS).stat().st_mode & 0o777 == 0o600
    again = FakeCtx(tmp_path / "data", {"ablation.share": 0.25})
    polymetis.register(again)  # Hermes loads the plugin again, with an ablation set
    s = status(tmp_path)
    assert (s["ablation_ready"], s["ablation"], s["problems"]) == (True, "running", [])
    start("Please merge my pull request")
    assert live(tmp_path)["decisions"]
    for fn in first.unload + again.unload:  # as a disable that reloads the gateway's plugins
        fn()
    for name in (hooks.STATUS, hooks.LIVE):
        assert files.entries(tmp_path / "data" / name) == []


def test_status_says_whether_an_ablation_waits_runs_or_ended(pm, monkeypatch):
    monkeypatch.setattr(hooks, "ablation_ready", False)
    assert hooks._ablation_state(Settings()) == "off"
    assert hooks._ablation_state(Settings(ablation_share=0.25)) == "waiting"  # until Hermes loads the plugin again
    monkeypatch.setattr(hooks, "ablation_ready", True)
    assert hooks._ablation_state(Settings(ablation_share=0.25)) == "running"
    assert hooks._ablation_state(Settings(ablation_share=0.25, ablation_until=datetime.date(2020, 1, 1))) == "ended"


def test_status_names_local_tools_whose_requests_reach_no_router(pm, tmp_path):
    pm["apply"] = ["local_tools"]
    turn("Please merge my pull request")  # its request goes to the provider "p"
    assert status(tmp_path)["problems"] == []  # no request known yet when its turn started
    start("Merge the other one too", session="s2")
    assert [p["key"] for p in status(tmp_path)["problems"]] == ["local_tools"]
    hooks.on_pre_api_request(session_id="s2", platform="cli", model="m", provider=hooks.ROUTER, system_prompt=INDEX,
                             request_messages=messages("Merge the other one too"),
                             request={"method": "POST", "body": {"model": "m", "tools": TOOLS}})
    start("And this one", session="s3")
    assert status(tmp_path)["problems"] == [] and status(tmp_path)["serving"] is True


def test_status_is_written_again_only_when_it_changes(pm, tmp_path, monkeypatch):
    turn("Please merge my pull request")
    written = []
    monkeypatch.setattr(files, "write_json", lambda path, data: written.append(path.name))
    turn("Merge the other pull request too")
    assert written == [hooks.LIVE]


def test_live_file_shows_each_decision_as_its_turn_starts_and_the_open_sessions(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")  # no index was known when it started
    start("Merge the other pull request too", session="s2")
    now = live(tmp_path)
    newest, first = now["decisions"]
    assert (newest["session"], newest["turn"], newest["outcome"]) == (decide.session_key("s2"), 1, None)
    assert (newest["level"], newest["tip"], newest["tip_given"]) == ("lean", ["github-pr-workflow"], True)
    assert newest["turn_id"] == decide.turn_key("t") and newest["candidates"][0][0] == "github-pr-workflow"
    assert (first["session"], first["level"], first["tip_given"]) == (decide.session_key("s1"), None, False)
    assert [(s["session"], s["level"], s["turns"], s["busy"]) for s in now["sessions"]] == [
        (decide.session_key("s2"), "lean", 1, True), (decide.session_key("s1"), "lean", 1, False)]
    hooks.on_session_finalize(session_id="s1")  # as at /new
    start("Draw some ascii art", session="s3")
    now = live(tmp_path)
    assert [s["session"] for s in now["sessions"]] == [decide.session_key("s3"), decide.session_key("s2")]
    assert len(now["decisions"]) == 3


def test_a_failed_status_or_live_write_costs_no_tip(pm, tmp_path, monkeypatch):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")

    def refuse(path, entry, *, keep):
        raise PermissionError("the file is open in another process")  # what Windows does
    monkeypatch.setattr(files, "put", refuse)
    assert turn("Merge the other pull request too") is not None


def test_cli_report(pm, tmp_path):
    turn("Please merge my pull request", used=["github-pr-workflow"])
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    out = io.StringIO()
    assert cli.handle(parser.parse_args(["report", "--days", "7"]), out=out) == 0
    text = out.getvalue()
    assert "Polymetis report, last 7 days: 1 session, 1 turn." in text
    assert "Most loaded skills: github-pr-workflow 1." in text
    assert text.endswith(f"Log: {tmp_path / 'data' / log.NAME}\n")


def test_cli_report_prints_its_numbers_as_json(pm, tmp_path):
    turn("Please merge my pull request", used=["github-pr-workflow"])
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    out = io.StringIO()
    assert cli.handle(parser.parse_args(["report", "--days", "7", "--json"]), out=out) == 0
    data = json.loads(out.getvalue())
    assert (data["days"], data["sessions"], data["turns"]) == (7, 1, 1)
    assert data["most_loaded"] == {"github-pr-workflow": 1} and data["log"] == str(tmp_path / "data" / log.NAME)


def test_cli_report_reads_the_log_when_its_older_file_cannot_be_read(pm, tmp_path):
    turn("Please merge my pull request")
    (tmp_path / "data" / (log.NAME + ".1")).mkdir()  # unreadable as a file on every system
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    out = io.StringIO()
    assert cli.handle(parser.parse_args(["report"]), out=out) == 0
    assert "1 session, 1 turn." in out.getvalue()


def test_cli_report_says_when_it_cannot_read_the_log(pm, tmp_path):
    (tmp_path / "data" / log.NAME).mkdir(parents=True)  # unreadable as a file on every system
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    out = io.StringIO()
    assert cli.handle(parser.parse_args(["report"]), out=out) == 1
    assert "cannot read its log" in out.getvalue()
    out = io.StringIO()
    assert cli.handle(parser.parse_args(["report", "--json"]), out=out) == 1
    problem = json.loads(out.getvalue())
    assert "cannot read its log" in problem["error"] and problem["log"] == str(tmp_path / "data" / log.NAME)


@pytest.mark.parametrize("days", ["0", "-1", "9" * 400])
def test_cli_report_needs_a_sensible_number_of_days(days):
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["report", "--days", days])


NO_SKILLS = "You are Hermes, an assistant.\n\n## Memory\nThe user likes short answers."  # as with skills off


def test_a_session_whose_requests_have_no_index_drops_the_level_from_its_platform(pm, tmp_path):
    pm["apply"] = ["tips"]
    turn("Please merge my pull request")  # the platform's last index now has skills
    first = turn("Merge the other pull request too", session="s2", system=NO_SKILLS)
    later = turn("And merge the third pull request", session="s2", system=NO_SKILLS)
    assert first is not None and later is None  # only its first turn, ranked before its first request
    assert [(r["level"], r["level_reason"], r["chosen"]) for r in records(tmp_path)[1:]] == \
        [("none", "no_index", []), ("none", "no_index", [])]


def test_a_session_without_any_index_is_logged_as_having_none(pm, tmp_path):
    turn("Please merge my pull request", system=NO_SKILLS)
    assert (records(tmp_path)[0]["level"], records(tmp_path)[0]["level_reason"]) == ("none", "no_index")


NO_SKILL_TOOLS = [t for t in TOOLS if shape.tool_name(t) not in shape.SKILL_TOOLS]


@pytest.mark.parametrize("tools", [NO_SKILL_TOOLS, [], None])
def test_a_skills_section_in_a_request_without_skill_tools_is_no_index(pm, tmp_path, tools):
    # with skills off, such a section comes from a context file or memory: Hermes adds its own only with a skill tool
    turn("Please merge my pull request", tools=tools)
    rec = records(tmp_path)[0]
    assert (rec["level"], rec["level_reason"], rec["offered_skills"]) == ("none", "no_index", 0)


@pytest.mark.parametrize("tools", [
    NO_SKILL_TOOLS[:3] + [{"_truncated_items": 40}],  # Hermes cut the list short
    [{"functionDeclarations": [{"name": "terminal"}]}],  # names in a form Polymetis does not read
    [{"functionDeclarations": [{"name": "skill_view"}]}] + NO_SKILL_TOOLS[:2],  # a skill tool among them
])
def test_the_index_stays_when_the_tools_cannot_tell(pm, tmp_path, tools):
    turn("Please merge my pull request", tools=tools)
    assert (records(tmp_path)[0]["level"], records(tmp_path)[0]["level_reason"]) == ("lean", "match")


def test_a_platform_level_stays_in_a_session_without_an_index(pm, tmp_path):
    pm["platform_levels"] = {"cli": "full"}
    turn("Please merge my pull request", system=NO_SKILLS)
    assert (records(tmp_path)[0]["level"], records(tmp_path)[0]["level_reason"]) == ("full", "platform:cli")


def test_a_line_whose_chat_is_not_text_stays_out_of_the_report(pm, tmp_path):
    turn("Please merge my pull request")
    with open(tmp_path / "data" / log.NAME, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({**records(tmp_path)[0], "chat": ["not", "text"]}) + "\n")
    assert "1 session, 1 turn." in report.render(log.read(tmp_path / "data" / log.NAME))


def test_tokens_come_from_hermes_usage_when_it_cut_the_response_short(pm, tmp_path):
    start("Please merge my pull request")
    hooks.on_pre_api_request(session_id="s1", platform="cli", model="m", provider="p", system_prompt=INDEX,
                             request_messages=messages("Please merge my pull request"),
                             request={"method": "POST", "body": {"model": "m", "tools": TOOLS}})
    hooks.on_post_api_request(session_id="s1", response_model="m", response={"_truncated": True, "preview": "{"},
                              usage={"prompt_tokens": 100, "output_tokens": 20, "total_tokens": 120})
    hooks.on_session_end(session_id="s1", completed=True, interrupted=False)
    assert (records(tmp_path)[0]["tokens_in"], records(tmp_path)[0]["tokens_out"]) == (100, 20)


def test_every_profile_keeps_its_own_router_hook(tmp_path, monkeypatch):
    # Hermes loads the plugin once per profile, under a module name of its own for every profile after the first
    root = Path(polymetis.__file__).parent
    spec = importlib.util.spec_from_file_location("polymetis__home_x", root / "__init__.py",
                                                  submodule_search_locations=[str(root)])
    other = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(other)
        for name in ("_get_config", "_data_dir", "_settings", "_problems", "ablation_ready", "loaded_at"):
            monkeypatch.setattr(hooks, name, getattr(hooks, name))
        mine, theirs = FakeCtx(tmp_path / "a"), FakeCtx(tmp_path / "b")
        polymetis.register(mine)
        other.register(theirs)
        local = sys.modules["polytropos_router_hooks"].local_request
        assert local["polymetis"] is hooks.shape_local and local["polymetis__home_x"] is other.hooks.shape_local
        for fn in theirs.unload:
            fn()
        assert local["polymetis"] is hooks.shape_local and "polymetis__home_x" not in local
        for fn in mine.unload:
            fn()
        assert "polymetis" not in local
    finally:
        for name in [n for n in sys.modules if n == spec.name or n.startswith(spec.name + ".")]:
            del sys.modules[name]
