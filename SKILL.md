---
name: claude-wrapped
description: "Claude Wrapped: a Spotify Wrapped-style year in review of Claude Code usage, computed locally from ~/.claude session logs (sessions, hours, subagents, tools, lines written, commits, tokens, API-equivalent cost, peak parallel sessions, night share, archetype). Use when the user asks for their Claude usage stats, a year in review, 'wrapped', or types /claude-wrapped. Add 'share' for a version with project and file names hidden."
disable-model-invocation: true
allowed-tools: Bash
---

Run from this skill's folder (first run reads every log and can take minutes; later runs use a cache):

```bash
python "${CLAUDE_SKILL_DIR}/wrapped.py"
```

- `--share`: hide project, session and file names (use this for anything that will be posted).
- `--year all`: everything on disk; `--year 2025` for one year.
- `--demo`: made-up data, for trying it without history.
- `--no-open`: build without opening the slideshow.

Then reply with the printed summary lines and the path of the HTML slideshow. Do not paste prompt text or file contents:
the tool never reads them into its output, and the reply must not either.

Security: standard library only, no network, reads only `~/.claude/projects`, writes only `~/.claude/wrapped/`.
Tests: `python -m unittest discover -s "${CLAUDE_SKILL_DIR}/tests"`.
