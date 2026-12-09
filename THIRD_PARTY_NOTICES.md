# Third-party notices and binary distribution

The project source code is offered under BSD-3-Clause (see `LICENSE`). This
license does not replace the licenses of independently installed or bundled
third-party components. No third-party library source or binary is vendored in
this source repository. The following references are for the v30 application;
the exact dependency inventory of any executable depends on its build.

The application also includes **Help → Licenses...**, which can display
project and collected third-party license texts from inside the running
program. That convenience does not replace the separate legal obligations of a
public binary release.

| Component | Role | License / authoritative notice |
| --- | --- | --- |
| [pyte](https://github.com/selectel/pyte) | Terminal emulation; direct runtime dependency | LGPL v3; [upstream license and authors](https://github.com/selectel/pyte/blob/master/LICENSE), [AUTHORS](https://github.com/selectel/pyte/blob/master/AUTHORS), [0.8.2 release on PyPI](https://pypi.org/project/pyte/0.8.2/) |
| [wcwidth](https://github.com/jquast/wcwidth) | Character width; dependency of pyte | MIT, with upstream attribution notices; [LICENSE](https://github.com/jquast/wcwidth/blob/master/LICENSE) |
| [CPython](https://www.python.org/) | Interpreter and standard library, including tkinter | PSF and other applicable licenses; [Python license](https://docs.python.org/3/license.html) |
| [Tcl/Tk](https://www.tcl-lang.org/) | GUI runtime used through tkinter | BSD-style terms; [Tcl/Tk license](https://www.tcl-lang.org/software/tcltk/license.html) |
| [PyInstaller](https://pyinstaller.org/) | Optional packaging tool | GPL-2.0 with a special exception for generated bundles; some files Apache-2.0; [license and exception](https://pyinstaller.org/en/stable/license.html) |
| [WinPython](https://winpython.github.io/) | Optional portable Windows build environment, not an app dependency | [Upstream project and notices](https://github.com/winpython/winpython); each included package has its own license |

PuTTY is an independent terminal/SSH client, not bundled or linked by this
project. Its name identifies the supported log format; no endorsement or
association is implied. The documentation includes a configuration screenshot
for interoperability instructions, not a project logo.

## Source-only publication

The source uses pyte through its Python API and can be run with a separately
installed, replaceable copy of the library. Both MIT and BSD-3-Clause are
permissive licenses suitable for the application's own code; neither removes
LGPL obligations for redistributed library code. The GNU license texts are
provided in [licenses/LGPL-3.0.txt](licenses/LGPL-3.0.txt) and
[licenses/GPL-3.0.txt](licenses/GPL-3.0.txt). See the actual release's upstream
notices for copyright and version-specific terms.

## Before publishing a one-file executable

A PyInstaller one-file bundle can embed pyte and other libraries. PyInstaller's
exception permits distributing the generated program under other terms, subject
to the dependencies' licenses. A bundled copy of pyte is not necessarily a
replaceable shared library. Merely providing a link to upstream or this README
is not a complete LGPL compliance plan.

For a public binary release:

1. Record the exact Python, Tcl/Tk, pyte, wcwidth, PyInstaller and other bundled
   component versions. Save build commands, configuration and a dependency
   inventory (`python -m pip freeze` is a useful starting point, not a complete
   bundle inventory). Inspect the actual packaged contents and native libraries.
2. Provide the full applicable license texts and original copyright notices
   for redistributed components with the release, including LGPL v3 and GPL v3
   and the BSD-3-Clause project license. State prominently that pyte is used
   and covered by LGPL. Preserve any required notices and source offers.
3. For the LGPL v3 section 4(d)(0) route, provide the exact Minimal Corresponding
   Source of pyte (including any modifications) and Corresponding Application
   Code, with the build scripts/instructions and other material necessary to
   recombine the application with a modified library. Provide source access
   in a manner consistent with GPL v3 section 6. Do not prohibit modification
   of the library or reverse engineering for debugging such modifications;
   provide installation information where required by LGPL v3 section 4(e).
4. Verify that a recipient can actually replace pyte and rebuild an executable
   that runs. See the example below. Alternatively, distribute the unbundled
   Python source with the library independently installed, subject to the
   applicable distribution terms.

This is a release checklist, not a certification of a specific executable.
See [LGPL v3 section 4](https://www.gnu.org/licenses/lgpl-3.0.html) and
[GPL v3 section 6](https://www.gnu.org/licenses/gpl-3.0.html).

### Example of rebuilding with a modified library

Use the exact source archive supplied with the release and the same build
interpreter and environment described in the README. Modify a local copy of
pyte, install it into that build environment, and run the same packaging command.
For example (inside an activated virtual environment):

```sh
python -m pip install --force-reinstall --no-deps ./modified-pyte
python -m pip show pyte
python prepare_licenses.py
python -m PyInstaller --clean --noconfirm --onefile --windowed \
  --copy-metadata pyte --copy-metadata wcwidth --name terminal-log-replayer putty_replay.py
```

On Windows run the equivalent command on one line. For the unmodified example
runtime version, `python -m pip download --no-deps --no-binary=:all:
pyte==0.8.2` (on one line) obtains the published source distribution. For an
actual release, preserve and supply the precise source used, rather than relying
on the continued availability of an upstream download. Test the rebuilt program
with the modified library before publishing binary packages.

## In-application notices (v30)

Help → Licenses displays the project license and GNU LGPL/GPL texts built into
the script, plus original build-specific notices gathered by `prepare_licenses.py`.
The generated module is bundled with the executable. Verify the actual packaged
components and provide any additional required notices using `--extra NAME=PATH`.
This feature does not replace the source/recombination obligations listed above.

## Separate downloads in a GitHub Release

The standalone executable may remain a separate download. For the LGPL v3
section 4(d)(0) route, make the exact corresponding source and rebuild materials
available alongside it, at no extra charge, and clearly link to them in the
release notes. Users need not download the source archive to run the executable.
The repository tag must identify the exact application source used for the build.
A practical separate archive includes the matching pyte source distribution
(and any local changes), the application source or exact release source archive,
build instructions and scripts, build-specific dependency versions and collected
notices, and all applicable license texts. Include the precise other materials
necessary to rebuild with a modified pyte. Retain the notices in the executable
and verify that the rebuild works. The separate archive is not required to be
installed next to the executable at runtime. Providing only a pyte source ZIP
without the remaining corresponding application and build materials is not a
complete compliance plan.
