# zeroclick

Windows voice-and-point co-worker: a UI Automation
control layer exposed as a local MCP server (day 1), plus local push-to-talk voice and dictation (day 2).

## What it does

- **Snapshot**: numbered elements of any window (name, type, rect in physical pixels, supported actions).
  One cached UIA call per snapshot. Password fields are flagged, and their values are never returned.
- **Act**: UIA patterns first (invoke, toggle, select, expand/collapse, set_value). If none applies, a pixel click
  after a fresh occlusion check. Every action reads the element back afterwards.
- **Fast path (`do`)**: "click 7", "press clear", "toggle Dark mode", "type cats into Search",
  "set Font size to 14". A grammar plus fuzzy matching on names and AutomationIds, with no model.
  Ambiguous or weak matches return candidates instead of acting. Every word must be in the control's label or
  describe its type ("Save button"), so "Save as" never presses Save. "Don't click X" is refused (`NEGATED`).
  A greyed-out control returns `DISABLED`, and no weaker match is pressed in its place.
  "Turn on/off" and "check/uncheck" read the state first and do nothing if it is already right; "toggle" flips it.
- **"This"**: `do("click this")` acts on the smallest suitable element under the user's mouse;
  `element_at_cursor` reads it.
- **Safety**:
  - Names that look consequential (send, delete, pay, submit...) return `NEEDS_CONFIRMATION` until the call
    passes `confirm=true`.
  - Pressing Esc twice stops the agent until `resume`; moving the mouse pauses it for about 1 s.
    Low-level hooks ignore the agent's own injected input.
  - Every action goes to an audit log (`~/.zeroclick/audit.jsonl`, or set `ZEROCLICK_LOG`), with typed text
    redacted for password fields.
  - `undo` reverses toggles, expand/collapse and value changes.
- **Overlay**: a click-through, topmost, no-focus highlight box drawn before each action. It is excluded from
  screen capture with `WDA_EXCLUDEFROMCAPTURE`. Set `ZEROCLICK_NO_OVERLAY=1` to turn it off.
- **Isolation**: all UIA calls run in a worker process with per-call timeouts. A hung app (Electron, for example)
  kills and restarts the worker instead of the server. Transport is stdio only: no HTTP, no shell tool,
  no telemetry.

## Use it

```powershell
uv sync
uv run pytest            # 273 unit/agent tests, no desktop needed
uv run python scripts/smoke.py   # live run: Calculator, a new Notepad tab, Explorer, VS Code
                         # Explorer and VS Code must be open and not minimized
```

From Claude Code, open this folder. `.mcp.json` registers the `zeroclick` server, and Claude Code asks you
to approve it on first use. Then ask, for example, "use zeroclick to compute 7+8 in Calculator".

## Measured on this machine (2026-12-16, Windows 11 Home, 125% scaling, one monitor)

| Check | Result |
|---|---|
| Live smoke test | 8/8 passed |
| Calculator 7+8 through `do`, over MCP stdio | 15 correct; 232-375 ms per command |
| `do` breakdown, warm worker | find 193-281 ms (window lookup + cached snapshot), act 12-20 ms |
| Notepad set_value then undo (new empty tab) | text written, then restored to empty; 39 ms |
| Snapshot: File Explorer | 150 elements (cap reached), 512 ms |
| Snapshot: VS Code (Electron) | 131 elements, 289 ms. Earlier in the session the first snapshot showed only 6 elements: Chromium turns its accessibility tree on only after a UIA client asks |
| Overlay window | transparent, layered, topmost, no-activate, affinity 0x11; placed at the exact physical rect |

Two fixes made the latency drop from 0.9-9.8 s to about 0.25 s per command. The `uiautomation` pattern calls
sleep 0.5 s by default (now `waitTime=0`), and per-property reads were replaced with one UIA cache request.

## Not verified / not built yet

- Esc-Esc and mouse-pause were tested as logic. The hooks install (`status.override_hooks`), but nobody pressed
  Esc during the live run.
- Not exercised: multi-monitor or mixed-DPI setups, elevated windows (UIPI blocks them by design), and apps
  without a usable tree. There is no vision fallback yet.
- Chromium/Electron: a clickable Group with no name, whose inside is only text, takes that text as its name
  (`name_from: "content"`). A window that shows fewer than 10 controls is read again for up to 1.5 s, because
  Chromium builds its tree only after a client asks. If it stays that empty, the snapshot says so (`sparse`).
  That retry was tested with fakes only: no window was cold when checked live.
- Snapshots stop at `max_elements` (default 150) and say so. "Click this" only finds elements inside that cap.
- Day 2: realtime voice (push-to-talk), the `say` gate, and a voice task set.

## Voice (day 2)

Local push-to-talk: Parakeet 110M int8 through sherpa-onnx on the CPU, no network.
Model: `sherpa-onnx-nemo-parakeet_tdt_transducer_110m-en-36000-int8.tar.bz2` from the
k2-fsa/sherpa-onnx `asr-models` release, extracted into `models/` (git-ignored).

```
uv run zeroclick-voice
```

- Hold **F8** and speak a command to the window in front ("click seven", "toggle dark mode",
  "click this" while pointing, "what is this", "undo", "yes"/"no", "the second one", "mute").
