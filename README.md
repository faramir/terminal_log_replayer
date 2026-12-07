# Terminal Log Replayer

**Replay recorded terminal sessions, inspect past screens and recover visible text.**

A small, local desktop application for reviewing PuTTY terminal logs recorded
with **Session logging → All session output**. Instead of opening a file full
of escape sequences in a text editor, replay the terminal screen as it changed:
colors, cursor movement, screen clearing, scrolling and full-screen programs
such as Vim.

This application was **vibe-coded with ChatGPT**, through iterative feedback
from real use. Its Git history documents the successive source snapshots,
experiments, regressions and fixes. The original motivation was to recover
visible portions of accidentally deleted files from existing terminal logs.
The project is independent of PuTTY and is not affiliated with or endorsed by
its developers. The name PuTTY is used solely to identify the supported input.

> Current documented snapshot: **v28**. The GUI currently uses Polish labels;
> this README provides their English equivalents. The original source file
> and historical window titles have been retained.

## What it can do

- Reconstruct terminal screens from ANSI/VT control sequences, including many
  alternate-screen and color operations used by Vim.
- Play, pause, scrub through the byte timeline, step by individual stream units
  or jump between saved screen snapshots. A stream unit can be a Unicode
  character or a complete escape sequence, rather than a single byte.
- Preserve important screen states around clearing/resetting the screen and
  switching buffers, independently of the periodic snapshot interval.
- Search the raw log, an ANSI-stripped text stream, or reconstructed screens,
  with optional Python regular expressions and case-sensitive matching.
- Select and copy text, copy the complete screen, or export the screen as text.
- Create named bookmarks directly on the timeline; remember recent files,
  positions, geometry, fonts, window settings and bookmarks.
- Choose fixed-width fonts, dark/light themes and contrast correction.
- Reuse sparse persistent checkpoints; optionally index and render segments
  in background processes, report progress and retry failed segments.

![How the log replayer processes a terminal log](docs/images/replay-flow.svg)

*Conceptual overview, not an application screenshot.*

## 1. Record the right kind of log in PuTTY

1. Open the PuTTY configuration window and select **Session → Logging**.
2. Select **All session output** (not Printable output or SSH packets).
3. Choose a log file name. For example,
   `C:\Logs\&Y&M&D_&T_&H_putty.log` uses PuTTY's date, time and host
   substitutions to distinguish sessions. Create the target directory first.
4. Choose the handling of an existing log file. A separate file for each
   session is preferable to appending unrelated sessions. Frequent flushing
   can help retain recent output. The screenshot shows append mode; it is not
   a requirement for this tool.
5. Save the PuTTY session configuration if desired, then connect normally.

![PuTTY configuration with Session Logging and All session output selected](docs/images/putty-session-logging.png)

