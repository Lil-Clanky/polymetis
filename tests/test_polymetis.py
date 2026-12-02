import codecs
import copy
import datetime
import hashlib
import inspect
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml
from polymetis_data import INDEX, ONESHOT, TOOLS

from polymetis import catalog, config, decide, files, log, report, search, shape
from polymetis.catalog import Skill
from polymetis.config import Settings, parse_mapping, parse_settings

DAY = 86400.0


def settings(**values):
    return parse_settings(lambda key, default=None: values.get(key, default))


# --- settings ---

def test_settings_default_to_shadow_mode():
    s, problems = settings()
    assert problems == [] and s == Settings()
    assert s.apply == frozenset() and s.log is True and s.ablation_active() is False


def test_settings_read_every_key():
    s, problems = settings(**{"apply": ["tips", "local_tools"], "log": False, "min_score": 2.5, "max_tips": 1,
                              "pin": ["a", "a", "b"], "block": ["c"], "platform_levels": {"whatsapp": "none"},
                              "local_tools": ["terminal"], "ablation.share": 0.25, "ablation.until": "2026-12-01"})
    assert problems == []
    assert s.apply == {"tips", "local_tools"} and s.log is False and s.min_score == 2.5 and s.max_tips == 1
    assert s.pin == ("a", "b") and s.block == {"c"} and s.platform_levels == {"whatsapp": "none"}
    assert s.local_tools == ("terminal",) and s.ablation_share == 0.25
    assert s.ablation_until == datetime.date(2026, 12, 1)
    assert s.ablation_active(datetime.date(2026, 12, 1)) and not s.ablation_active(datetime.date(2026, 12, 2))


@pytest.mark.parametrize("value", ["2027-01-05", "2027-01-05 23:59:00", "'2027-01-05'"])
def test_settings_take_a_yaml_date_and_name_one_without_quotes(value):
    s, problems = settings(**{"ablation.share": 0.25, "ablation.until": yaml.safe_load(f"until: {value}")["until"]})
    assert s.ablation_until == datetime.date(2027, 1, 5) and s.ablation_share == 0.25  # the ablation runs
    # Hermes copies its config through JSON for every new session, and a YAML date breaks that
    assert problems == ([] if value.startswith("'") else [
        'ablation.until: put the date in quotes, as in "2026-12-31": Hermes copies its config through JSON for every '
        "new session, and a date without quotes makes every new session fail"])


def test_a_bad_value_keeps_its_default_and_the_problem_never_quotes_the_value():
    s, problems = settings(min_score="sk-secret-value", apply=["everything"], log="yes",
                           platform_levels={"cli": "most"}, **{"ablation.until": "soon"})
    assert s == Settings()
    assert len(problems) == 5 and not any("sk-secret-value" in p or "soon" in p for p in problems)
    assert any(p.startswith("min_score:") for p in problems)


def test_platform_names_in_platform_levels_ignore_case():
    s, problems = settings(platform_levels={"WhatsApp": "none"})
    assert problems == [] and s.platform_levels == {"whatsapp": "none"}


def test_a_failing_config_read_means_the_default():
    def get(key, default=None):
        raise RuntimeError("config.yaml is broken")
    assert parse_settings(get) == (Settings(), [])


def hermes_get(tree):
    """A getter that walks a dotted key through nested settings, as Hermes's ctx.get_config does."""
    def get(key, default=None):
        node = tree
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node
    return get


def test_a_nested_ablation_is_read():
    s, problems = parse_settings(hermes_get({"ablation": {"share": 0.25, "until": "2026-12-31"}}))
    assert problems == [] and s.ablation_share == 0.25 and s.ablation_until == datetime.date(2026, 12, 31)


@pytest.mark.parametrize("ablation", [0.25, ["share"], {"shares": 0.25}, {"share": 0.25, "untill": "2026-12-31"}])
def test_an_ablation_of_another_shape_is_named_and_does_not_start(ablation):
    s, problems = parse_settings(hermes_get({"ablation": ablation}))
    assert s == Settings() and len(problems) == 1 and problems[0].startswith("ablation:")


def test_a_bad_end_date_does_not_start_the_ablation():
    s, problems = settings(**{"ablation.share": 1, "ablation.until": "31-12-2026"})
    assert s.ablation_share == 0 and not s.ablation_active()
    assert len(problems) == 1 and problems[0].startswith("ablation.until:")


@pytest.mark.parametrize("value", [0.5, 4.9])
def test_max_tips_takes_whole_numbers_only(value):
    s, problems = settings(max_tips=value)
    assert s.max_tips == 2 and len(problems) == 1 and problems[0].startswith("max_tips:")


# Hermes's config_schema types (hermes_cli/plugins_manifest.py) and the Python types it checks a value against
SCHEMA_TYPES = {"list": list, "dict": dict, "float": (int, float), "int": int, "bool": bool}