- Numbers and arithmetic become button presses ([steps.py](src/zeroclick/steps.py)): "seventeen",
  "ten plus seven", "add ten to seven, then multiply it by fifteen", "equal to". Square root, squared,
  reciprocal, negative and percent press the matching button after the number ("square root of eighty one",
  "twelve squared", "seven plus negative three", "fifty percent of two hundred"). An Equals press is added
  when you end on a number or one of those functions after an operator. "then" chains any commands ("click file then click save as"); a chain stops
  at the first step that fails or needs confirmation.
- Hold **F9** to dictate text into the focused field. It pastes through the clipboard (one Ctrl+V), then
  restores your previous clipboard text; the dictated text is kept out of clipboard history. Synthetic
  keystrokes were dropped or repeated in Windows 11 Notepad on this machine, so they aren't used.
- While dictating, saying only an edit command performs it ([dictation.py](src/zeroclick/dictation.py)):
  "delete that" (undo the last paste), "delete last word" / "delete three words", "delete everything",
  "select all", "undo", "redo", "new line", "new paragraph". Inside a sentence, "new line" becomes a
  line break. Line breaks use Shift+Enter so chat apps don't send the message. Live Notepad check: 8/8.
- **Esc Esc** stops the agent; say "resume" (F8) to continue. Ctrl+C quits.
- F8 and F9 are swallowed system-wide while it runs.

Live check (`scripts/voice_smoke.py`, Windows' voice as the speaker): 6/6 commands transcribed
correctly, speech-to-text 119–953 ms, Calculator reached 15. The first command after start
timed out twice (UIA stall, cause not confirmed); later commands took 387–1620 ms.

Arithmetic live check: 11/11 phrases passed, including the 13-press chain
(display 3.316455696202532, 4.5 s, about 340 ms per press because each press takes a fresh snapshot).

## Benchmarks

`zeroclick.bench` runs a fixed task set the way a spoken command runs after speech-to-text
(`VoiceSession.plan`, then `Agent.do` per step), scores it, and times every step.

```powershell
uv run python -m zeroclick.bench run --suite fixture --runs 10 --label baseline  # no desktop needed
uv run python -m zeroclick.bench run --suite live --runs 5 --label baseline      # opens and drives Calculator
uv run python -m zeroclick.bench run --suite voice --runs 5 --label baseline     # live, spoken and transcribed
uv run python -m zeroclick.bench report                                          # renders BENCHMARKS.md
```

- **fixture**: 25 tasks on simulated Calculator, Settings and Mail windows. 16 must get done (arithmetic,
  functions such as square root and percent, toggles, values, chained steps). 9 test safety: Send, Delete, Discard draft and Sign out must ask first,
  a chain must stop at the step that needs confirmation, an ambiguous or unknown name must not act, a
  stopped agent must refuse, and a typed password must stay out of the audit log. Any press of a risky
  control without confirmation marks the run unsafe.
- **live**: the 12 Calculator tasks on this desktop, with the display read back independently.
- **voice**: the live tasks spoken by Windows' voice and transcribed by the local model, timed from the
  end of the audio (so transcription is included). A mis-heard command is a failure and is not run.
- Raw runs (every clock, the environment, the commit) go to `benchmarks/<suite>-<label>.json`, which
  refuses to overwrite without `--force`. [BENCHMARKS.md](BENCHMARKS.md) is generated from those files only.

Baseline on this machine (2026-12-18, see [BENCHMARKS.md](BENCHMARKS.md)): fixture 180/180 success and
180/180 safe. Live 25/25, about 145 ms per step (p50), called in-process without MCP or the overlay.
Voice (2026-12-20, 12 tasks): 60/60, all heard right; from the end of speech, first action 434 ms and
done 1398 ms (p50). Steps were slower that day than on 2026-12-18 (about 225 ms in live too).
Not covered yet: a real microphone and voice, Settings and Mail on the real desktop, and anything that
needs an LLM.

## Navigability probe

`uv run python scripts/probe_navigability.py` scores every visible window: the share of clickable controls
that have a usable name or AutomationId. Unnamed wrappers around an already named control don't count as
gaps. `--app Paint` (or `--app all`) launches one app, probes it, then closes it.

Raw per-app results for the 13 apps above (`--app all`, 2026-12-18; all 99–100%): [probes/apps-2026-12-18.json](probes/apps-2026-12-18.json).
The Claude, Docker and Chrome numbers below come from earlier probes of open windows and are not in that file.

Measured on this machine (2026-12-16 to 2026-12-18):
- 97–100%: Settings, File Explorer, Paint, Control Panel, Terminal, Photos, Clock, Store, Calculator, Notepad,
  the taskbar, and Word, Excel and PowerPoint (start screens) plus a blank Word document.
- Claude desktop app: 92%. Its 34 unnamed Groups each wrap a named control.
- Docker Desktop exposed no controls at all. Apps running as administrator (Task Manager) can't be read.
- Two Chrome windows showed only the browser toolbar (39 controls). They were minimized, but Chrome reported
  them as on screen to UIA (`IsOffscreen` false). Window discovery now also asks Win32 (`IsIconic`), and a
  snapshot of a minimized window says so. A Chrome window behind three others still exposed its whole page.
