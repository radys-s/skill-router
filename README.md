# skill-router

Agent Skills only help when the agent loads them at the right moment. Agents pick skills
from short descriptions, and they often skip one that fits or load one that doesn't.

skill-router runs on every prompt, before the agent starts, and adds one short note when
a prompt matches a skill:

> Skill check: this prompt matches `ui-design` (~/.claude/skills/ui-design/SKILL.md).
> Load each one with your skill tool (or read its SKILL.md) before any other tool call
> or answer, and follow it.

It works with Claude Code (plugin with a `UserPromptSubmit` hook) and Codex, and as a
plain CLI for any other agent. Standard library Python 3.9+, no dependencies, and it
never blocks a prompt: if anything goes wrong it stays silent.

## How it decides

1. **Routes** you write: regular expressions per skill, with `unless` patterns for false
   friends, and test cases that `skill-router check` runs. Precise and reviewable.
2. **Fallback** with zero config: phrases a skill's description quotes as triggers
   (`Use when the user says "ship it"`), the skill's own name in the prompt, and
   keywords the prompt shares with only a few descriptions.

Routes and quoted triggers produce a **Skill check** (load it). A one-word skill name or
keyword overlap produces at most one **Skill hint** (load it if it fits). Matching ignores
case and accents, so `resume` matches "résumé". Each skill is announced once per
session, so the note doesn't repeat on every follow-up.

## Install

### Claude Code

```text
/plugin marketplace add radys-s/skill-router
/plugin install skill-router@skill-router
```

The plugin adds the hook and a `skill-router` skill that teaches the agent how to act
on the notes, handle phase changes and fix misroutes. It finds skills in
`~/.claude/skills`, `~/.agents/skills`, `~/.codex/skills` and the project's
`.claude/skills` and `.agents/skills`.

### Codex

Clone the repo into a stable directory on macOS or Linux. The installer records
the absolute script path in the hook command.

```sh
git clone https://github.com/radys-s/skill-router ~/.local/share/skill-router
cd ~/.local/share/skill-router
python3 scripts/skill_router.py install codex --dry-run
python3 scripts/skill_router.py install codex
```

Open Codex, run `/hooks`, and review the command before trusting it. The installer
updates `$CODEX_HOME/hooks.json` (normally `~/.codex/hooks.json`). To limit the hook
to a trusted project, run the installer from its root with `--project` using the
absolute path to the script. Keep machine-specific paths out of version control.
Run the same install command with `--remove` before moving or deleting the clone.
See the [Codex hook guide](https://developers.openai.com/codex/hooks/).

The hook matches installed skills. To add the optional routing instructions as a
skill, copy `skills/skill-router` into `~/.agents/skills/` after checking for an
existing folder of that name. Try a prompt without changing your setup with

```sh
printf '%s' '{"prompt":"Review this PR"}' | python3 scripts/skill_router.py --routes examples/routes.json hook --format codex
```

Review project skills and route files before using them. They influence agent
instructions, and regular expressions run locally on each prompt.

### Any other agent, or just the CLI

```sh
git clone https://github.com/radys-s/skill-router ~/.local/share/skill-router
mkdir -p ~/.local/bin
ln -s ~/.local/share/skill-router/scripts/skill-router ~/.local/bin/skill-router
skill-router match "make the landing page prettier"
```

`skill-router hook --format text` reads a prompt (or a JSON payload with `prompt`) on
stdin and prints the note, for agents whose hooks take plain text.

## Routes

Routes live in `~/.config/skill-router/routes.json` (yours) and in a
`.skill-routes.json` anywhere from the project up (the project's, committed with it).
Both load; `--routes FILE` or `$SKILL_ROUTER_ROUTES` replaces them with one file.

```json
{
  "routes": [
    {
      "skill": "ui-design",
      "match": ["\\b(redesign|restyle)\\b", "\\bmake (it|this) (look )?(nicer|prettier)\\b"],
      "unless": ["\\bapi design\\b"]
    }
  ],
  "tests": [
    { "prompt": "Make it look nicer", "expect": ["ui-design"] },
    { "prompt": "Let's discuss the API design", "expect": [] }
  ]
}
```

Other keys, all optional:

| Key | Default | Meaning |
|---|---|---|
| `skillDirs` | built-in list | Extra skill folders, searched first. Relative paths are relative to the routes file. |
| `builtinSkills` | `[]` | Skill names to allow in routes without a SKILL.md on disk. |
| `fallback` | `true` | `false`, or `{"enabled": true, "minScore": 2.0}` to tune keyword hints. |
| `maxSkills` | `3` | Most skills in one note. |
| `noMatchNote` | `false` | Remind the agent to check its skills even when nothing matched. |

`examples/routes.json` is a complete file with four demo skills and its own tests.

## Commands

```sh
mkdir -p ~/.config/skill-router
skill-router init > ~/.config/skill-router/routes.json   # starter routes from your skills
skill-router why "explain how auth works"                # which route or description fired
skill-router check                                       # routes, descriptions and tests
```

`check` fails on a bad regex, a route to a skill that isn't installed, or a failing
test, and warns about skills with no description, descriptions over 1024 characters, or
skills that only keyword hints can reach. Run it in CI next to your skills.

## Writing skills that route well

- Quote the words people actually type: `Use when the user says "review this PR"`.
- Say what the skill is not for: `Not for backend-only changes.`
- Give multi-word skills a hyphenated name (`pr-review`); saying the name loads it.

## License

MIT
