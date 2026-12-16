#!/usr/bin/env python3
"""skill-router: point a coding agent at the right Agent Skill before it starts.

Runs on every prompt as a hook (Claude Code, Codex) or by hand:

    skill-router match "make the landing page prettier"
    skill-router why "make the landing page prettier"
    skill-router hook --format claude < hook-input.json
    skill-router check
    skill-router init > ~/.config/skill-router/routes.json
    skill-router install codex

Two layers decide which skills a prompt needs:
1. Routes: regex patterns you write in a routes file. Precise, tested by `check`.
2. Fallback: quoted trigger phrases and keywords taken from each installed skill's
   own description. Works with no routes file at all; it suggests rather than insists.

Standard library only, Python 3.9+.
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import shlex
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "0.1.0"
ROUTES_FILE = "skill-routes.json"
DEFAULT_SKILL_DIRS = [
    "~/.claude/skills",
    "~/.agents/skills",
    "~/.codex/skills",
    "/etc/codex/skills",
    "{project}/.claude/skills",
    "{project}/.agents/skills",
]
PROMPT_HEAD, PROMPT_TAIL = 3000, 1000
STOPWORDS = set(
    """a an and any are as at be been but by can do does for from has have how i if in
    into is it its just like make me my no not of on or our please so some than that the
    their them then there these they this to up us use used uses using want was we were
    what when where which who why will with without would you your skill skills agent
    agents user users asks ask says say said task tasks work file files code also only
    need needs new get one more most other such each every via etc""".split()
)
SESSION_TTL = 12 * 3600


def fold(text: str) -> str:
    """Lowercase and strip accents, so 'Resume' and 'résumé' match the same pattern."""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def strip_accents(pattern: str) -> str:
    decomposed = unicodedata.normalize("NFD", pattern)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


@dataclass
class Skill:
    name: str
    path: Path
    description: str = ""


@dataclass
class Route:
    skill: str
    match: list[re.Pattern]
    unless: list[re.Pattern] = field(default_factory=list)
    source: str = ""

    def hit(self, folded: str) -> re.Match | None:
        if any(p.search(folded) for p in self.unless):
            return None
        for pattern in self.match:
            found = pattern.search(folded)
            if found:
                return found
        return None


@dataclass
class Config:
    routes: list[Route]
    tests: list[dict]
    skill_dirs: list[str]
    builtin: set[str]
    fallback: bool
    fallback_min_score: float
    max_skills: int
    no_match_note: bool
    sources: list[Path]
    errors: list[str]


@dataclass
class Pick:
    skill: str
    reason: str
    strong: bool


# ---------------------------------------------------------------- config


def config_home() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "skill-router"


def find_project_routes(project: Path) -> Path | None:
    """The nearest .skill-routes.json from the project dir up to the filesystem root."""
    for folder in [project, *project.parents]:
        candidate = folder / f".{ROUTES_FILE}"
        if candidate.is_file():
            return candidate
    return None


def route_files(project: Path, explicit: str | None) -> list[Path]:
    if explicit:
        return [Path(explicit).expanduser()]
    if os.environ.get("SKILL_ROUTER_ROUTES"):
        return [Path(os.environ["SKILL_ROUTER_ROUTES"]).expanduser()]
    files = []
    user = config_home() / "routes.json"
    if user.is_file():
        files.append(user)
    local = find_project_routes(project)
    if local:
        files.append(local)
    return files


def compile_patterns(patterns, where: str, errors: list[str]) -> list[re.Pattern]:
    compiled = []
    for pattern in patterns or []:
        try:
            compiled.append(re.compile(strip_accents(pattern), re.IGNORECASE))
        except re.error as error:
            errors.append(f"{where}: bad regex {pattern!r}: {error}")
    return compiled


def resolve_dir(raw: str, routes_file: Path) -> str:
    """Relative skillDirs are relative to the routes file that names them."""
    if raw.startswith(("~", "{project}")) or Path(raw).is_absolute():
        return raw
    return str((routes_file.parent / raw).resolve())


def load_config(project: Path, explicit: str | None = None) -> Config:
    """User routes first, then the project's; later files add routes and may override settings."""
    config = Config([], [], list(DEFAULT_SKILL_DIRS), set(), True, 2.0, 3, False, [], [])
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.environ.get("PLUGIN_ROOT")
    if plugin_root:
        config.skill_dirs.append(str(Path(plugin_root) / "skills"))
    for path in route_files(project, explicit):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            config.errors.append(f"{path}: {error}")
            continue
        config.sources.append(path)
        config.skill_dirs = [resolve_dir(d, path) for d in data.get("skillDirs", [])] + config.skill_dirs
        config.builtin |= set(data.get("builtinSkills", []))
        settings = data.get("fallback", {})
        if isinstance(settings, bool):
            settings = {"enabled": settings}
        config.fallback = settings.get("enabled", config.fallback)
        config.fallback_min_score = settings.get("minScore", config.fallback_min_score)
        config.max_skills = data.get("maxSkills", config.max_skills)
        config.no_match_note = data.get("noMatchNote", config.no_match_note)
        for index, raw in enumerate(data.get("routes", [])):
            where = f"{path.name} route {index} ({raw.get('skill', '?')})"
            if not raw.get("skill") or not raw.get("match"):
                config.errors.append(f"{where}: needs 'skill' and 'match'")
                continue
            config.routes.append(
                Route(
                    raw["skill"],
                    compile_patterns(raw["match"], where, config.errors),
                    compile_patterns(raw.get("unless"), where, config.errors),
                    str(path),
                )
            )
        config.tests += data.get("tests", [])
    return config