The raw output log records what the terminal received, not necessarily every
keystroke, the contents of every file, exact playback timing or terminal window
size changes. The screenshot is a configuration example, not a real session
log. See the [PuTTY documentation](https://www.chiark.greenend.org.uk/~sgtatham/putty/docs.html).

## 2. Requirements and installation

- Python 3.11 or newer is a practical starting point (3.11/3.12 for
  source use; a conventional 3.13 WinPython build for packaging).
  This is guidance, not a verified minimum or a complete compatibility matrix.
- A graphical desktop and Tkinter / Tcl/Tk. Linux needs a display server;
  WSL2 needs WSLg or a working X server. Native Windows does not need WSL.
- `pyte` (terminal emulation), with `wcwidth` installed transitively by pip.
- Enough free disk space for temporary frame caches, especially for large logs.
  The script or executable directory must be writable.

No native terminal backend, C compilation or additional GUI framework is
required. PyInstaller is optional and only needed to build an executable.

### Linux / WSL (Debian or Ubuntu)

```bash
sudo apt update
sudo apt install python3 python3-venv python3-tk

cd /path/to/terminal-log-replayer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m tkinter   # opens a small test window; close it to continue
python putty_replay.py
```

On other distributions install the equivalent Tk and venv support. Windows
files can be opened from WSL using paths such as `/mnt/c/Logs/session.log`.

### Windows (PowerShell)

Use a normal Python distribution with Tkinter, or the portable WinPython
interpreter described in the build section below. In the repository directory:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tkinter
.\.venv\Scripts\python.exe putty_replay.py
```

Calling the venv interpreter directly avoids changing PowerShell's activation
policy. If `py` is not available, replace `py -3` with the full path to a suitable
`python.exe`. Tkinter is part of the Python distribution; do not install an
unrelated package named tkinter from pip.

## 3. Using the application

Open a log with **Plik → Otworz...** (File → Open), or use `Ctrl+O`. The
file picker opens near the current or recently opened log, and shows its size
before loading. The v28 script also accepts a log path as its first command-line
argument:

```bash
python putty_replay.py "/path/to/session.log"
```

```powershell
.\.venv\Scripts\python.exe putty_replay.py "C:\Logs\session.log"
```

Once an executable has been built, the same argument works with
`./terminal-log-replayer "/path/to/session.log"` on Linux or
`& .\Terminal-Log-Replayer.exe "C:\Logs\session.log"` in PowerShell.
One window is intended for one log. Launch separate instances for different logs.

### Navigation and keyboard shortcuts

| Shortcut / control | Action |
| --- | --- |
| Left / Up, Right / Down | Previous / next stream unit |
| Shift + arrow | Larger unit step (16 by default; configurable) |
| Ctrl + arrow | Previous / next saved screen snapshot |
| Page Up / Page Down | Jump 100 saved snapshots |
| Single / double transport arrows | Single / configured larger unit step |
| Shift + transport arrow | Jump 1 or 100 saved snapshots |
| Play / Pause | Replay at the target stream-units-per-second rate (`Znaki/s`) |
| Stop | Cancel foreground work, or pause background work when idle |
| Ctrl+F / F3 / Shift+F3 | Find / next result / previous result |
| Ctrl+B | Add a named bookmark |
| Ctrl+C / Ctrl+A | Copy selected text / select the terminal screen |
| Ctrl+S | Save current screen as text |
| Ctrl+Plus / Ctrl+Minus | Change font size |
| Ctrl+R | Reload with updated terminal settings |

The slider addresses byte positions, not elapsed time. Double-click the
slider or marker area to add a bookmark; double-click an existing bookmark
or use its right-click menu to rename it. Right-click also offers deletion.
Hover over markers to see their name and byte offset. Text selection pauses
playback. Copying can remove trailing spaces while preserving indentation.

### Geometry, fonts and display

Use **Ustawienia → Terminal i dekodowanie...** (Settings → Terminal and
decoding). The automatic geometry scan examines the entire log and selects a
single estimated geometry. If Vim status text wraps into the code area or
text is misplaced, set the original columns and rows manually, then reload.
Terminal resize events are not reliably recorded in this format; logs with
multiple sizes may not replay perfectly with one fixed geometry. Adjusting
the application window or font is not the same as changing the emulated size.

In **Widok** (View), choose a theme (`Dark`, `Light`, `Dracula`, `Solarized Dark`,
`Original`), contrast correction or **Czcionka terminala...** (Terminal font).
Choose an available monospace font or enter its name; `Auto` selects one.
Consolas on Windows and DejaVu Sans Mono on Linux are good starting points.
The current terminal screen is distinct from the area outside its bounds.

## 4. Search and regex

Press `Ctrl+F` to select a search mode and direction. Searching from the start
is also available. Prefer the fast modes for large logs.

| Mode | What it searches | Trade-off |
| --- | --- | --- |
| Raw log (`Surowy log`) | Original bytes using memory mapping | Fastest; escape sequences may split visible text |
| ANSI-stripped (`Log bez sekwencji ANSI`) | Temporary stream with control sequences removed | Fast after initial extraction; not a reconstruction of cursor effects |
| Reconstructed screens (`Odtworzone ekrany terminala`) | Saved terminal images | Can find text assembled through cursor movement; slower and sampled |

Enable **Wyrazenia regularne (Python re)** for regular expressions, and
**Rozrozniaj wielkosc liter** for case-sensitive matching. Examples:

| Pattern | Example use |
| --- | --- |
| `\bERROR\b` | Find a whole word |
| `\b(class\|interface\|record)\s+\w+` | Find Java declarations |
| `(?m)^import\s+.*;` | Find import statements at line starts |
| `(?s)BEGIN.*?END` | Match a multiline span |

In the fast modes, regex works on bytes and case-insensitive matching is
ASCII-oriented. Unicode regex semantics are available in screen mode.
Searches can be cancelled with Stop; the last result or no-match report is
available in the Search menu. Arbitrary regex cannot always report an exact
percentage or be interrupted immediately in screen mode. Fast searches locate
byte offsets, then reconstruct the screen through the end of the match using
an appropriate available resume state. Finding bytes and rendering a screen
are separate operations; the matched text may have been overwritten or hidden.

## 5. Large logs: checkpoints and background processing

A saved frame is an image of the terminal; a checkpoint also stores the
emulator state needed to resume decoding. Large I/O blocks are not themselves
frames. Some important screen events create extra snapshots between periodic
snapshots. Fine navigation replays to an exact position when needed.

Enable **Ustawienia → Analiza w tle** (Background analysis) and set the
checkpoint interval and worker count in the terminal settings. A practical
starting point is 5% checkpoints, 2 workers and a periodic snapshot interval
of 4096 bytes; tune according to log size, CPU and disk space. Smaller intervals
save more states. The optional Vim mode reduces some intermediate snapshots;
turn it off when recovering fleeting edits. The first complete pass still
requires sequential emulation to discover valid checkpoint states. With
compatible checkpoints, independent processes can render separate intervals.

![Timeline markers and background processing states](docs/images/timeline.svg)

*Diagram of the v28 timeline semantics, not an actual screen capture.*

- Green: ready cached frames; gray: not yet rendered.
- Amber: active generation; pale amber: retry pending or retrying.
- Red: a failed/rejected segment. The app attempts up to two automatic retries
  (after 1 and 3 seconds). Right-click to retry that segment or view details;
  **Ponow bledne fragmenty** retries failed segments without deleting good cache.
- Blue line and diamonds: indexing progress and checkpoints, respectively.
- Orange bookmarks and purple searched range are separate indicators.

Hover or click the information button for geometry, position, cache size,
progress, worker diagnostics and errors. The background tasks can be paused
and resumed independently of the current view. An indexed range does not
necessarily have all frames rendered yet.

### Local data and cache

The application stores data in a writable `replay-data/` directory next to
`putty_replay.py` or the frozen executable:

```text
replay-data/
  settings.json       # recent paths, bookmarks, resume positions, preferences
  checkpoints/        # persistent emulator states keyed by log/settings
  ...                 # temporary frame/worker/search/anchor data
```

Temporary files are intended to be removed at normal shutdown. Checkpoints
can remain across sessions; changing log signatures, geometry, emulation
settings or library versions can invalidate their reuse. Use **Zarzadzaj
cache...** (Manage cache) or **Usun checkpointy** (Delete checkpoints) to
reclaim space. Bookmarks are separate from cache. Stop other instances before
mass deletion. Temporary state can remain after a crash. Never copy cached
state or user settings into a public repository.

## 6. Build a single-file executable

[PyInstaller](https://pyinstaller.org/) can bundle the interpreter, Tk and
Python dependencies into one executable. It builds for the OS and architecture
of the running build interpreter; it is not a Linux-to-Windows cross-compiler.
The executable normally extracts dependencies to a temporary directory on
launch. End users do not need a separate Python installation, but Linux still
needs compatible native libraries and a graphical environment. Build on a
suitably old supported Linux distribution to reduce glibc compatibility issues.

### Linux (or WSL, producing a Linux executable)

In the activated environment from section 2:

```bash
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed \
  --copy-metadata pyte --name terminal-log-replayer putty_replay.py
./dist/terminal-log-replayer
```

### Windows (native Python)

In PowerShell, with the Windows virtual environment from section 2:

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --copy-metadata pyte --name Terminal-Log-Replayer putty_replay.py
.\dist\Terminal-Log-Replayer.exe
```

### Windows EXE from WSL without Wine or a system-wide Python install

Download the ZIP of **64-bit WinPython `dot`**, with a conventional CPython
interpreter (for example 3.13), from the [WinPython release archive](https://winpython.github.io/releases.html).
`dot` is the minimal portable distribution. `dotf` is free-threaded; this
project uses separate processes for parallelism, so the `f` variant offers
no required benefit and may complicate packaging. `slim` and `slimf` include
many unnecessary packages. Ensure that the chosen build includes working Tk.

Extract the ZIP to a directory on the Windows drive (e.g. `C:\Tools\WinPython`).
From WSL, work in a Windows-accessible repository directory such as
`/mnt/c/Projects/terminal-log-replayer`. Find the actual interpreter path:

```bash
find /mnt/c/Tools/WinPython -iname python.exe
```

Replace the example path below with the one found. These commands invoke the
Windows interpreter via WSL interoperability, rather than installing Python
in the Windows system or running Wine. Create a separate Windows venv so the
portable base remains clean:

```bash
WINPY='/mnt/c/Tools/WinPython/python/python.exe'
cd /mnt/c/Projects/terminal-log-replayer
"$WINPY" --version
"$WINPY" -m tkinter
"$WINPY" -m venv "$(wslpath -w "$PWD/.venv-win")"
PYTHON="$PWD/.venv-win/Scripts/python.exe"
"$PYTHON" -m pip install -r "$(wslpath -w "$PWD/requirements.txt")"
"$PYTHON" -m pip install pyinstaller
"$PYTHON" -m PyInstaller --noconfirm --clean --onefile --windowed \
  --copy-metadata pyte --name Terminal-Log-Replayer \
  "$(wslpath -w "$PWD/putty_replay.py")"
```

The result is `dist/Terminal-Log-Replayer.exe`, which runs natively on Windows.
If the Tk test fails, choose a WinPython build with Tcl/Tk support before
attempting packaging. A normal Windows Python install also works. The metadata
option is needed because checkpoint compatibility includes the version of pyte.
Keep the executable in a writable directory; `replay-data/` stays outside the
single-file bundle. For release builds, record the exact dependencies and
verify the executable's GUI, clipboard, search and background workers.

**Before distributing executables publicly**, read
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), especially the LGPL requirements
for bundled pyte. The build commands are for local use and do not alone create
a complete compliant binary release package.

## 7. Privacy, limitations and project status

- Logs and reconstructed screens are processed locally; the tool does not
  connect to a remote host or execute recorded terminal commands. The Windows
  clipboard bridge under WSL uses a local PowerShell invocation when available.
- Logs, exports, clipboard contents and cache can contain passwords, tokens,
  hostnames, file paths and proprietary code. Treat them as sensitive. Do not
  publish them; sanitize any screenshots or example logs. The `.gitignore`
  helps but cannot protect arbitrary filenames or prevent forced adds.
- Use trusted local checkpoint files; do not exchange or import other users'
  serialized cache. Delete cache if its origin is uncertain.
- A replay cannot recover text that was never transmitted to the terminal.
  Screen snapshots can still miss intermediate states; fine stepping and raw
  search may help. Geometry and escape handling are approximations, not full
  PuTTY emulation. Playback speed is synthetic, not original session timing.
- This is an experimental, AI-assisted project, not a forensic recovery tool.
  Historical tests were incomplete, and not all features or frozen builds
  received full end-to-end testing. Use copies of important logs. The history
  is preserved as development snapshots, not a set of certified releases.

## 8. License and dependencies

The project's own source uses [BSD-3-Clause](LICENSE). See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for attribution, upstream links
and standalone distribution guidance. Main dependencies:

| Component | Role | License |
| --- | --- | --- |
| [pyte](https://pypi.org/project/pyte/) | ANSI/VT terminal emulation | LGPL v3 |
| [wcwidth](https://github.com/jquast/wcwidth) | Unicode cell width (transitive) | MIT, upstream notices |
| [Python](https://docs.python.org/3/license.html) / [Tcl/Tk](https://www.tcl-lang.org/software/tcltk/license.html) | Runtime and GUI | PSF and other applicable terms / BSD-style |
| [PyInstaller](https://pyinstaller.org/en/stable/license.html) | Optional executable builder | GPL-2.0 with bundling exception; selected Apache-2.0 files |

The source repository does not ship third-party binaries. The project name
is descriptive; no rights in PuTTY's name or branding are claimed.

## 9. Development history

Each tagged source snapshot records what changed and why. Use `git log --reverse`
to read the history, or `git diff v23 v28` to compare versions. This documentation
was prepared retrospectively and placed before the historical source snapshots
for a readable repository landing page. Not all historical code versions work
with today's settings or cache. No original private conversation, terminal log,
recovered source code, or user-generated cache is included.
