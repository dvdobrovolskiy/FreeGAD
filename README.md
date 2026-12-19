# FreeGAD — Use your AI agent to model in FreeCAD

by Dmitriy Dobrovolskiy · https://dobrovolskiy.com/work/freegad · **Download for Windows:**
https://dobrovolskiy.com/go/freegad-win?src=github (latest installer) · Free, AGPL-3.0

<!-- TODO: hero screenshot of the docked chat panel next to a model (resources/media/hero.png)
     and a 20-second GIF: sketch -> constraint -> measure -> edit with the confirmation dialog -->

Open your project folder in Codex, Claude Code, or another local agent. FreeGAD lets it build a part in FreeCAD, measure the result, and save an editable model beside your sketches.

> Use FreeGAD. Check that you can see FreeCAD, then make an 80 × 50 × 4 mm mounting plate. Put a 5 mm diameter hole in each corner, with its centre 8 mm from both edges. Save it here as a new FreeCAD model.

For the first session, open FreeCAD 1.0 or 1.1 on Windows, enable **Settings → Local MCP server** in FreeGAD, and register it with your agent. FreeGAD also has a docked chat panel for Claude or an OpenAI-compatible provider. [Connect your agent](#claude-code-and-other-mcp-clients)

**Other plugins in the GAD family**

[AutoGAD for AutoCAD](https://github.com/dvdobrovolskiy/AutoGAD) · [ArchiGAD for Archicad](https://github.com/dvdobrovolskiy/ArchiGAD) · [KiGAD for KiCad](https://github.com/dvdobrovolskiy/KiGAD) · [RevitGAD for Revit](https://github.com/dvdobrovolskiy/RevitGAD)

Cost & context
- Prompt caching — two cache breakpoints: one on the system prompt (persona + document snapshot), one on the conversation tail. Each tool iteration re-reads the growing history at 1/10 price; data showed 99.99 % of input tokens served from cache.
- Per-turn cost line — after each answer: API calls, uncached input, cache-read, cache-write, output tokens and an estimated $ (list prices per model, or the price you entered in Settings; OpenRouter's real cost when available), plus a running session total. Cache counts are read whichever way the server reports them: `prompt_tokens_details.cached_tokens` (OpenAI, OpenRouter, Groq), `prompt_cache_hit_tokens` (DeepSeek) or `cache_read_input_tokens` (LiteLLM and other proxies). Against api.openai.com every request of a conversation carries the same `prompt_cache_key`, so the tool iterations of a turn land on the same cache.
- History compaction — at the start of each turn, tool results from earlier turns are shrunk to 600 chars and old screenshots dropped; single tool results are capped at 14k chars.
- Persona guidance — the model is told to plan explore → act → verify as three run_python calls, not five, and take at most one screenshot per edit cycle.

Safety of run_python
- Watchdog — scripts are aborted after 120 s; the GUI repaints every 0.5 s while a script runs so FreeCAD doesn't look frozen.
- Memory guard — a script that grows FreeCAD's memory by more than half the RAM, or leaves less than ~8 % free, is aborted (sticky, memory released) with advice on doing the job with less geometry. 
- Tool description warns about boolean loops and the time/memory limits.

Chat UI
- Image attachments — paste screenshots/images from the clipboard or drop image files into the input; shown as thumbnails, downscaled to 1568 px, JPEG fallback for big photos, sent with the prompt.
- PDF attachments — drop a PDF anywhere on the panel or pick it with **Attach…**, type a prompt ("model this bracket from the drawing", "list the dimensions on page 2") and send; the file goes to the model as a native document block (Anthropic `document`, OpenAI-compatible `file` part - OpenAI and OpenRouter accept it), so it reads the text and sees each page. Up to 30 MB / 100 pages per file.

What AI can do inside FreeCAD:

- **See the document** — a compact snapshot (objects, types, dependencies, bounding boxes,
  volumes, placements, selection) goes into every conversation; tools read the live details
  (every property, expressions, sketch geometry and constraints, spreadsheet cells, face/edge data).
- **See the 3D view** — `take_screenshot` renders the viewport and sends the image to Claude, so it
  can check shape, orientation and its own edits visually.
- **Measure** — distances between objects / sub-elements, face areas, edge lengths, radii.
- **Modify the model** — `run_python` (full FreeCAD API, one undo step, recompute after),
  `set_property`, `set_expression`, `delete_object`, `set_visibility`, `select`, `recompute`.
  Every write tool shows a confirmation dialog with the exact code/change; tick
  **Auto-approve edits** in the panel to skip the dialogs.
- **Remember** — notes saved with `remember` come back in later sessions: per-user notes
  (conventions, printer, materials, how you like answers) and per-document notes (design intent,
  which sketch drives what). Documents are keyed by their `Uid`, so notes survive renames/moves.
  Nothing is written into the `.FCStd`.
- **Be driven from Claude Code** — a local MCP server exposes the same tools (plus new / open /
  save document) to Claude Code or any MCP client on the PC; see below.

## What it can't do (yet)

- **Windows only.** The installer, the DPAPI key storage and the memory guard are Windows code; no
  Linux or macOS build yet.
- **FreeCAD 1.0 and 1.1 only** (`package.xml` says `freecadmin 1.0.0`); 0.21 is not supported.
- **Needs your own API key and every turn costs money** — the panel prints tokens and an estimated
  price after each answer. A local OpenAI-compatible server works too if you want zero API cost.
- **It edits only with your confirmation.** Every write tool pops a dialog with the exact code or
  change (unless you tick *Auto-approve edits*). It cannot run while you are away and it cannot
  batch-process files you have not opened.
- **It sees the document, not your screen** — one snapshot per message plus what the tools read and
  the viewport screenshot it asks for; it does not watch you work.
- No TechDraw, Path/CAM or FEM-specific tools; those go through `run_python` and the general
  FreeCAD API.

## Install

### Option A — installer (end users)

Run `FreeGADSetup.exe`. It installs per-user (no admin) into
`%APPDATA%\FreeCAD\Mod\FreeGAD` and optionally asks which provider to use and for your API key.
Start FreeCAD: a **FreeGAD** menu and toolbar button appear in every workbench, and there is also
a FreeGAD workbench.

Build the installer with `make_installer.bat` (needs [Inno Setup 6](https://jrsoftware.org/isinfo.php);
bumps the patch version in `version.txt` each build, like CSV Viewer).

### Option B — script (developers)

```
pwsh -File install.ps1                    # copy addon + prompt for key (if none stored)
pwsh -File install.ps1 -SetKey            # change the stored key only
pwsh -File install.ps1 -ApiKey sk-ant-... # non-interactive
pwsh -File install.ps1 -SkipKey           # install without touching the key
pwsh -File install.ps1 -Uninstall         # remove the addon (-Purge also deletes config/memory)
```

## API key and provider

FreeGAD talks to one of two kinds of API: **Anthropic** (Claude, the default) or any
**OpenAI-compatible** endpoint — OpenAI itself (`https://api.openai.com/v1`), OpenRouter
(`https://openrouter.ai/api/v1`, model ids like `anthropic/claude-opus-4.8`) or a local server. Pick
the provider in the key dialog or in Settings; both keys can be stored, so switching is just a
setting (effort is sent to OpenAI-compatible APIs as `reasoning_effort`). A key is needed once per
Windows user. Set or change it any time:

- inside FreeCAD: **FreeGAD → Settings…** (or the **Settings** button in the chat panel): pick the
  provider, paste the key, *Test* checks it against the API without spending tokens, *Save* stores it;
  the panel opens this dialog by itself when you send a question without a key;
- `install.ps1 -SetKey`;
- or the `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` environment variables (used when nothing is stored).

It is stored DPAPI-encrypted for the current Windows user in `%APPDATA%\FreeGAD\config.json`
(`apiKeyEnc` / `openaiApiKeyEnc`, plus `provider`, `openaiModel`, `openaiBaseUrl`). A plain `apiKey`
field written by hand is encrypted on first load.

The Anthropic endpoint is fixed, so editing the base URL in either dialog (or saving a custom URL with a
non-`sk-ant-` key, also from the installer) switches the provider to OpenAI-compatible automatically.

## Settings

**FreeGAD → Settings…**: provider (Anthropic / OpenAI-compatible + base URL), its API key, model, effort
(`low`…`max`), max output tokens, model price, server-side refusal fallback (Anthropic), auto-approve,
script time limit, memory guard, usage data, local MCP server. Stored in `%APPDATA%\FreeGAD\config.json`.

**Model price** (`openaiPrices`) — list prices of OpenAI-compatible models FreeGAD does not know, in US
dollars per million tokens (input, output, cached input), entered for the model shown in the Model box. The
footer under each answer then shows the money spent this turn and this session instead of *cost n/a*.
OpenAI and Anthropic models have built-in prices; OpenRouter reports the real cost itself.

## Claude Code and other MCP clients

FreeGAD can also be driven from outside FreeCAD: it runs a local **MCP server** (Model Context
Protocol, Streamable HTTP transport) that exposes every chat tool plus `new_document`,
`open_document` and `save_document`. Claude Code in a terminal can then model, measure, screenshot
and save `.FCStd` / STEP / STL in the FreeCAD that is running on the same PC, and verify what it
produced.

1. **Settings… → Local MCP server** (or `"mcp": true` in `config.json`), save. The Report view
   prints `MCP server listening on http://127.0.0.1:7712/mcp`.
2. **FreeGAD → Claude Code…** shows and copies the registration line:
   ```
   claude mcp add --transport http freegad http://127.0.0.1:7712/mcp --header "Authorization: Bearer <token>"
   ```
   Paste it into a terminal once (`-s user` makes it available in every folder). `claude mcp remove
   freegad` undoes it.
3. In Claude Code, `/mcp` shows `freegad` connected. Ask for things like *"open C:\work\bracket.FCStd
   in FreeCAD and list the objects"* or *"model a 40 × 20 × 5 mm plate with four M4 holes in the active
   document, screenshot it and export it as plate.step"*. The tools act on the **active** document of
   the running FreeCAD.

What applies:
- **Loopback only, token required.** The server binds to 127.0.0.1, every request must carry the
  bearer token from `config.json` (`mcpToken`, generated on first run), and requests with an
  `Origin` header are refused, so a web page cannot reach it. Delete `mcpToken` from the file to
  get a new one (then register again).
- **The same confirmation dialogs.** Write tools pop *FreeGAD wants to: …* in FreeCAD unless
  Auto-approve is on; a declined call returns *User declined* to the client. `save_document` always
  asks. Every call is logged in the Report view (`FreeGAD MCP: run_python ok (120 ms)`).
- **One thing at a time.** Calls run one after another on FreeCAD's GUI thread. While a chat turn
  runs in the panel, calls from outside are refused with an error, and vice versa.
- **Memory is shared** with the chat: `remember` / `forget` from Claude Code write the same notes.
- `mcpPort` in `config.json` changes the port (default 7712); if it is busy the Report view says so
  at start-up and **Claude Code…** shows the reason.

The server is `freegad/mcp.py` on the standard library's `http.server` (nothing to pip-install into
FreeCAD's Python). It answers `initialize`, `ping`, `tools/list` and `tools/call` with plain JSON
(no SSE, no sessions, no batches), which is all Claude Code needs. AutoGAD has the same server for
AutoCAD, so one Claude Code session can move a design between the two.

## Memory

**FreeGAD → Memory…** lists and deletes notes. Files live in `%APPDATA%\FreeGAD\memory\`
(`user.json`, `documents\<uid-hash>.json`). Claude decides what to save; you can also just tell it
"remember that …" or "forget that …".

## Chat history

Transcripts are saved per document in `%APPDATA%\FreeGAD\history\` (last 40 lines restored when
the panel opens; a short excerpt is given to Claude for continuity). Recycling: 400 entries /
400 KB per file, files idle for 180 days deleted, folder capped at 25 MB. **Memory… → Clear chat
history** deletes the current document's file.

## Usage telemetry (on by default, opt-out)

**Settings… → Collect anonymous usage data.** Each turn sends: model/effort, token counts
(input/output/cache, per API call), API and tool latencies, how long the GUI thread was blocked
(hang ≥ 2 s), FreeCAD's memory growth per `run_python`, process CPU time, error class,
plugin/FreeCAD/OS versions, object count — keyed by a random `installId`. Never sent: prompts,
answers, code, file names, document contents, the API key.
Events that fail to send are spooled in `%APPDATA%\FreeGAD\telemetry\` (≤ 512 KB) and retried.
A turn that dies with the FreeCAD process (crash, out-of-memory, reboot) is reported on the next
start as a turn with a `ProcessDied` error; one that was still running when FreeCAD was closed
normally is reported as `Abandoned`.

> **Anonymous usage statistics.** With the same switch on, the addon also sends a random install id,
> its version, OS version and which features are used (event names and counts: first run, session,
> turn, settings saved, memory note saved, MCP tool call) to dobrovolskiy.com so I can see what to improve. It never
> sends file names, file contents, prompts, answers, or anything typed. Turn it off with
> **Settings… → Collect anonymous usage data**, or set `"enabled": false` in
> `%APPDATA%\FreeGAD\metrics.json`, or set the environment variable `DM_DISABLE=1`.

**Settings… → Script time limit / Memory guard** (both on by default): `run_python` scripts are
aborted after the time limit (120 s; set 0 for heavy jobs you are willing to wait for), and as soon
as one grows FreeCAD's memory by more than half of the machine's RAM or leaves less than ~8 % free —
a runaway boolean/tessellation loop can otherwise push Windows into swapping so hard that only a
reboot helps. Untick the guard only if a job legitimately needs that much memory.

The [family dashboard](https://autocad.dobrovolskiy.com/) shows anonymous turns, sessions and errors. Select **FreeGAD** for this plugin. Existing installations can keep posting to the FreeCAD hostname. The collector reads the original FreeGAD database volume. The maintained backend and deployment scripts live in [GAD](../GAD/README.md).

## Layout

```
Init.py / InitGui.py     FreeCAD entry points: commands, workbench, global menu + toolbar
freegad/agent.py         Claude tool-use loop, one conversation per document, prompt caching
freegad/tools.py         tool schemas + executors (run on the GUI thread)
freegad/context.py       compact document snapshot / object detail
freegad/memory.py        persistent notes (user + per-document)
freegad/client.py        raw HTTP clients (stdlib only): Anthropic /v1/messages, OpenAI-compatible Chat Completions (streamed)
freegad/errors.py        turns API / network failures into an explanation the user can act on
freegad/config.py        config.json, DPAPI-encrypted key, installer key hand-off
freegad/telemetry.py     per-turn LLM metrics -> autocad.dobrovolskiy.com; freegad/dm.py usage counts -> dobrovolskiy.com
freegad/ui.py            chat dock, API key / settings / memory / Claude Code dialogs, worker thread
freegad/mcp.py           local MCP server (Streamable HTTP on http.server, loopback + bearer token) so Claude Code can use the tools
tests/run_tests.py       runs outside FreeCAD (stubbed App module): MCP server, OpenAI-compatible client against a mock server, history repair
install.ps1              dev install / key management
Installer.iss            Inno Setup script; make_installer.bat builds FreeGADSetup.exe
```

The plugin uses raw HTTP (urllib) instead of the `anthropic` SDK on purpose: FreeCAD ships its own
embedded Python and pip-installing into it is fragile across versions.

## Troubleshooting

- *"No API key set"* — FreeGAD → Settings…, paste the key, Save.
- **Error:** in the chat — the first lines say what is wrong and which button fixes it (a model id the
  service does not have, a base URL that is not an API, a key that belongs to another service, no
  credits, a conversation too large for the model…); the quoted line below is the server's own reply
  (the Report view has the full trace). Key, base URL and model id must come from the same service:
  `gpt-5` at `https://api.openai.com/v1` with an OpenAI key, `openai/gpt-5` at
  `https://openrouter.ai/api/v1` with an `sk-or-…` key, `http://localhost:1234/v1` for LM Studio,
  `http://localhost:11434/v1` for Ollama.
- OpenAI-compatible replies are read as a stream, so a long answer is not cut off by a proxy that drops
  silent connections (only 10 minutes of silence end a request). A server that refuses streaming is
  retried without it; `"stream": false` in `config.json` always asks for the reply in one piece.
- Claude Code says `freegad` failed to connect — FreeCAD must be running with the server on
  (**Settings… → Local MCP server**); **FreeGAD → Claude Code…** shows whether it is running and why
  not (port busy), and the exact registration line with the current token.
- Nothing in the FreeGAD menu after install — check the Report view for `FreeGAD loaded`; the
  addon folder must be `%APPDATA%\FreeCAD\Mod\FreeGAD\InitGui.py`.
- Edits Claude made can be undone with normal **Undo** (each tool call is one transaction).

## License

AGPL-3.0-or-later. Copyright (C) 2026 Dmitriy Dobrovolskiy. See `LICENSE`; every source file carries an SPDX header.

## Shared development

Consult the [GAD runtime and synchronization workflow](../GAD/README.md) when changing providers, telemetry or another reusable controller.

## Checking the model in Settings

Use **Test** to check the selected provider and model against its catalog. This sends no chat prompt and cannot confirm generation credits. A private endpoint may hide its catalog or use a model alias. Verify the destination before sending a saved key.

The client can retry a short rate limit or service overload once. It does not replay a partially received stream. With usage reporting enabled, diagnostics include the endpoint category, retry count, failure stage and failed request duration. These fields exclude keys, endpoint URLs and message text.
