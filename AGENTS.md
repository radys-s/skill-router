# skill-router

A stdlib-only Python CLI (`scripts/skill_router.py`) that routes prompts to Agent Skills,
shipped as a Claude Code plugin (`.claude-plugin/`, `hooks/`, `skills/`) with a Codex
installer in `scripts/skill_router.py`.

## Rules for changes

- Standard library only, Python 3.9+. No third-party imports, no build step.
- The `hook` command must never block or break a prompt: on any error it prints nothing
  to stdout and exits 0.
- Every routing behavior change gets a test in `tests/test_router.py` that fails without
  it. Every example route change gets a case in `examples/routes.json` `tests`.
- Keep the note text short: it is added to every matching prompt and costs tokens.
- No personal data, private prompts or real user transcripts in tests or examples.

## Checks

```sh
python3 -m unittest discover -s tests -v
HOME=$(mktemp -d) python3 scripts/skill_router.py --routes examples/routes.json check
claude plugin validate .   # if the Claude Code CLI is installed
```
