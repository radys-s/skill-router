"""Unit tests for scripts/skill_router.py.

Standard library only (unittest and friends), Python 3.9+ compatible.
Every test builds its own fixtures inside a fresh temporary directory and points
HOME, XDG_CONFIG_HOME, XDG_STATE_HOME and CLAUDE_PLUGIN_DATA at that directory,
so the real home directory is never read. Subprocess calls get those variables
through env; in-process calls get them through mock.patch.dict.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import skill_router  # noqa: E402  (sys.path must be prepared first)


class RouterTestCase(unittest.TestCase):
    """Shared fixture: an isolated home/config/state tree plus helpers."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.xdg_config = self.root / "config"
        self.xdg_state = self.root / "state"
        self.plugin_data = self.root / "plugin-data"
        self.project = self.root / "project"
        self.conf = self.project / "conf"
        self.skills_dir = self.conf / "skills"
        for folder in (
            self.home,
            self.xdg_config,
            self.xdg_state,
            self.plugin_data,
            self.project,
            self.skills_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- fixtures

    def write_skill(self, name, description, folder=None):
        target = (folder or self.skills_dir) / name
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(
            "---\nname: %s\ndescription: %s\n---\n\n# %s\n\nFixture body.\n"
            % (name, description, name),
            encoding="utf-8",
        )
        return target

    def write_routes(self, data, name="routes.json", folder=None):
        path = (folder or self.conf) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return path

    def fallback_routes(self, name="routes.json", **overrides):
        """A routes file that only points skillDirs at this fixture's skills."""
        data = {"skillDirs": ["./skills"], "routes": []}
        data.update(overrides)
        return self.write_routes(data, name=name)

    # ----------------------------------------------------------- running

    def env(self):
        env = dict(os.environ)
        for key in ("SKILL_ROUTER_ROUTES", "CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR"):
            env.pop(key, None)
        env["CODEX_HOME"] = str(self.home / ".codex")
        env["HOME"] = str(self.home)
        env["XDG_CONFIG_HOME"] = str(self.xdg_config)
        env["XDG_STATE_HOME"] = str(self.xdg_state)
        env["CLAUDE_PLUGIN_DATA"] = str(self.plugin_data)
        return env

    def run_cli(self, *args, routes=None, stdin=None):
        """Run the CLI as a subprocess in an isolated environment."""
        cmd = [sys.executable, str(SCRIPTS_DIR / "skill_router.py")]
        if routes is not None:
            cmd += ["--routes", str(routes)]
        cmd += list(args)
        return subprocess.run(
            cmd,
            input=stdin,
            env=self.env(),
            cwd=str(self.project),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def load(self, routes_path):
        """Load config and skills in-process under the isolated environment."""
        with mock.patch.dict(os.environ, self.env(), clear=True):
            config = skill_router.load_config(self.project, str(routes_path))
            skills = skill_router.discover_skills(config, self.project)
        return config, skills

    @staticmethod
    def pick_names(picks):
        return [pick.skill for pick in picks]


class FrontmatterTest(RouterTestCase):
    def test_folded_and_quoted_values_parse(self):
        path = self.root / "folded.md"
        path.write_text(
            "---\nname: folded\ndescription: >\n  first line\n  second line\nother: \"quoted value\"\n---\n",
            encoding="utf-8",
        )
        fields = skill_router.frontmatter(path)
        self.assertEqual(fields["description"], "first line second line")
        self.assertEqual(fields["other"], "quoted value")
        quoted = self.root / "quoted.md"
        quoted.write_text("---\nname: q\ndescription: 'single quoted'\n---\n", encoding="utf-8")
        self.assertEqual(skill_router.frontmatter(quoted)["description"], "single quoted")


class TestRoutingEdges(RouterTestCase):
    def matches(self, prompt, rules, **options):
        for name in ("alpha", "beta"):
            self.write_skill(name, "Example skill.")
        routes = self.write_routes({"skillDirs": ["./skills"], "routes": rules, **options})
        result = self.run_cli("match", prompt, routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split()

    def test_accents_in_patterns_and_prompts(self):
        rules = [{"skill": "alpha", "match": ["resume"]},
                 {"skill": "beta", "match": ["résumé"]}]
        for prompt in ("resume", "RÉSUMÉ"):
            self.assertEqual(self.matches(prompt, rules), ["alpha", "beta"])

    def test_unless_suppresses_only_its_route(self):
        rules = [{"skill": "alpha", "match": ["review"], "unless": ["docs"]},
                 {"skill": "beta", "match": ["review"]}]
        self.assertEqual(self.matches("review docs", rules), ["beta"])

    def test_deduplicate_before_applying_custom_cap(self):
        rules = [{"skill": name, "match": ["review"]} for name in ("beta", "beta", "alpha")]
        self.assertEqual(self.matches("review", rules, maxSkills=2), ["beta", "alpha"])
        self.assertEqual(self.matches("review", rules, maxSkills=1), ["beta"])

    def test_missing_skills_require_builtin_registration(self):
        rules = [{"skill": "external", "match": ["review"]}]
        self.assertEqual(self.matches("review", rules), [])
        self.assertEqual(self.matches("review", rules, builtinSkills=["external"]), ["external"])

    def test_nested_project_routes_follow_user_routes(self):
        user = self.write_routes({"routes": [{"skill": "alpha", "match": ["review"]}]},
                                 folder=self.xdg_config / "skill-router")
        local = self.write_routes({"routes": [{"skill": "beta", "match": ["review"]}]},
                                  name=".skill-routes.json", folder=self.project)
        with mock.patch.dict(os.environ, self.env(), clear=True):
            config = skill_router.load_config(self.conf, None)
        self.assertEqual(config.sources, [user, local])
        self.assertEqual([rule.skill for rule in config.routes], ["alpha", "beta"])

    def test_bad_regex_fails_check(self):
        self.write_skill("alpha", "Example skill.")
        routes = self.write_routes({"skillDirs": ["./skills"],
                                    "routes": [{"skill": "alpha", "match": ["("]}]})
        result = self.run_cli("check", routes=routes)
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL", result.stdout)

    def test_plain_text_hook(self):
        self.write_skill("alpha", 'Use when the user says "ship it now"')
        result = self.run_cli("hook", "--format", "text", routes=self.fallback_routes(),
                              stdin="ship it now")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith("Skill check:"))
        self.assertIn("alpha", result.stdout)


class TestRouteMatching(RouterTestCase):
    """Item 1: a regex route fires as a strong pick, a non-match returns nothing."""

    def test_regex_route_returns_its_skill_as_strong_pick(self):
        self.write_skill("ui-design", "Interface styling advice.")
        routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": "ui-design", "match": ["\\b(redesign|restyle)\\b"]}]}
        )
        result = self.run_cli("match", "please redesign the settings screen", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["ui-design"])

        why = self.run_cli("why", "please redesign the settings screen", routes=routes)
        self.assertEqual(why.returncode, 0, why.stderr)
        self.assertIn("load  ui-design", why.stdout)

    def test_non_matching_prompt_returns_nothing(self):
        self.write_skill("ui-design", "Interface styling advice.")
        routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": "ui-design", "match": ["\\b(redesign|restyle)\\b"]}]}
        )
        result = self.run_cli("match", "fix the typo in the README", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


class TestCheckCommand(RouterTestCase):
    """Item 2: `check` exits 0 when all tests pass, non-zero otherwise."""

    def routes_with_tests(self):
        self.write_skill("ui-design", "Interface styling advice.")
        self.write_skill("pr-review", "Review a diff before it merges.")
        return self.write_routes(
            {
                "skillDirs": ["./skills"],
                "routes": [
                    {"skill": "ui-design", "match": ["\\bredesign\\b"]},
                    {"skill": "pr-review", "match": ["\\bcode review\\b"]},
                ],
                "tests": [
                    {"prompt": "redesign the settings screen", "expect": ["ui-design"]},
                    {"prompt": "do a code review of this diff", "expect": ["pr-review"]},
                    {"prompt": "fix the typo", "expect": []},
                ],
            }
        )

    def test_check_exits_zero_when_all_tests_pass(self):
        result = self.run_cli("check", routes=self.routes_with_tests())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK", result.stdout)
        self.assertIn("3/3 tests", result.stdout)

    def test_check_fails_when_an_expectation_is_wrong(self):
        self.write_skill("ui-design", "Interface styling advice.")
        routes = self.write_routes(
            {
                "skillDirs": ["./skills"],
                "routes": [{"skill": "ui-design", "match": ["\\bredesign\\b"]}],
                "tests": [{"prompt": "fix the typo", "expect": ["ui-design"]}],
            }
        )
        result = self.run_cli("check", routes=routes)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL", result.stdout)
        self.assertIn("expected ['ui-design'], got []", result.stdout)

    def test_check_fails_when_route_names_an_uninstalled_skill(self):
        routes = self.write_routes(
            {
                "skillDirs": ["./skills"],
                "routes": [{"skill": "ghost-skill", "match": ["\\bnever fires\\b"]}],
                "tests": [],
            }
        )
        result = self.run_cli("check", routes=routes)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL", result.stdout)
        self.assertIn("no such skill", result.stdout)


class TestFallbackMatching(RouterTestCase):
    """Item 3: description triggers, skill names and keyword overlap."""

    def test_quoted_trigger_in_description_is_strong(self):
        self.write_skill("shipper", 'Use when the user says "ship it".')
        config, skills = self.load(self.fallback_routes())
        picks = skill_router.route("please ship it now", config, skills)
        self.assertEqual(self.pick_names(picks), ["shipper"])
        self.assertTrue(picks[0].strong)
        self.assertEqual(picks[0].reason, 'description trigger "ship it"')

    def test_multi_word_skill_name_in_prompt_is_strong(self):
        self.write_skill("pr-review", "Review a diff before it merges.")
        config, skills = self.load(self.fallback_routes())
        picks = skill_router.route("run the pr-review on this branch", config, skills)
        self.assertEqual(self.pick_names(picks), ["pr-review"])
        self.assertTrue(picks[0].strong)
        self.assertEqual(picks[0].reason, "skill name in prompt")

    def test_one_word_skill_name_in_prompt_is_only_a_weak_hint(self):
        self.write_skill("design", "Interface styling advice.")
        config, skills = self.load(self.fallback_routes())
        picks = skill_router.route("do the design work", config, skills)
        self.assertEqual(self.pick_names(picks), ["design"])
        self.assertFalse(picks[0].strong)
        self.assertEqual(picks[0].reason, "skill name in prompt")

    def test_keyword_overlap_below_min_score_gives_nothing(self):
        description = "Database migration and schema rollback planning."
        prompt = "plan the database migration rollback"
        self.write_skill("migrator", description)
        shared = {skill_router.stem(w) for w in skill_router.words(prompt)} & {
            skill_router.stem(w) for w in skill_router.words(description)
        }
        self.assertGreaterEqual(len(shared), 2, "fixture must share at least two keywords")

        tuned = self.fallback_routes(name="high-score.json", fallback={"enabled": True, "minScore": 500})
        config, skills = self.load(tuned)
        self.assertEqual(skill_router.route(prompt, config, skills), [])

        default = self.fallback_routes(name="default-score.json")
        config, skills = self.load(default)
        picks = skill_router.route(prompt, config, skills)
        self.assertEqual(self.pick_names(picks), ["migrator"])
        self.assertFalse(picks[0].strong)


class TestOutputLimits(RouterTestCase):
    """Item 4: at most 3 skills total, at most 1 weak hint."""

    def test_at_most_three_skills_are_printed(self):
        names = ["alpha-route", "beta-route", "gamma-route", "delta-route"]
        for name in names:
            self.write_skill(name, "Trivial guidance text.")
        routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": n, "match": ["\\bfix\\b"]} for n in names]}
        )
        result = self.run_cli("match", "fix the broken build", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        printed = result.stdout.split()
        self.assertEqual(printed, ["alpha-route", "beta-route", "gamma-route"])

    def test_at_most_one_weak_hint(self):
        self.write_skill("design", "Interface styling advice.")
        self.write_skill("layout", "Grid arrangement guidance.")
        routes = self.fallback_routes()
        result = self.run_cli("why", "review the design and layout", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        load_lines = [line for line in result.stdout.splitlines() if line.startswith("load")]
        hint_lines = [line for line in result.stdout.splitlines() if line.startswith("hint")]
        self.assertEqual(load_lines, [])
        self.assertEqual(len(hint_lines), 1, result.stdout)


class TestFallbackToggle(RouterTestCase):
    """Item 5: `fallback: false` and `{"enabled": false}` switch description matching off."""

    def test_false_disables_description_matching(self):
        self.write_skill("shipper", 'Use when the user says "ship it".')
        control = self.fallback_routes(name="control.json")
        config, skills = self.load(control)
        self.assertEqual(self.pick_names(skill_router.route("please ship it now", config, skills)), ["shipper"])

        routes = self.fallback_routes(name="off.json", fallback=False)
        config, skills = self.load(routes)
        self.assertFalse(config.fallback)
        self.assertEqual(skill_router.route("please ship it now", config, skills), [])

    def test_enabled_false_disables_description_matching(self):
        self.write_skill("shipper", 'Use when the user says "ship it".')
        routes = self.fallback_routes(name="off-object.json", fallback={"enabled": False})
        config, skills = self.load(routes)
        self.assertFalse(config.fallback)
        self.assertEqual(skill_router.route("please ship it now", config, skills), [])

    def test_routes_still_work_when_fallback_is_off(self):
        self.write_skill("shipper", 'Use when the user says "ship it".')
        routes = self.fallback_routes(
            name="routes-only.json",
            fallback=False,
            routes=[{"skill": "shipper", "match": ["\\bship it\\b"]}],
        )
        config, skills = self.load(routes)
        picks = skill_router.route("please ship it now", config, skills)
        self.assertEqual(self.pick_names(picks), ["shipper"])
        self.assertTrue(picks[0].strong)


class TestRelativeSkillDirs(RouterTestCase):
    """Item 6: relative skillDirs resolve against the routes file, not the cwd."""

    def test_relative_skill_dirs_resolve_against_the_routes_file(self):
        self.write_skill("rel-skill", 'Use when the user says "relative trigger".')
        self.write_skill(
            "cwd-skill",
            'Use when the user says "cwd trigger".',
            folder=self.project / "skills",
        )
        routes = self.write_routes({"skillDirs": ["./skills"], "routes": []})
        result = self.run_cli("match", "relative trigger and cwd trigger", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["rel-skill"])
        self.assertNotIn("cwd-skill", result.stdout)


class TestHookClaudeFormat(RouterTestCase):
    """Item 7: hook JSON in, Claude JSON out, one announcement per session."""

    def setUp(self):
        super().setUp()
        self.write_skill("ui-design", "Interface styling advice.")
        self.routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": "ui-design", "match": ["\\bredesign\\b"]}]}
        )
        self.payload = json.dumps(
            {
                "prompt": "please redesign the settings screen",
                "session_id": "session-fixture-1",
                "cwd": str(self.project),
            }
        )

    def hook(self, *extra):
        return self.run_cli("hook", "--format", "claude", *extra, routes=self.routes, stdin=self.payload)

    def test_hook_prints_user_prompt_submit_json_with_the_skill(self):
        result = self.hook()
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 1, result.stdout)
        output = json.loads(lines[0])["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertIn("ui-design", output["additionalContext"])

    def test_second_identical_call_is_deduped(self):
        first = self.hook()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("ui-design", first.stdout)

        second = self.hook()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout, "")

    def test_no_dedupe_prints_again(self):
        first = self.hook()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("ui-design", first.stdout)

        again = self.hook("--no-dedupe")
        self.assertEqual(again.returncode, 0, again.stderr)
        output = json.loads(again.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        self.assertIn("ui-design", output["additionalContext"])


class TestCodex(RouterTestCase):
    def test_round_trip_preserves_other_commands(self):
        path = self.home / ".codex" / "hooks.json"
        path.parent.mkdir()
        original = {"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": "python3 other_skill_router.py"}
        ]}]}}
        path.write_text(json.dumps(original))
        self.assertEqual(self.run_cli("install", "codex", "--dry-run").returncode, 0)
        self.assertEqual(json.loads(path.read_text()), original)
        for _ in range(2):
            self.assertEqual(self.run_cli("install", "codex").returncode, 0)
        groups = json.loads(path.read_text())["hooks"]["UserPromptSubmit"]
        self.assertEqual(len(groups), 2)
        self.assertIn("hook --format codex", groups[1]["hooks"][0]["command"])
        self.assertEqual(self.run_cli("install", "codex", "--remove").returncode, 0)
        self.assertEqual(json.loads(path.read_text()), original)

    def test_invalid_hook_groups_are_untouched(self):
        path = self.project / ".codex" / "hooks.json"
        path.parent.mkdir()
        original = '{"hooks":{"UserPromptSubmit":{"bad":true}}}'
        path.write_text(original)
        self.assertNotEqual(self.run_cli("install", "codex", "--project").returncode, 0)
        self.assertEqual(path.read_text(), original)

    def test_codex_context(self):
        self.write_skill("review", "Review changes.")
        routes = self.write_routes({"skillDirs":["./skills"],"routes":[{"skill":"review","match":["inspect"]}]})
        result = self.run_cli("hook", "--format", "codex", routes=routes, stdin='{"prompt":"inspect"}')
        context = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "UserPromptSubmit")
        self.assertIn("review", context["additionalContext"])