# ---------------------------------------------------------------- skills


def frontmatter(path: Path) -> dict[str, str]:
    """name and description from a SKILL.md header; tolerant of folded YAML strings."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    fields: dict[str, str] = {}
    key = None
    for line in text[3:end].splitlines():
        found = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if found:
            key = found.group(1)
            value = found.group(2).strip()
            fields[key] = "" if value in (">", "|", ">-", "|-") else value
        elif key and line.startswith((" ", "\t")):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    for key, value in fields.items():
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            fields[key] = value[1:-1]
    return fields


def discover_skills(config: Config, project: Path) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for raw in config.skill_dirs:
        expanded = os.path.expanduser(raw.replace("{project}", str(project)))
        folders = sorted(glob.glob(expanded)) if glob.has_magic(expanded) else [expanded]
        for folder in map(Path, folders):
            if not folder.is_dir():
                continue
            for skill_file in sorted(folder.glob("*/SKILL.md")):
                header = frontmatter(skill_file)
                name = header.get("name") or skill_file.parent.name
                skills.setdefault(name, Skill(name, skill_file, header.get("description", "")))
    return skills


# ---------------------------------------------------------------- matching


def user_words(prompt: str) -> str:
    """The part of a prompt the user wrote: no slash commands, code blocks or paste middles.

    A pasted log that mentions "design" is not a request for the design skill, and a
    prompt that starts with /command already names what to run.
    """
    if re.match(r"\s*/[A-Za-z][\w:-]*(\s|$)", prompt):
        return ""
    text = re.sub(r"```.*?(```|\Z)", " ", prompt, flags=re.DOTALL)
    if len(text) > PROMPT_HEAD + PROMPT_TAIL:
        text = text[:PROMPT_HEAD] + "\n" + text[-PROMPT_TAIL:]
    return text


def quoted_triggers(description: str) -> list[str]:
    """Phrases a description quotes as triggers: Use when the user says "full send"."""
    phrases = re.findall(r"[\"“”'‘’`]([^\"“”'‘’`]{3,40})[\"“”'‘’`]", description)
    return [fold(p).strip() for p in phrases if len(p.split()) <= 5 and not p.strip().startswith("/")]


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9+#-]{2,}", fold(text)) if w not in STOPWORDS}


def stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def fallback_picks(prompt: str, skills: dict[str, Skill], min_score: float) -> list[Pick]:
    """Score skills by quoted triggers (strong) and IDF-weighted keyword overlap (weak)."""
    folded = fold(prompt)
    prompt_stems = {stem(w) for w in words(prompt)}
    vocab = {name: {stem(w) for w in words(skill.description)} for name, skill in skills.items()}
    total = max(len(vocab), 1)
    frequency: dict[str, int] = {}
    for stems in vocab.values():
        for s in stems:
            frequency[s] = frequency.get(s, 0) + 1
    picks: list[tuple[float, Pick]] = []
    for name, skill in skills.items():
        trigger = next(
            (t for t in quoted_triggers(skill.description) if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", folded)),
            None,
        )
        if trigger:
            picks.append((100.0, Pick(name, f'description trigger "{trigger}"', True)))
            continue
        # A multi-word name ("babysit-pr") is a deliberate trigger; a one-word name
        # ("design", "correct") is too common an English word to force a load.
        parts = [re.escape(p) for p in re.split(r"[-_\s]+", fold(name)) if p]
        if parts and re.search(r"(?<!\w)" + r"[\s_-]*(?:\w+[\s_-]+){0,2}".join(parts) + r"(?!\w)", folded):
            strong = len(parts) > 1
            picks.append((90.0 if strong else 50.0, Pick(name, "skill name in prompt", strong)))
            continue
        shared = prompt_stems & vocab[name]
        score = sum(math.log(1 + total / frequency[s]) for s in shared)
        if len(shared) >= 2 and score >= min_score:
            picks.append((score, Pick(name, "description keywords: " + ", ".join(sorted(shared)), False)))
    picks.sort(key=lambda item: -item[0])
    return [pick for _, pick in picks]


def route(prompt: str, config: Config, skills: dict[str, Skill]) -> list[Pick]:
    prompt = user_words(prompt)
    folded = fold(prompt)
    picks: list[Pick] = []
    seen: set[str] = set()
    for r in config.routes:
        if r.skill in seen:
            continue
        found = r.hit(folded)
        if found:
            seen.add(r.skill)
            picks.append(Pick(r.skill, f'route matched "{found.group(0).strip()}"', True))
    if config.fallback:
        routed = {r.skill for r in config.routes}
        for pick in fallback_picks(prompt, skills, config.fallback_min_score):
            if pick.skill not in seen and pick.skill not in routed:
                seen.add(pick.skill)
                picks.append(pick)
    known = set(skills) | config.builtin
    picks = [p for p in picks if p.skill in known]
    strong = [p for p in picks if p.strong]
    weak = [p for p in picks if not p.strong]
    return (strong + weak[:1])[: config.max_skills]


# ---------------------------------------------------------------- session dedupe


def state_dir() -> Path:
    base = os.environ.get("CLAUDE_PLUGIN_DATA") or os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    folder = Path(base).expanduser() / ("" if os.environ.get("CLAUDE_PLUGIN_DATA") else "skill-router")
    return folder / "sessions"


def already_announced(session: str, picks: list[Pick]) -> set[str]:
    """Skills this session was already told about; records the new ones."""
    if not session:
        return set()
    folder = state_dir()
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:120]
    path = folder / f"{safe}.json"
    try:
        seen = set(json.loads(path.read_text()))
    except (OSError, ValueError):
        seen = set()
    fresh = {p.skill for p in picks} - seen
    if fresh:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            now = time.time()
            for old in folder.glob("*.json"):
                if now - old.stat().st_mtime > SESSION_TTL:
                    old.unlink(missing_ok=True)
            handle, tmp = tempfile.mkstemp(dir=folder)
            with os.fdopen(handle, "w") as out:
                json.dump(sorted(seen | fresh), out)
            os.replace(tmp, path)
        except OSError:
            pass
    return seen


# ---------------------------------------------------------------- notes


def note(picks: list[Pick], skills: dict[str, Skill], config: Config) -> str:
    def where(name: str) -> str:
        skill = skills.get(name)
        return f"`{name}` ({skill.path})" if skill else f"`{name}`"

    strong = [p for p in picks if p.strong]
    weak = [p for p in picks if not p.strong]
    parts = []
    if strong:
        parts.append(
            "Skill check: this prompt matches "
            + ", ".join(where(p.skill) for p in strong)
            + ". Load each one with your skill tool (or read its SKILL.md) before any other tool call"
            " or answer, and follow it. Skip one only if it is already loaded in this session or"
            " clearly does not fit; say which in a few words."
        )
    if weak:
        parts.append(
            "Skill hint: "
            + ", ".join(where(p.skill) for p in weak)
            + " may fit this prompt. Load it only if its description matches what is asked."
        )
    if not parts and config.no_match_note:
        parts.append(
            "Skill check: no skill matched by keyword. If an installed skill fits this prompt or the"
            " phase of the task you are continuing, load it before your first other tool call."
        )
    return " ".join(parts)


def hook_output(text: str, fmt: str, event: str) -> str:
    if not text:
        return ""
    if fmt == "text":
        return text
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


# ---------------------------------------------------------------- commands


def project_dir(payload: dict | None = None) -> Path:
    raw = (payload or {}).get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    return Path(raw)


def cmd_match(args) -> int:
    project = project_dir()
    config = load_config(project, args.routes)
    skills = discover_skills(config, project)
    for pick in route(args.prompt, config, skills):
        print(pick.skill)
    return 0


def cmd_why(args) -> int:
    project = project_dir()
    config = load_config(project, args.routes)
    skills = discover_skills(config, project)
    print(f"routes: {', '.join(map(str, config.sources)) or 'none (fallback only)'}")
    print(f"skills found: {len(skills)}")
    picks = route(args.prompt, config, skills)
    for pick in picks:
        print(f"{'load' if pick.strong else 'hint'}  {pick.skill:24} {pick.reason}")
    if not picks:
        print("no skill matched")
    text = note(picks, skills, config)
    if text:
        print("\nnote:\n" + text)
    return 0


def cmd_hook(args) -> int:
    """Never blocks the prompt: any failure prints nothing and exits 0."""
    try:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip().startswith("{") else {"prompt": raw}
        except json.JSONDecodeError:
            payload = {"prompt": raw}
        prompt = payload.get("prompt") or payload.get("user_prompt") or ""
        if not prompt.strip():
            return 0
        project = project_dir(payload)
        config = load_config(project, args.routes)
        skills = discover_skills(config, project)
        picks = route(prompt, config, skills)
        if not args.no_dedupe:
            seen = already_announced(payload.get("session_id", ""), picks)
            picks = [p for p in picks if p.skill not in seen]
        out = hook_output(note(picks, skills, config), args.format, payload.get("hook_event_name") or "UserPromptSubmit")
        if out:
            print(out)
    except Exception as error:  # a broken router must never break the agent
        print(f"skill-router: {error}", file=sys.stderr)
    return 0


def cmd_check(args) -> int:
    project = project_dir()
    config = load_config(project, args.routes)
    skills = discover_skills(config, project)
    problems = list(config.errors)
    warnings = []
    if not config.sources:
        problems.append("no routes file found (run `skill-router init`)")
    known = set(skills) | config.builtin
    for r in config.routes:
        if r.skill not in known:
            problems.append(f"route for '{r.skill}' but no such skill in {', '.join(config.skill_dirs)}")
    routed = {r.skill for r in config.routes}
    for name, skill in sorted(skills.items()):
        if not skill.description:
            warnings.append(f"{name}: SKILL.md has no description, agents cannot pick it on their own")
        elif len(skill.description) > 1024:
            warnings.append(f"{name}: description is {len(skill.description)} chars; Codex rejects over 1024")
        if name not in routed and not quoted_triggers(skill.description):
            warnings.append(f"{name}: no route and no quoted trigger phrase, only keyword hints reach it")
    passed = 0
    for case in config.tests:
        prompt, expect = case.get("prompt", ""), case.get("expect", [])
        got = [p.skill for p in route(prompt, config, skills) if p.strong or case.get("hints")]
        if got == expect:
            passed += 1
        else:
            problems.append(f"test {prompt!r}: expected {expect}, got {got}")
    for line in warnings:
        print(f"warn  {line}")
    for line in problems:
        print(f"FAIL  {line}")
    status = "FAIL" if problems else "OK"
    print(f"{status}  {len(config.routes)} routes, {len(skills)} skills, {passed}/{len(config.tests)} tests")
    return 1 if problems else 0


def cmd_init(args) -> int:
    """Starter routes: one per installed skill, from its quoted trigger phrases."""
    project = project_dir()
    config = load_config(project, "/dev/null" if os.name != "nt" else "NUL")
    config.errors.clear()
    skills = discover_skills(config, project)
    routes = []
    for name, skill in sorted(skills.items()):
        triggers = quoted_triggers(skill.description)
        phrases = triggers or [fold(name.replace("-", " "))]
        patterns = [r"\b" + re.escape(p).replace(r"\ ", r"[\s-]+") + r"\b" for p in phrases]
        routes.append({"skill": name, "match": patterns})
    print(json.dumps({"routes": routes, "tests": []}, indent=2, ensure_ascii=False))
    return 0


def codex_hooks_file(project_scope: bool) -> Path:
    if project_scope:
        return Path.cwd() / ".codex" / "hooks.json"
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "hooks.json"


def codex_command() -> str:
    return shlex.join(["python3", str(Path(__file__).resolve()), "hook", "--format", "codex"])


def is_router_hook(handler) -> bool:
    return isinstance(handler, dict) and handler.get("command") == codex_command()


def cmd_install(args) -> int:
    """Add (or with --remove, drop) the UserPromptSubmit hook in Codex's hooks.json.

    Other hooks in the file are kept. A file that is not valid JSON is left untouched.
    """
    path = codex_hooks_file(args.project)
    if args.remove and not path.exists():
        return 0
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(f"skill-router: {path} is not valid JSON ({error}); nothing changed", file=sys.stderr)
            return 1
    hooks = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or not isinstance(hooks.get("UserPromptSubmit", []), list):
        print(f"skill-router: {path} has an unexpected shape; nothing changed", file=sys.stderr)
        return 1
    hooks = data.setdefault("hooks", {})
    groups = []
    for group in hooks.get("UserPromptSubmit", []):
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            kept = [h for h in group["hooks"] if not is_router_hook(h)]
            if not kept and group["hooks"]:
                continue
            group = {**group, "hooks": kept}
        groups.append(group)
    if not args.remove:
        command = codex_command()
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    if groups:
        hooks["UserPromptSubmit"] = groups
    else:
        hooks.pop("UserPromptSubmit", None)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if args.dry_run:
        print(text, end="")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(text)
    os.replace(tmp, path)
    if args.remove:
        print(f"removed the skill-router hook from {path}")
    else:
        print(f"added the skill-router hook to {path}")
        print("Codex runs a new hook only after you trust it: open Codex and run /hooks once.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skill-router", description=__doc__.split("\n")[0])
    parser.add_argument("--version", action="version", version=f"skill-router {VERSION}")
    parser.add_argument("--routes", help="routes file (default: user + project routes)")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func, help_text in [
        ("match", cmd_match, "print the skills a prompt routes to"),
        ("why", cmd_why, "explain which route or description picked each skill"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("prompt")
        p.set_defaults(func=func)
    p = sub.add_parser("hook", help="read a hook payload on stdin, print the context note")
    p.add_argument("--format", choices=["claude", "codex", "text"], default="claude")
    p.add_argument("--no-dedupe", action="store_true", help="announce skills on every prompt")
    p.set_defaults(func=cmd_hook)
    sub.add_parser("check", help="validate routes, skills and tests").set_defaults(func=cmd_check)
    sub.add_parser("init", help="print starter routes for the installed skills").set_defaults(func=cmd_init)
    p = sub.add_parser("install", help="add the prompt hook to an agent's own hooks file")
    p.add_argument("agent", choices=["codex"])
    p.add_argument("--project", action="store_true", help="write ./.codex/hooks.json instead of the user file")
    p.add_argument("--remove", action="store_true", help="take the hook out again")
    p.add_argument("--dry-run", action="store_true", help="print the resulting file, write nothing")
    p.set_defaults(func=cmd_install)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
