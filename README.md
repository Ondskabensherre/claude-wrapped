# Claude Wrapped

**Your year with Claude Code, as a Spotify Wrapped-style slideshow. Computed 100 % on your own machine.**

![Claude Wrapped demo](assets/demo.gif)

One Python file, standard library only. It reads the session logs Claude Code already keeps in
`~/.claude/projects` and turns them into a slideshow: hours, sessions, subagents, tools, lines written, tokens,
API-equivalent cost, your busiest day, and a personality at the end.

```bash
git clone https://github.com/Ondskabensherre/claude-wrapped
cd claude-wrapped
python wrapped.py            # this year, opens the slideshow
python wrapped.py --demo     # no history yet? see it with made-up data
```

Needs Python 3.10 or newer. Works with the Claude Code CLI and the desktop app, on Windows, macOS and Linux.

## What you get

| Slide | What it shows |
|---|---|
| You and your agents | sessions, subagent runs, prompts you typed, tool calls |
| Time | hours with at least one session running (parallel sessions count once), total agent hours, streaks |
| When you work | hour-of-day chart and your night-owl share |
| Biggest moments | busiest day, most sessions at once, longest session, most expensive session |
| How you talk to Claude | prompts typed vs. automatic (schedules, other sessions), phone vs. desktop, please/thanks, swear words |
| Under the hood | thinking time, longest run of tool calls without you, biggest context, compactions |
| Commands, web, tools | the commands Claude ran, the sites it read, your most used tools and MCP servers |
| What got built | lines written, files touched, languages, git commits, test runs |
| Tokens | per-model split, cache hit rate, what it would have cost at API prices |
| Honest numbers | tool errors, times you pressed stop, tool calls you refused |
| Your personality | The Conductor, The Night Shift, The Investigator, The Builder, ... |

<p>
<img src="assets/sessions.png" width="49%"> <img src="assets/talk.png" width="49%">
<img src="assets/built.png" width="49%"> <img src="assets/personality.png" width="49%">
</p>

## Options

```bash
python wrapped.py --share          # hide project, session and file names: safe to post
python wrapped.py --year all       # everything on disk
python wrapped.py --year 2025
python wrapped.py --no-open        # build only, print the summary
python wrapped.py --json           # print every number as JSON
```

The slideshow: Space or arrow keys to move, swipe on a phone, `F` for full screen, `?auto` in the URL to
autoplay (nice on a TV), `#5` to open a given slide. Output lands in `~/.claude/wrapped/`.

## Several machines, one Wrapped

```bash
# on the second machine
python3 wrapped.py --device Mac --export mac-pack.json
# copy mac-pack.json into ~/.claude/wrapped/ on the main machine, then
python wrapped.py
```

Every `*-pack.json` in the output folder is merged. You get fused totals (overlapping hours count once) plus a
device-vs-device slide. A pack holds counts only: no prompt text and no paths.

## As a Claude Code skill

```bash
git clone https://github.com/Ondskabensherre/claude-wrapped ~/.claude/skills/claude-wrapped
```

Then type `/claude-wrapped` in Claude Code.

## Privacy and security

- **Nothing leaves your machine.** No network module is imported (a test checks this), and the slideshow loads
  nothing from the internet.
- **Reads only** `~/.claude/projects`. **Writes only** to `~/.claude/wrapped/` (results plus a cache, so later runs
  take seconds).
- **Never stores prompt or response text.** Only counts, lengths, tool names and timestamps. Swear words and
  thank-yous are counted, never saved.
- `--share` replaces project, session and file names with neutral labels, and scrubs anything that looks like a key
  or token from every label.
- Cost is an estimate at API list prices. On a subscription you did not pay it.

## Tests

```bash
python -m unittest discover -s tests -v
```

## Credit

Idea from [natedemoss/Claude-Code-Wrapped-Skill](https://github.com/natedemoss/Claude-Code-Wrapped-Skill) (MIT).
This is a rewrite, not a fork: it reads the raw session logs instead of `stats-cache.json` (which the desktop app
never writes), and adds time, tokens, cost, privacy mode, multi-device merging and the slideshow.

MIT License.