class TestHookNeverBlocks(RouterTestCase):
    """Item 8: broken input always exits 0 with empty stdout."""

    def setUp(self):
        super().setUp()
        self.write_skill("ui-design", "Interface styling advice.")
        self.routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": "ui-design", "match": ["\\bredesign\\b"]}]}
        )

    def assert_quiet(self, result):
        self.assertEqual(result.returncode, 0, "stdout=%r stderr=%r" % (result.stdout, result.stderr))
        self.assertEqual(result.stdout, "")

    def test_malformed_stdin_never_blocks(self):
        truncated = '{"session_id": "abc", "prompt": "just thinking'
        self.assert_quiet(self.run_cli("hook", routes=self.routes, stdin=truncated))
        self.assert_quiet(self.run_cli("hook", routes=self.routes, stdin="not json at all"))

    def test_missing_routes_file_never_blocks(self):
        missing = self.root / "does-not-exist.json"
        payload = json.dumps({"prompt": "please redesign the settings screen", "session_id": "s"})
        self.assert_quiet(self.run_cli("hook", routes=missing, stdin=payload))

    def test_invalid_json_in_routes_file_never_blocks(self):
        broken = self.conf / "broken-routes.json"
        broken.write_text('{"routes": [', encoding="utf-8")
        payload = json.dumps({"prompt": "please redesign the settings screen", "session_id": "s"})
        self.assert_quiet(self.run_cli("hook", routes=broken, stdin=payload))


class TestWhyAndInit(RouterTestCase):
    """Items 9 and 10: `why` explains a match, `init` prints starter routes."""

    def test_why_exits_zero_and_names_the_matched_skill(self):
        self.write_skill("ui-design", "Interface styling advice.")
        routes = self.write_routes(
            {"skillDirs": ["./skills"], "routes": [{"skill": "ui-design", "match": ["\\bredesign\\b"]}]}
        )
        result = self.run_cli("why", "please redesign the settings screen", routes=routes)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ui-design", result.stdout)

    def test_init_prints_starter_routes_for_installed_skills(self):
        self.write_skill(
            "shipper",
            'Use when the user says "ship it".',
            folder=self.home / ".claude" / "skills",
        )
        result = self.run_cli("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["tests"], [])
        by_name = {route["skill"]: route for route in data["routes"]}
        self.assertIn("shipper", by_name)
        self.assertTrue(
            any("ship" in pattern for pattern in by_name["shipper"]["match"]),
            by_name["shipper"]["match"],
        )
        # `init` only prints to stdout; it never writes a config file itself.
        self.assertFalse((self.xdg_config / "skill-router" / "routes.json").exists())


if __name__ == "__main__":
    unittest.main()