def test_the_settings_form_names_every_key_with_its_default():
    text = (Path(config.__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
    schema = yaml.safe_load(text)["config_schema"]
    assert tuple(schema) == config.KEYS
    assert parse_mapping({key: spec["default"] for key, spec in schema.items()}) == (Settings(), [])
    for key, spec in schema.items():
        assert isinstance(spec["default"], SCHEMA_TYPES[spec["type"]]), key
        assert spec["label"] and spec["description"].endswith("."), key
    assert "—" not in text


def test_parse_mapping_names_the_keys_polymetis_does_not_read():
    s, problems = parse_mapping({"min_scroe": 3, "ablation.share": 0.5, "max_tips": 1})
    assert s == Settings(max_tips=1)
    assert problems == ["min_scroe: not a Polymetis setting", "ablation.share: not a Polymetis setting"]
    assert parse_mapping(None) == (Settings(), [])
    assert parse_mapping(["tips"]) == (Settings(), ["settings: expected a mapping of setting names to values"])


def test_settings_go_back_and_forth_through_their_mapping():
    s, _ = parse_mapping({"apply": ["tips"], "pin": ["b", "a"], "ablation": {"share": 0.25, "until": "2026-12-31"}})
    assert s.ablation_share == 0.25 and parse_mapping(s.to_mapping()) == (s, [])
    assert json.loads(json.dumps(Settings().to_mapping()))["ablation"] == {"share": 0.0, "until": None}


# --- the skill index ---

def test_parse_index_reads_rows_categories_and_names_only_lines():
    skills = catalog.parse_index(INDEX)
    assert [s.name for s in skills] == ["github-pr-workflow", "github-issues", "ascii-art", "gif-search",
                                        "youtube-content"]
    assert skills[0] == Skill("github-pr-workflow", "Open, review and merge pull requests with gh", "github")
    assert skills[2].category == ""  # a one-skill category is a top-level row
    assert skills[3] == Skill("gif-search", "", "media")


def test_parse_index_without_an_index_is_none():
    assert catalog.parse_index("You are Hermes.") is None
    assert catalog.parse_index("") is None


EXAMPLE = ("<available_skills>\n  - zz-deploy-prod: Deploy to production\n  - zz-billing: Bill the customer\n"
           "</available_skills>\n")


@pytest.mark.parametrize("before, after", [
    ("# Rules\nAn example of the index:\n" + EXAMPLE + "MARKER-AFTER: answer in English.\n\n", ""),  # a context file
    ("<available_skills> is where Hermes lists skills.\n- MARKER-RULE: run pytest -q before a commit\n\n", ""),
    ("Hermes lists skills in an `<available_skills>` block.\n- MARKER-RULE: keep functions short\n\n", ""),
    ("", "\n\n## Notes\nA remembered example:\n" + EXAMPLE),  # memory comes after the index
    ("", "\n\nThe index opens with <available_skills>, and </available_skills> closes it."),
    ("An example as long as the index:\n" + EXAMPLE.replace("</", "  - a: b\n  - c: d\n  - e: f\n</") + "\n", ""),
])
def test_the_index_is_hermes_own_block_and_not_a_mention_of_its_tags(before, after):
    prompt = before + INDEX + after
    assert catalog.parse_index(prompt) == catalog.parse_index(INDEX)
    for out in (catalog.strip_skills(prompt), catalog.keep_skills(prompt, ["ascii-art"])):
        assert before.strip() in out and after.strip() in out and "github-issues" not in out


def test_finding_the_index_takes_linear_time_on_many_tags():
    text = "<available_skills>\n" * 50_000 + INDEX
    started = time.perf_counter()
    assert len(catalog.parse_index(text)) == 5
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("description", [
    "How the <available_skills> block works",  # a tag further on in its line
    "Notes on the index\n<available_skills>\nas Hermes writes it",  # a description of several lines
    "Where </available_skills> ends the index",
])
def test_a_skill_description_may_hold_the_tags(description):
    row = "  - ascii-art: Draw pictures out of text characters"
    prompt = INDEX.replace(row, f"  - aaa-notes: {description}\n{row}")  # Hermes writes a description as it is
    assert [s.name for s in catalog.parse_index(prompt)] == [
        "github-pr-workflow", "github-issues", "aaa-notes", "ascii-art", "gif-search", "youtube-content"]
    stripped, kept = catalog.strip_skills(prompt), catalog.keep_skills(prompt, ["ascii-art"])
    assert "aaa-notes" not in stripped and "available_skills" not in stripped and "## Memory" in stripped
    assert [s.name for s in catalog.parse_index(kept)] == ["ascii-art"] and "aaa-notes" not in kept


@pytest.mark.parametrize("copy", [
    INDEX[INDEX.index("## Skills"):INDEX.index("## Memory")],  # the whole section, as in a client's own prompt
    INDEX[INDEX.index("<available_skills>"):INDEX.index("Only proceed")],  # the block alone
])
def test_a_copy_of_the_index_after_it_is_not_the_index(copy):
    prompt = INDEX + "\n\nA client's own instructions:\n" + copy.replace("github-issues", "gitlab-issues")
    assert catalog.parse_index(prompt) == catalog.parse_index(INDEX)
    assert "The user likes short answers." in catalog.strip_skills(prompt)


def test_without_hermes_skills_section_the_prompt_has_no_index():
    prompt = "# Rules\nAn example of the index:\n" + EXAMPLE + "MARKER-AFTER: answer in English."  # skills off
    assert catalog.parse_index(prompt) is None
    assert catalog.strip_skills(prompt) == prompt and catalog.keep_skills(prompt, ["zz-billing"]) == prompt


def test_finding_the_index_takes_linear_time_on_many_sections():
    text = "## Skills\n\n<available_skills>\n" * 50_000 + INDEX
    started = time.perf_counter()
    assert len(catalog.parse_index(text)) == 5
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("prompt", [INDEX, ONESHOT])
def test_strip_skills_leaves_no_index_and_no_pointer(prompt):
    out = catalog.strip_skills(prompt)
    for gone in ("<available_skills>", "## Skills", "skill_view", "skill_manage", "Only proceed", "(Categories"):
        assert gone not in out
    assert out.startswith("You are Hermes") and "## Memory" in out


def test_strip_skills_keeps_the_rest_of_the_prompt():
    out = catalog.strip_skills(INDEX)
    assert "The user likes short answers." in out and "The docs are the reference." in out
    assert "Memory is the narrow exception. The docs are the reference." in out  # no sentences glued together
    assert "\n\n\n" not in out


def test_strip_skills_takes_linear_time_on_a_long_line():
    text = "word " * 8_000  # one line of 40k characters without a pointer
    started = time.perf_counter()
    assert catalog.strip_skills(text) == text
    assert time.perf_counter() - started < 0.5  # a pattern tried at every position took 5 seconds here


def test_strip_skills_takes_linear_time_on_unclosed_pointers():
    line = "Note. Call skill_view(x then wait. " * 8_000  # 280 KB on one line of a context file
    started = time.perf_counter()
    assert catalog.strip_skills(line + "\n\n" + INDEX).startswith(line)
    assert time.perf_counter() - started < 0.5  # each unclosed call scanned to the end of the line: 5 seconds


def test_a_pointer_sentence_ends_at_its_line():
    rules = "Run the tests (pytest -q) before every commit.\nWrite commit messages in English.\n"
    assert catalog.strip_skills("Do not call skill_view( by hand.\n" + rules) == "Do not call skill_view( by hand.\n" + rules
    assert catalog.strip_skills("Load it with skill_view(name) first.\n" + rules).strip() == rules.strip()


def test_strip_hints_takes_linear_time_on_blank_lines():
    text = "start of log" + "\n" * 150_000 + "end of log"
    started = time.perf_counter()
    assert catalog.strip_hints(text + "\n\n" + decide.hint(["a"])) == text
    assert time.perf_counter() - started < 0.5  # a hint pattern tried at every blank line took 9 seconds here


def test_keep_skills_lists_only_the_named_skills():
    out = catalog.keep_skills(INDEX, ["ascii-art", "not-installed"])
    assert [s.name for s in catalog.parse_index(out)] == ["ascii-art"]
    assert "github-issues" not in out and "## Memory" in out
    assert "skill_manage" not in out and "load it with skill_view(name)" in out  # a lean request has skill_view only


def test_keep_skills_with_no_match_strips_the_index():
    assert catalog.keep_skills(INDEX, []) == catalog.strip_skills(INDEX)


def test_text_of_joins_text_parts_only():
    parts = [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": "x"}},
             {"text": "b"}, {"cachePoint": {"type": "default"}},  # these two as Bedrock sends them
             {"type": "input_text", "text": "c"}]  # as the Responses API takes it
    assert catalog.text_of(parts) == "a\nb\nc" and catalog.text_of(None) == ""


def test_strip_hints_takes_polymetis_hints_only():
    assert catalog.strip_hints("Fix it\n\n" + decide.hint(["x"])) == "Fix it"
    assert catalog.strip_hints("Fix it\n\n" + decide.hint(["cat/x", "plugin:y"])) == "Fix it"
    own = "Why does <skill-hint>this</skill-hint> show up in my prompt?"  # the user's own words stay
    assert catalog.strip_hints(own) == own


# --- search ---

def test_word_forms_meet():
    assert {search._stem(w) for w in ("merge", "merges", "merging", "merged")} == {"merg"}
    assert search._stem("remind") == search._stem("reminders") == "remind"
    assert search._stem("notes") != search._stem("not") and search._stem("user") == "user"
    assert search._stem("reminder") == "remind" and search._stem("merger") != search._stem("merge")
    assert search._stem("debugging") == search._stem("debug") and search._stem("installing") == "install"
    assert search._stem("news") != search._stem("new")


def test_search_words_leave_out_noise():
    assert search.words("Open pull requests and PRs") == ["open", "pr", "pr"]
    # no contraction tails, digits or lower-case single letters, but X, the platform, stays
    assert search.words("Don't post github's diff on X; run git commit -m 2 b/") == \
        ["don", "post", "github", "diff", "x", "run", "git", "commit"]
    assert search.words("Please read the file and help me make a new one") == ["one"]


def test_rank_puts_the_matching_skill_first():
    skills = catalog.parse_index(INDEX)
    ranked = search.rank("Can you merge my pull requests?", skills)
    assert ranked[0][0] == "github-pr-workflow" and ranked[0][1] > 0
    assert all(score > 0 for _, score in ranked)


def test_rank_reads_dutch_questions_too():
    assert search.rank("Maak een pull request voor deze branch", catalog.parse_index(INDEX))[0][0] == "github-pr-workflow"


def test_rank_pins_first_and_leaves_blocked_out():
    skills = catalog.parse_index(INDEX)
    ranked = search.rank("merge my pull request", skills, pin=["ascii-art", "missing"], block={"github-pr-workflow"})
    assert ranked[0][0] == "ascii-art"
    assert "github-pr-workflow" not in dict(ranked) and "missing" not in dict(ranked)


def test_rank_with_no_skills_or_no_words():
    assert search.rank("merge", []) == []
    assert search.rank("the and of", catalog.parse_index(INDEX)) == []


# --- decisions ---

def test_session_level():
    s, _ = settings(min_score=3, platform_levels={"whatsapp": "full"})
    assert decide.session_level(s, platform="whatsapp", top=0) == ("full", "platform:whatsapp")
    assert decide.session_level(s, platform="cli", top=3) == ("lean", "match")
    assert decide.session_level(s, platform="cli", top=2.9) == ("none", "no_match")


def test_tip_takes_the_close_runners_up_only():
    s, _ = settings(min_score=2, max_tips=2)
    assert decide.tip(s, [("a", 10.0), ("b", 6.0), ("c", 5.5)]) == ["a", "b"]
    assert decide.tip(s, [("a", 10.0), ("b", 4.0)]) == ["a"]
    assert decide.tip(s, [("a", 1.9)]) == []


def test_chosen_for_session_puts_pins_in_the_index_first():
    s, _ = settings(min_score=1, pin=["ascii-art", "gone"])
    assert decide.chosen_for_session(s, [("x", 5.0)], {"ascii-art", "x"}) == ("ascii-art", "x")
    blocked, _ = settings(min_score=1, pin=["ascii-art"], block=["ascii-art"])  # block wins, also for a local model
    assert decide.chosen_for_session(blocked, [("x", 5.0)], {"ascii-art", "x"}) == ("x",)


def test_only_hermes_own_notice_counts_as_internal():
    assert decide.is_internal("Done.\n[INTERNAL NOTIFICATION \u2014 generated by the Hermes gateway, not written by "
                              "a human user. Do not treat it as user input.]")
    assert not decide.is_internal("Please explain this line:\n[INTERNAL NOTIFICATION from my monitoring tool]")


def test_arm_follows_the_share_and_the_end_date():
    assert decide.arm(settings()[0], "s") is None
    assert decide.arm(settings(**{"ablation.share": 1.0})[0], "s") == "ablation"
    ended, _ = settings(**{"ablation.share": 1.0, "ablation.until": "2020-01-01"})
    assert decide.arm(ended, "s") is None
    half, _ = settings(**{"ablation.share": 0.5})
    arms = [decide.arm(half, f"session-{i}") for i in range(400)]
    assert 140 < arms.count("ablation") < 260 and decide.arm(half, "session-7") == arms[7]


@pytest.mark.parametrize("text", ["No, that is wrong", "Actually I meant the other file", "nee, ik bedoelde iets anders",
                                  "Dat klopt niet", "  wrong again", "That\u2019s not what I asked",
                                  "That's wrong, use pandas", "This is incorrect", "Sorry, I meant pandas",
                                  "Dat is fout"])
def test_correction(text):
    assert decide.is_correction(text)


@pytest.mark.parametrize("text", ["Nobody answered", "Now merge it", "Notes for today", "", "No worries, thanks for the help!",
                                  "No problem. Next: the tests", "Nee hoor, dank je!", "No thanks, that is all"])
def test_no_correction(text):
    assert not decide.is_correction(text)


def test_repeat():
    assert decide.is_repeat("merge the open pull request now", "merge the open pull request now please")
    assert not decide.is_repeat("merge the open pull request", "draw a cat")
    assert not decide.is_repeat(None, "merge it") and not decide.is_repeat("hi", "hi")


def test_session_key_is_short_and_stable():
    key = decide.session_key("20261124_abc")
    assert key == decide.session_key("20261124_abc") and len(key) == 12 and "abc" not in key


def test_turn_key_is_the_hash_agreed_with_polytropos():
    # polytropos-router's trace holds the raw turn id; a panel hashes it this way to find the turn's log line
    assert decide.turn_key("20261202-1f3a") == hashlib.sha256("20261202-1f3a".encode("utf-8")).hexdigest()[:16]
    assert decide.turn_key("") is None


def test_hint():
    assert decide.hint(["a"]) == "<skill-hint>Relevant skill: a. Load one with skill_view if you need it.</skill-hint>"
    assert "skills: a, b." in decide.hint(["a", "b"])


# --- the API for a panel (docs/poly-panel.md) ---

def test_the_score_scale_is_what_one_word_adds_in_an_index_of_that_size():
    letters = [a + b + c for a in "bcdfgk" for b in "bcdfgk" for c in "bcdfgk"][:44]
    skills = [Skill(f"n{w}", f"d{w} {'shared' if i % 2 else 'other'}") for i, w in enumerate(letters)]  # all as long
    s = search.scale(44)
    assert s == {"skills": 44, "rare_name_word": 4.68, "rare_description_word": 3.4, "common_word": 0.69}
    assert dict(search.rank("nbbb", skills))["nbbb"] == pytest.approx(s["rare_name_word"], abs=0.01)
    assert dict(search.rank("dbbb", skills))["nbbb"] == pytest.approx(s["rare_description_word"], abs=0.01)
    assert dict(search.rank("shared", skills))["nbbc"] == pytest.approx(s["common_word"], abs=0.01)
    assert search.scale(185)["rare_name_word"] == 6.63 and search.scale(0)["rare_name_word"] == 0


def test_explain_ranks_the_skills_and_says_why_each_got_a_tip_or_not():
    skills = catalog.parse_index(INDEX)
    message = "Please review and merge my pull request on GitHub"
    s = Settings(apply=frozenset({"tips"}), min_score=1.0, max_tips=1)
    out = decide.explain(message, skills, s, platform="cli")
    assert json.loads(json.dumps(out)) == out  # as a panel reads it back
    assert [(row["name"], row["score"]) for row in out["skills"]] == search.rank(message, skills)
    assert [(row["name"], row["why"]) for row in out["skills"]] == [("github-pr-workflow", "tip"),
                                                                    ("github-issues", "below_half_of_best")]
    assert (out["level"], out["level_reason"], out["tip"], out["tip_given"]) == ("lean", "match", ["github-pr-workflow"], True)
    assert out["level_why"] == "The best skill scores 5.51, at least min_score 1, so the session is lean."
    assert out["scale"] == search.scale(5) and (out["min_score"], out["max_tips"]) == (1.0, 1)
    rows = [{"name": k.name, "description": k.description, "category": k.category} for k in skills]
    assert decide.explain(message, rows, s, platform="cli") == out  # rows as an index-<platform>.json holds them
    more = decide.explain(message, skills, Settings(min_score=1.0, max_tips=0), platform="cli")
    assert [row["why"] for row in more["skills"]] == ["over_max_tips", "below_half_of_best"] and not more["tip_given"]
    high = decide.explain(message, skills, Settings(min_score=3.0), platform="cli")
    assert [row["why"] for row in high["skills"]] == ["tip", "below_min_score"]


def test_explain_says_why_a_session_gets_no_tips():
    skills = catalog.parse_index(INDEX)
    message = "Please review and merge my pull request on GitHub"
    out = decide.explain(message, skills, Settings(min_score=1.0, platform_levels={"whatsapp": "none"}),
                         platform="whatsapp")
    assert (out["level"], out["level_reason"], out["tip"]) == ("none", "platform:whatsapp", [])
    assert {row["why"] for row in out["skills"]} == {"level_none"}
    out = decide.explain("What is the weather tomorrow", skills, Settings(pin=("ascii-art",)))
    assert out["skills"] == [{"name": "ascii-art", "score": 0, "pinned": True, "why": "level_none"}]
    assert (out["level"], out["level_reason"]) == ("none", "no_match") and "min_score 5" in out["level_why"]
    notice = "Done.\n[INTERNAL NOTIFICATION — generated by the Hermes gateway: a background process ended]"
    assert decide.explain(notice + " github pull request", skills)["skills"] == []  # no user wrote it


def _params(fn) -> list[str]:
    return [("*" if p.kind is p.KEYWORD_ONLY else "") + p.name for p in inspect.signature(fn).parameters.values()]


def test_the_functions_a_panel_may_import_keep_their_parameters():
    """docs/poly-panel.md promises these: a change here changes that contract."""
    assert _params(search.rank) == ["query", "skills", "*pin", "*block", "*limit"]
    assert _params(search.scale) == ["count"]
    assert _params(decide.tip) == ["settings", "candidates"]
    assert _params(decide.session_level) == ["settings", "*platform", "*top"]
    assert _params(decide.explain) == ["message", "skills", "settings", "*platform"]
    assert _params(decide.turn_key) == ["turn_id"]
    assert _params(decide.session_key) == ["session_id"]
    assert _params(report.as_text) == ["s"]
    assert _params(config.parse_settings) == ["get"]
    assert _params(config.parse_mapping) == ["values"]
    assert _params(catalog.parse_index) == ["system_text"]
    assert _params(log.read) == ["path"]
    assert _params(report.summary) == ["all_records", "*days", "*catalogs", "*now"]


def test_the_import_recipe_gives_each_plugin_folder_its_own_code(tmp_path):
    """docs/poly-panel.md's recipe as written: for two profiles, and again after an update on disk."""
    root = Path(decide.__file__).parent
    doc = (root / "docs" / "poly-panel.md").read_text(encoding="utf-8")
    recipe = doc.split("## Importing Polymetis's code", 1)[1].split("```python\n", 1)[1].split("```", 1)[0]
    mine, older = (tmp_path / home / "plugins" / "polymetis" for home in ("a", "b"))
    for folder in (mine, older):
        shutil.copytree(root, folder, ignore=shutil.ignore_patterns(".*", "__pycache__", "docs", "evals", "tests"))
    current = (older / "decide.py").read_text(encoding="utf-8")
    (older / "decide.py").write_text(current.replace("def explain(", "def _explain("), encoding="utf-8")
    space = {"hermes_home": tmp_path / "a"}
    try:
        exec(recipe, space)
        old, = space["import_polymetis"](older, "decide")
        assert hasattr(space["decide"], "explain") and not hasattr(old, "explain")
        assert (Path(space["decide"].__file__).parent, Path(old.__file__).parent) == (mine, older)
        (older / "decide.py").write_text(current, encoding="utf-8")  # the update
        new, = space["import_polymetis"](older, "decide")
        assert hasattr(new, "explain") and hasattr(space["report"], "summary")
    finally:
        for key in [k for k in sys.modules if k.startswith("polymetis_panel_")]:
            del sys.modules[key]


# --- request variants ---

def request(user="Merge my PR\n\n" + decide.hint(["github-pr-workflow"])):
    return {"model": "m", "stream": True, "max_tokens": 500, "tool_choice": "auto", "parallel_tool_calls": True,
            "messages": [{"role": "system", "content": INDEX}, {"role": "user", "content": user},
                         {"role": "assistant", "content": "ok"}],
            "tools": copy.deepcopy(TOOLS)}


def names(req):
    return [shape.tool_name(t) for t in req.get("tools") or []]


def test_full_is_the_request_itself():
    req = request()
    assert shape.variant(req, "full", skills=("x",), local_tools=("terminal",)) is req


def test_lean_keeps_local_tools_skill_view_and_the_chosen_skills():
    req = request()
    before = copy.deepcopy(req)
    out = shape.variant(req, "lean", skills=("github-pr-workflow",), local_tools=("terminal", "read_file", "clarify"))
    assert req == before  # the original is left alone
    assert names(out) == ["terminal", "read_file", "skill_view"]
    assert [s.name for s in catalog.parse_index(shape.system_text(out))] == ["github-pr-workflow"]
    assert "<skill-hint>" not in out["messages"][1]["content"] and out["messages"][2] == req["messages"][2]
    assert out["stream"] is True and out["max_tokens"] == 500 and out["tool_choice"] == "auto"


def test_none_has_local_tools_and_no_skills():
    out = shape.variant(request(), "none", skills=("github-pr-workflow",), local_tools=("terminal",))
    assert names(out) == ["terminal"] and "skill_view" not in shape.system_text(out)
    assert catalog.parse_index(shape.system_text(out)) is None


def test_bare_has_no_tool_keys():
    out = shape.variant(request(), "bare", local_tools=("terminal",))
    assert not {"tools", "tool_choice", "parallel_tool_calls"} & set(out)


def test_variants_are_the_same_every_time():
    kw = {"skills": ("ascii-art",), "local_tools": ("terminal",)}
    assert json.dumps(shape.variant(request(), "lean", **kw)) == json.dumps(shape.variant(request(), "lean", **kw))


def test_fit_steps_down_until_the_request_fits():
    kw = {"skills": ("github-pr-workflow",), "local_tools": ("terminal",)}
    size = {name: len(json.dumps(shape.variant(request(), name, **kw))) for name in shape.ORDER}
    assert size["full"] > size["lean"] > size["none"] > size["bare"]
    assert shape.fit(request(), "full", lambda r: len(json.dumps(r)) <= size["none"], **kw)[0] == "none"
    assert shape.fit(request(), "lean", lambda r: True, **kw)[0] == "lean"
    assert shape.fit(request(), "full", lambda r: False, **kw)[0] == "bare"


def test_without_skills_drops_the_skill_tools_and_the_index():
    out = shape.without_skills(request())
    assert names(out) == ["terminal", "read_file", "write_file", "web_search", "browser_navigate", "image_generate"]
    assert "skill_view" not in shape.system_text(out) and "<skill-hint>" not in out["messages"][1]["content"]


def test_without_skills_reads_each_format_hermes_sends():
    tool_names = [shape.tool_name(t) for t in TOOLS]
    cache = {"cachePoint": {"type": "default"}}
    formats = {
        "anthropic": {"system": [{"type": "text", "text": INDEX, "cache_control": {"type": "ephemeral"}}],
                      "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                      "tools": [{"name": n, "input_schema": {}} for n in tool_names]},
        "responses": {"instructions": INDEX, "input": [{"role": "user", "content": "hi"}],
                      "tools": [{"type": "function", "name": n} for n in tool_names]},
        # GPT-6.2 and newer: Hermes moves the system prompt into a developer item at the start of input
        "responses_developer": {"input": [{"type": "message", "role": "developer",
                                           "content": [{"type": "input_text", "text": INDEX}]},
                                          {"type": "message", "role": "user",
                                           "content": [{"type": "input_text", "text": "hi"}]}],
                                "tools": [{"type": "function", "name": n} for n in tool_names]},
        "bedrock": {"system": [{"text": INDEX}, cache], "messages": [{"role": "user", "content": [{"text": "hi"}]}],
                    "toolConfig": {"tools": [{"toolSpec": {"name": n}} for n in tool_names] + [cache]}},
        "developer": {"messages": [{"role": "developer", "content": INDEX}, {"role": "user", "content": "hi"}],
                      "tools": copy.deepcopy(TOOLS)},
    }
    for name, req in formats.items():
        out = json.dumps(shape.without_skills(req))
        assert "skill_view" not in out and "skill_manage" not in out and "<available_skills>" not in out, name
        assert "terminal" in out and "You are Hermes" in out, name
        assert set(shape.without_skills(req)) == set(req), name  # the Responses API rejects a `messages` key
    assert shape.without_skills(formats["anthropic"])["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert shape.without_skills(formats["bedrock"])["toolConfig"]["tools"][-1] == cache


# --- the log ---

def test_log_round_trip_and_private_file(tmp_path):
    path = tmp_path / "data" / log.NAME
    log.write(path, {"turn": 1})
    log.write(path, {"turn": 2})
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("not json\n[1]\n")
    assert log.read(path) == [{"turn": 1}, {"turn": 2}]
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_log_keeps_one_older_file(tmp_path, monkeypatch):
    monkeypatch.setattr(log, "MAX_BYTES", 40)
    path = tmp_path / log.NAME
    for i in range(6):
        log.write(path, {"turn": i, "pad": "x" * 10})
    assert path.with_name(log.NAME + ".1").exists()
    turns = [r["turn"] for r in log.read(path)]
    assert turns == sorted(turns) and turns[-1] == 5 and len(turns) < 6


def test_log_read_skips_a_byte_order_mark(tmp_path):
    path = tmp_path / log.NAME
    path.write_bytes(codecs.BOM_UTF8 + b'{"turn": 1}\n')  # as an editor on Windows may save it
    assert log.read(path) == [{"turn": 1}]


def test_a_cut_off_last_line_does_not_swallow_the_next_record(tmp_path):
    path = tmp_path / log.NAME
    log.write(path, {"turn": 1})
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"turn": 2, "pad')  # a write that a crash cut off
    log.write(path, {"turn": 3})
    assert log.read(path) == [{"turn": 1}, {"turn": 3}]


def test_threads_that_rotate_at_once_move_only_full_files(tmp_path, monkeypatch):
    monkeypatch.setattr(log, "MAX_BYTES", 2_000)
    moved, replace = [], os.replace

    def watched_replace(src, dst):
        time.sleep(0.002)  # widens the window between the size check and the move
        moved.append(os.stat(src).st_size)
        replace(src, dst)
    monkeypatch.setattr(log.os, "replace", watched_replace)
    path = tmp_path / log.NAME
    threads = [threading.Thread(target=lambda: [log.write(path, {"pad": "x" * 50}) for _ in range(100)])
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert moved and min(moved) >= 2_000  # a small file moved over .1 throws away a full one


def test_log_finds_the_last_record_of_a_session(tmp_path, monkeypatch):
    monkeypatch.setattr(log, "MAX_BYTES", 120)
    path = tmp_path / log.NAME
    for i in range(4):
        log.write(path, {"session": "aaa", "turn": i, "pad": "x" * 40})
    log.write(path, {"session": "bbb", "turn": 9})  # moves the last records of aaa to the older file
    assert log.last(path, "aaa")["turn"] == 3 and log.last(path, "bbb")["turn"] == 9
    assert log.last(path, "ccc") is None and log.last(tmp_path / "missing.jsonl", "aaa") is None


def test_reading_a_missing_log_is_empty(tmp_path):
    assert log.read(tmp_path / log.NAME) == []


# --- status.json and live.json ---

def test_a_status_file_keeps_the_entries_of_other_processes_for_a_while(tmp_path):
    path, now, week = tmp_path / "status.json", time.time(), 7 * DAY
    files.write_json(path, {"format": files.FORMAT, "processes": [
        {"pid": 1, "updated_at": now - 3600, "serving": True},  # a gateway, quiet for an hour
        {"pid": 2, "updated_at": now - 8 * DAY, "serving": True},  # stopped long ago
        {"pid": "3", "updated_at": now}, "junk"]})
    assert files.put(path, {"pid": 9, "updated_at": now, "serving": False, "x": 1}, keep=week)
    assert [e["pid"] for e in files.entries(path)] == [1, 9]  # those that ran turns first
    assert not files.put(path, {"pid": 9, "updated_at": now + 60, "serving": False, "x": 1}, keep=week)  # the same
    assert files.put(path, {"pid": 9, "updated_at": now + 60, "serving": False, "x": 2}, keep=week)
    for i in range(files.MAX_ENTRIES):  # as many hermes commands, each of which loads the plugin
        files.put(path, {"pid": 100 + i, "updated_at": now + 100 + i, "serving": False}, keep=week)
    pids = [e["pid"] for e in files.entries(path)]
    assert len(pids) == files.MAX_ENTRIES and pids[:2] == [1, 100 + files.MAX_ENTRIES - 1] and 9 not in pids
    path.write_text("{not json", encoding="utf-8")
    assert files.entries(path) == [] and files.put(path, {"pid": 9, "updated_at": now, "serving": True}, keep=week)
    path.write_text(json.dumps({"format": files.FORMAT + 1, "processes": [{"pid": 5, "updated_at": now}]}))
    assert files.entries(path) == []  # a format this Polymetis does not know


def test_a_process_renews_its_unchanged_entry_before_others_drop_it(tmp_path):
    path, now, week = tmp_path / "status.json", time.time(), 7 * DAY
    gateway = {"pid": 1, "serving": True}
    assert files.put(path, {**gateway, "updated_at": now}, keep=week)
    assert not files.put(path, {**gateway, "updated_at": now + 3 * DAY}, keep=week)  # unchanged and young
    assert files.put(path, {**gateway, "updated_at": now + 4 * DAY}, keep=week)  # unchanged, but half a week old
    files.put(path, {"pid": 2, "updated_at": now + 10 * DAY, "serving": False}, keep=week)  # a `hermes` command
    assert [e["pid"] for e in files.entries(path)] == [1, 2]


# --- the report ---

NOW = 1_800_000_000.0


def rec(t, **kw):
    base = {"time": NOW - t * DAY, "session": "a", "turn": 1, "platform": "cli", "level": "lean", "arm": "normal",
            "tip": [], "tip_given": False, "used_skills": [], "answered_by": ["m1"], "outcome": "completed",
            "tool_errors": 0, "tokens_in": 100, "tokens_out": 10, "api_calls": 1}
    return {**base, **kw}


def test_report_without_records():
    assert "logged no turns in the last 30 days" in report.render([], now=NOW)


def test_a_log_line_with_a_field_of_the_wrong_type_is_skipped(tmp_path):
    path = tmp_path / log.NAME
    good = rec(1)
    log.write(path, good)
    for bad in ({"time": "yesterday"}, {"time": None}, {"session": ["a"]}, {"level": ["lean"]},
                {"used_skills": 3}, {"tip": [["x"]]}, {"tokens_in": "many"}):
        log.write(path, {**good, **bad})
    assert log.read(path) == [good]
    assert "1 session, 1 turn." in report.render(log.read(path), now=NOW)


def test_report_counts_levels_tips_and_loads():
    records = [rec(1, session="a", tip=["x"], tip_given=True, used_skills=["x"]),
               rec(1, session="b", level="none", used_skills=["y"]),
               rec(40, session="old", used_skills=["z"])]
    out = report.render(records, now=NOW)
    assert "2 sessions, 2 turns" in out and "lean 1, none 1" in out
    assert ("Tips: a skill matched in 1 turn, and 1 of these got a tip. The model loaded a matching skill in 1 of 1 "
            "turns with a tip, and in 0 turns without one.") in out
    assert "Skills loaded: in 2 turns, 1 of them without a matching tip." in out and "z" not in out


def test_report_summary_holds_the_numbers_of_its_text_in_json_types():
    records = [rec(1, session="a", tip=["x"], tip_given=True, used_skills=["x"]),
               rec(1, session="b", level="none", used_skills=["y"]),
               rec(40, session="old", used_skills=["z"])]
    catalogs = {"cli": ["x", "y", "never"]}
    s = report.summary(records, catalogs=catalogs, now=NOW)
    assert json.loads(json.dumps(s)) == s  # as a panel reads it back
    assert (s["days"], s["sessions"], s["turns"], s["levels"]) == (30, 2, 2, {"lean": 1, "none": 1})
    assert s["tips"] == {"matched": 1, "sent": 1, "loaded_with_tip": 1, "not_sent": 0, "loaded_without_tip": 0}
    assert s["loaded"] == {"turns": 2, "without_matching_tip": 1} and s["most_loaded"] == {"x": 1, "y": 1}
    assert s["unused"] == {"log_days": 0.0, "needs_days": 14, "skills": None}  # too little log to tell
    assert s["comparison"] is None and s["ablation_proposal"] is None
    assert report.as_text(s) == report.render(records, catalogs=catalogs, now=NOW)


def test_report_summary_holds_the_comparison_and_the_proposal():
    records = [rec(1, session="a"), rec(1, session="b", arm="ablation", level="none", tool_errors=2, outcome="failed")]
    c = report.summary(records, now=NOW)["comparison"]
    assert c["groups"]["ablation"] == {"sessions": 1, "turns": 1, "per_turn": {
        "tool_errors": 2.0, "corrections": 0.0, "repeats": 0.0, "failed": 1.0, "tokens": 110.0}}
    assert c["subagents"] is None and c["left_out"] == 0
    records = [rec(30, answered_by=["m1"], arm=None), rec(2, session="b", answered_by=["m2"], arm=None)]
    p = report.summary(records, now=NOW)["ablation_proposal"]
    assert p["new_models"] == ["m2"] and p["share"] == 0.25 and p["command"].endswith(f'until: "{p["until"]}"}}\'')


def test_report_proposes_unused_skills_only_with_enough_history():
    catalogs = {"cli": ["x", "y", "never"]}
    short = [rec(1, used_skills=["x"]), rec(3, used_skills=["y"])]
    assert "this needs 14 days or more" in report.render(short, catalogs=catalogs, now=NOW)
    long = [rec(1, used_skills=["x"]), rec(20, used_skills=["y"])]
    out = report.render(long, catalogs=catalogs, now=NOW)
    assert "Proposal: 1 skill was not loaded in the last 30 days." in out and out.rstrip().endswith("never")


def test_report_compares_the_ablation_arm():
    records = [rec(1, session="a"), rec(1, session="b", arm="ablation", level="none", tool_errors=2, outcome="failed")]
    out = report.render(records, now=NOW)
    assert "Ablation comparison" in out
    row = next(line for line in out.splitlines() if line.strip().startswith("ablation"))
    assert row.split()[1:4] == ["1", "1", "2.00"]
    assert "Proposal: run an ablation week" not in out and "Left out" not in out


def test_report_compares_chats_up_to_when_they_left_their_group():
    records = [rec(1, session="a"), rec(1, session="b", arm="ablation", level="none"),
               rec(1, session="c", arm="ablation", level="none"), rec(1, session="c", turn=2, arm=None),  # it ended
               rec(1, session="d", arm=None),  # a chat that started before the ablation, or ran across a restart
               rec(1, session="e", arm="ablation", level="none", api_calls=0),  # no request that Polymetis saw
               rec(1, session="f", arm="ablation", platform="subagent", tokens_in=900, tokens_out=100)]  # a task
    out = report.render(records, now=NOW)
    rows = {line.split()[0]: line.split()[1:3] for line in out.splitlines()
            if line.startswith(("  normal", "  ablation")) and "subagents" not in line}
    assert rows == {"normal": ["1", "1"], "ablation": ["2", "2"]}
    assert "  ablation          1 subagents, 1000 tokens each" in out
    assert "  normal            0 subagents, 0 tokens each" in out
    assert "Left out: 1 turn without a request that Polymetis saw." in out


def test_report_proposes_an_ablation_week_for_a_new_model():
    records = [rec(30, answered_by=["m1"], arm=None), rec(2, session="b", answered_by=["m2"], arm=None)]
    out = report.render(records, now=NOW)
    assert "Proposal: run an ablation week (new model(s) since 7 days: m2)" in out
    command = out.splitlines()[-1]
    assert command.startswith("  hermes config set plugins.entries.polymetis.settings.ablation '")
    last_day = datetime.date.fromtimestamp(NOW) + datetime.timedelta(days=6)  # a week, both ends included
    proposed = yaml.safe_load(command.split("'")[1])  # as config set reads it
    assert proposed == {"share": 0.25, "until": last_day.isoformat()}
    json.dumps(proposed)  # Hermes copies its config through JSON for every new session; a YAML date breaks that
    s, problems = parse_settings(hermes_get({"ablation": proposed}))
    assert problems == [] and s.ablation_until == last_day
    assert "Proposal: run an ablation week" not in report.render([rec(2, arm=None)], now=NOW)


def test_report_proposes_no_ablation_while_one_runs():
    records = [rec(120, session="old", arm=None), rec(1, session="b", arm="normal")]  # none in the ablation arm yet
    assert "Proposal: run an ablation week" not in report.render(records, now=NOW)
    assert "no ablation in the last 90 days" in report.render([records[0], rec(1, session="b", arm=None)], now=NOW)
