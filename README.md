[![Latest release](https://img.shields.io/github/v/release/faramir/terminal_log_replayer?sort=semver)](https://github.com/faramir/terminal_log_replayer/releases/latest)
[![License](https://img.shields.io/github/license/faramir/terminal_log_replayer)](https://github.com/faramir/terminal_log_replayer/blob/main/LICENSE)
![Python](https://img.shields.io/badge/Python-3.11%2B%20recommended-3776AB?logo=python&logoColor=white)
![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-64748b)
![Vibe coding](https://img.shields.io/badge/vibe%20coding-ChatGPT-412991)
[![Downloads](https://img.shields.io/github/downloads/faramir/terminal_log_replayer/total)](https://github.com/faramir/terminal_log_replayer/releases)

From lost source files to a terminal log replay application — an experiment in vibe coding with ChatGPT.

Terminal Log Replayer reconstructs recorded PuTTY terminal sessions, including ANSI colors and Vim screens, with precise navigation, regex search, bookmarks, persistent checkpoints, and parallel background processing.

The repository preserves the iterative development history, including mistakes, experiments, regressions, and improvements.

Open source • BSD-3-Clause • Python • Windows & Linux

## Download

Prebuilt standalone executables are available for Windows and Linux.

- **Windows:** Terminal-Log-Replayer.exe
- **Linux:** Terminal-Log-Replayer

[Download the latest release](https://github.com/faramir/terminal_log_replayer/releases/latest)

No separate Python installation is required to run the prebuilt executables.

# Terminal Log Replayer

**Replay recorded terminal sessions, inspect past screens, and recover visible text.**

Terminal Log Replayer is a small local desktop application for reviewing
**PuTTY** terminal logs recorded with **Session logging → All session output**.
Instead of opening a log full of escape sequences in a text editor, the tool
reconstructs the terminal screen as it changed over time: colors, cursor
movement, screen clearing, scrolling, alternate screen buffers, and full-screen
programs such as Vim.

This project was **vibe-coded with ChatGPT**, through iterative testing and
feedback from real use. The original motivation was practical: recover visible
content from terminal logs after files had already been modified or deleted.
Its Git history preserves the successive source snapshots, experiments,
regressions, and fixes.

- **Current documented snapshot:** v30 (pyte backend)
- **Project initiator, tester, and ChatGPT collaborator:** **Marek Nowicki**
- **Repository:** <https://github.com/faramir/terminal_log_replayer>
- **License for this project:** BSD-3-Clause

The project is independent of PuTTY and is not affiliated with or endorsed by
its developers. The name *PuTTY* is used only to identify the supported log
format.

## Features

- Reconstruct terminal screens from ANSI/VT control sequences.
- Replay logs interactively and move through them by byte, stream unit, or
  saved screen frame.
- Preserve important intermediate states around destructive terminal events,
  such as screen clears and buffer switches.
- Search in three modes:
  - raw log,
  - ANSI-stripped log,
  - reconstructed terminal screens.
- Support **regular expressions** and case-sensitive matching.
- Select and copy visible text, copy the whole screen, or save the screen as
  plain text.
- Create named bookmarks directly on the timeline.
- Reuse persistent checkpoints and optionally process logs in background worker
  processes.
- Retry failed background segments without discarding already valid cache.
- Choose fonts, themes, geometry, Vim mode, and decoding options.
- Show **About** and **Licenses** dialogs directly in the application.

![How the log replayer processes a terminal log](docs/images/replay-flow.svg)

*Conceptual overview of the replay process (diagram, not an application screenshot).* 

## Screenshots

The screenshots below show v29; the controls and terminal engine are retained, but v30 combines the timeline and slider into one track.

### Main window

![Main application window](docs/images/main-window.png)

*Actual v29 screenshot*

The main window shows the reconstructed terminal screen, transport controls,
status/progress information, the timeline, and scrollbars. Bookmarks can also
be added to the timeline.

### Search dialog

![Search dialog](docs/images/find-text.png)

Search supports raw-log search, ANSI-stripped search, reconstructed-screen
search, and Python regular expressions.

### Background processing

![Background processing](docs/images/background-processing.png)

Background indexing and cache generation can run independently while you browse
already available frames.

### Terminal and decoding settings

![Terminal and decoding settings](docs/images/terminal-and-decoding.png)

Geometry, decoding, periodic frame interval, background workers, Vim mode,
and copy behavior are configurable.

## 1. Record the correct PuTTY log format

1. Open **PuTTY Configuration**.
2. Go to **Session → Logging**.
3. Select **All session output**.
4. Choose a log file path.
5. Connect normally and use the session as usual.

![PuTTY configuration with All session output selected](docs/images/putty-session-logging.png)

This tool expects logs recorded in the **All session output** mode. Other
logging modes may not contain enough information to reconstruct the screen.

## 2. Requirements and installation

### Runtime requirements

- Python **3.11+** is a practical starting point.
- A graphical desktop environment.
- **Tkinter / Tcl-Tk** for the GUI.
- **pyte** for terminal emulation.
- `wcwidth` is installed automatically as a dependency of `pyte`.
- Sufficient free disk space for cache and checkpoints.

**Important:**
- **Tkinter is not installed from pip.** It is normally included with Python on
  Windows and available as a system package on Linux (for example `python3-tk`
  on Debian/Ubuntu).
- The direct third-party runtime dependency installed with pip is **`pyte`**.
  You can install it either explicitly or through `requirements.txt`.

### Get the source

```bash
git clone https://github.com/faramir/terminal_log_replayer.git
cd terminal_log_replayer
```

### Linux / WSL (Debian or Ubuntu)

```bash
sudo apt update
sudo apt install python3 python3-venv python3-tk

cd /path/to/terminal_log_replayer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install pyte==0.8.2
# or: python -m pip install -r requirements.txt
python -m tkinter   # optional GUI self-check
python putty_replay.py
```

### Windows (PowerShell)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install pyte==0.8.2
# or: .\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tkinter
.\.venv\Scripts\python.exe putty_replay.py
```

If `py` is unavailable, replace it with the full path to `python.exe`.

## 3. Usage

Start the program and open a log through **File → Open...**, or pass the log
path directly on the command line:

```bash
python putty_replay.py "/path/to/session.log"
```

```powershell
.\.venv\Scripts\python.exe putty_replay.py "C:\Logs\session.log"
```

Once packaged, the same applies to the executable:

```bash
./terminal-log-replayer "/path/to/session.log"
```

```powershell
.\Terminal-Log-Replayer.exe "C:\Logs\session.log"
```

### Main controls

- **Play / Pause / Stop** to replay the stream.
- **Left / Right / Up / Down** to move by a single stream unit.
- **Shift + Arrow** to move by a larger configured unit step.
- **Ctrl + Arrow** to move between saved screen frames.
- **Page Up / Page Down** to jump by many saved frames.
- **Ctrl+F** to search.
- **F3 / Shift+F3** for next / previous match.
- **Ctrl+B** to add a bookmark.
- **Ctrl+S** to save the current screen as text.
- **Ctrl+C** to copy selected text.
- **Ctrl+R** to reload after changing terminal settings.

### Timeline behavior

- The slider addresses **byte positions**, not original wall-clock time.
- Checkpoint markers and bookmarks appear on the timeline.
- Click or drag the integrated timeline slider; release to seek. Double-click to add or edit a bookmark.
- Hover over any segment for its state, byte offset and percentage.
- Open **Help → Timeline legend...** for a graphical explanation of the colors and markers. Green is ready cache; amber is reported worker progress, not a readable live preview. Red marks errors on a separate lane. Blue diamonds are real saved emulator checkpoints.
- Right-clicking timeline elements provides additional actions.

## 4. Search and regular expressions

The search dialog offers three modes:

| Mode | Meaning | Typical use |
| --- | --- | --- |
| **Raw log (fastest)** | Search the original bytes directly | Best for speed |
| **ANSI-stripped log (no emulation)** | Search a cleaned text stream with escape sequences removed | Good compromise |
| **Reconstructed terminal screens** | Search what was visible on reconstructed screens | Most screen-oriented |

Regular expressions use Python's `re` syntax.

Examples:

| Pattern | Example use |
| --- | --- |
| `\bERROR\b` | Find the exact word ERROR |
| `\b(class\|interface\|record)\s+\w+` | Find Java declarations |
| `(?m)^import\s+.*;` | Find Java imports |
| `(?s)BEGIN.*?END` | Multiline span |

Fast modes search log data directly; reconstructed-screen search depends on
available frames and replay state.

## 5. Geometry, Vim mode, and decoding

Open **Settings → Terminal and decoding...** to configure:

- terminal **columns** and **rows**,
- **auto geometry** scan,
- **encoding**,
- periodic frame interval,
- **DEC graphics**,
- background read-ahead,
- **Vim mode**,
- trimming trailing spaces when copying,
- checkpoint density,
- number of parallel workers,
- Shift+arrow step size.

If screen reconstruction looks wrong, especially in Vim, try disabling auto
geometry and enter the original terminal size manually.

## 6. Background processing, cache, and retries

The application distinguishes between:

- **saved frames** (screen images),
- **checkpoints** (resume states for the emulator),
- **temporary cache**,
- **background indexing and rendering**.

Background processing can:

- index the log,
- generate cache for log segments,
- retry failed segments,
- keep already valid segments while repairing only faulty ones.

In v30 the proven pyte emulator, checkpoint format and worker architecture are retained. Background analysis is enabled by default for new configurations, and the editable worker count defaults to Auto (available logical CPUs minus one, minimum 1 and maximum 64). Existing saved preferences are preserved. The checkpoint percentage remains adjustable. The indexer shares the worker limit. The default periodic frame interval is now 32 KiB (32768 bytes), instead of 256 bytes. The selector also offers 64 KiB (65536 bytes) and 128 KiB (131072 bytes). This reduces periodic screen sampling during indexing and rendering; semantic screen-event boundaries and exact stream-unit navigation are unchanged. A larger interval may omit intermediate states from the saved frames and reconstructed-screen searches. Use a smaller interval when detailed recovery is needed. Changing the interval selects a different checkpoint cache; existing global and per-log settings are preserved. The first-pass indexer still needs sequential emulation and screen comparisons to maintain global frame numbering, so more render workers do not necessarily accelerate a cold index. The optimized indexer avoids constructing styled runs for identical raw rows, and stops comparing rendered rows after detecting a real screen change. It still captures every dirty row for the next comparison and falls back to the original styled-run comparison when necessary. Emulation, frame boundaries, checkpoint serialization and renderer validation are unchanged.

### Optional index benchmark

The application does not create persistent performance diagnostic logs. If you used a preview of v30 that created `replay-data/diagnostics/`, you can remove that directory after closing the application. Normal settings, checkpoints, and temporary worker/cache files are unaffected. The background information panel shows live progress. For an optional benchmark, the following command prints the results to the terminal and removes its temporary data on normal completion.

To compare the new indexer with the original on a small log, use the same geometry, encoding, Vim/graphics mode, checkpoint density and periodic interval for both runs:

```bash
python benchmark_index.py session.log --cols 237 --rows 64 --batch 32768 --checkpoints 5 --compare-reference
```

This runs two cold indexes sequentially in separate temporary directories (no GUI or competing render processes), prints elapsed time and throughput and compares final frame counts, checkpoint offsets and compressed checkpoint SHA-256 hashes. It never writes to the application's checkpoint cache. For a single optimized run omit `--compare-reference`. A hash mismatch is a reason to investigate, not proof by itself that the rendered screens differ. Start with a short log, since the comparison can be slow. The original indexer is still available for troubleshooting: on Linux/WSL launch `TLR_REFERENCE_INDEX=1 python putty_replay.py`; in PowerShell set `$env:TLR_REFERENCE_INDEX = '1'` before launching. If investigating a suspected checkpoint discrepancy, use fresh checkpoints for the chosen log/settings rather than resuming the suspect ones.


The Rust backend was evaluated experimentally but not adopted because some real logs did not reproduce correctly. Only the UI and reporting improvements were backported. The original LGPL requirements remain applicable.

## 7. About and Licenses dialogs

Under **Help** the application now includes:

- **About...** — basic project information, version, repository URL,
  authorship/initiative information, and project context.
- **Licenses...** — embedded and discovered license texts for the project and
  used libraries.

This makes it possible to distribute a single-file executable while still
showing key licensing information directly inside the app.

### Embedded licensing notes

The application embeds:

- the project BSD-3-Clause license,
- GNU LGPL v3 text,
- GNU GPL v3 text,
- collected or discovered third-party notices when available.

When building a release executable, use `prepare_licenses.py` first to collect
build-time licensing information into `embedded_licenses.py`.

## 8. Build a single-file executable

PyInstaller can bundle the application into a single-file executable.

### Linux

```bash
python -m pip install pyinstaller
python prepare_licenses.py
python -m PyInstaller --noconfirm --clean --onefile --windowed \
  --copy-metadata pyte --copy-metadata wcwidth \
  --name terminal-log-replayer putty_replay.py
```

### Windows

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe prepare_licenses.py
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --copy-metadata pyte --copy-metadata wcwidth --name Terminal-Log-Replayer putty_replay.py
```

### Windows EXE from WSL without Wine

A practical approach is to use **WinPython 64-bit dot** (not `dotf`, unless you
specifically want the free-threaded build).

Example outline:

```bash
WINPY='/mnt/c/Tools/WinPython/python/python.exe'
cd /mnt/c/Projects/terminal_log_replayer
"$WINPY" -m venv "$(wslpath -w "$PWD/.venv-win")"
PYTHON="$PWD/.venv-win/Scripts/python.exe"
"$PYTHON" -m pip install -r "$(wslpath -w "$PWD/requirements.txt")"
"$PYTHON" -m pip install pyinstaller
"$PYTHON" "$(wslpath -w "$PWD/prepare_licenses.py")"
"$PYTHON" -m PyInstaller --noconfirm --clean --onefile --windowed \
  --copy-metadata pyte --copy-metadata wcwidth \
  --name Terminal-Log-Replayer \
  "$(wslpath -w "$PWD/putty_replay.py")"
```

## 9. Privacy and limitations

- Logs can contain sensitive data: passwords, tokens, file names, host names,
  code, and command history.
- Reconstructed screens may miss some intermediate states.
- Replay timing is synthetic.
- Terminal resize changes are not always reconstructible from the log.
- This is an experimental AI-assisted utility, not a forensic-grade recovery
  tool.

## 10. License and dependencies

The project's own source code is released under **BSD-3-Clause**.

Main dependencies:

| Component | Role | License |
| --- | --- | --- |
| `pyte` | Terminal emulation | LGPL v3 |
| `wcwidth` | Unicode cell width | MIT |
| Python / Tkinter / Tcl-Tk | Runtime and GUI | PSF / BSD-style terms |
| PyInstaller | Optional packaging tool | GPL-2.0 with bundling exception |

See:

- [LICENSE](LICENSE)
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
- [licenses/LGPL-3.0.txt](licenses/LGPL-3.0.txt)
- [licenses/GPL-3.0.txt](licenses/GPL-3.0.txt)

## 11. Development history

The repository preserves historical version snapshots from **v1** onward.
Version **v4** based on the native library experiment was intentionally omitted.
Each historical version is represented by a commit and tag describing what
changed and why.

Use:

```bash
git log --reverse --decorate
```

or compare versions directly, for example:

```bash
git diff v23 v30
```

The repository contains **source history**, documentation, build helpers,
licenses, and screenshots, but **no private logs, cache, or recovered user
content**.
