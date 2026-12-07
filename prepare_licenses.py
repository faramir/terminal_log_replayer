"""Collect notices from the exact build environment before freezing the app.

Usage: python prepare_licenses.py [--extra 'Tcl=path/to/license.terms'] ...
No network access. The generated module is included by PyInstaller.
"""
import argparse
import importlib.metadata as md
from pathlib import Path
import sys
import sysconfig
import tkinter as tk


def collect(extra=()):
    notices = {}
    def add(label, path):
        path = Path(path)
        if path.is_file():
            value = path.read_text(encoding='utf-8', errors='replace')
            if value.strip():
                notices[label] = value
                return True
        return False
    def first(label, candidates):
        return any(add(label, p) for p in candidates)
    root = tk.Tk()
    root.withdraw()
    try:
        tcl = str(root.tk.call('info', 'patchlevel'))
        tkver = str(root.tk.call('package', 'provide', 'Tk'))
        tcldir = Path(str(root.tk.call('info', 'library')))
        tkdir = Path(str(root.tk.call('set', 'tk_library')))
    finally:
        root.destroy()
    versions = {'Python': sys.version.split()[0], 'Tcl': tcl, 'Tk': tkver}
    for name in ('pyte', 'wcwidth', 'PyInstaller'):
        try:
            dist = md.distribution(name)
        except md.PackageNotFoundError:
            if name == 'PyInstaller':
                continue
            raise
        versions[name] = dist.version
        for f in dist.files or []:
            if any(w in f.name.lower() for w in ('license', 'licence', 'copying', 'copyright', 'authors', 'notice')):
                add(f'{name} {dist.version} / {f}', dist.locate_file(f))
    base = Path(sys.base_prefix)
    py_label = 'Python runtime license'
    first(py_label, [base/'LICENSE.txt', base/'LICENSE', Path(sysconfig.get_path('stdlib'))/'LICENSE.txt', Path('/usr/share/doc')/('python'+'.'.join(sys.version.split('.')[0:2]))/'copyright'])
    for name, directory, ver in [('Tcl', tcldir, tcl), ('Tk', tkdir, tkver)]:
        major = '.'.join(ver.split('.')[:2])
        first(name+' runtime license', [directory/'license.terms', directory.parent/'license.terms', base/'tcl'/f'{name.lower()}{major}'/'license.terms', Path('/usr/share/doc')/f'lib{name.lower()}{major}'/'copyright'])
    for item in extra:
        name, sep, path = item.partition('=')
        if not sep or not add(name, path):
            raise SystemExit(f'Cannot read extra notice: {item}')
    missing = []
    for name in ('pyte', 'wcwidth'):
        if not any(k.lower().startswith(name.lower()+' ') and any(w in k.lower() for w in ('license','licence','copying','copyright')) for k in notices):
            missing.append(name+' license (use --extra "'+name+' license=PATH")')
    for label in ('Python runtime license', 'Tcl runtime license', 'Tk runtime license'):
        if label not in notices:
            missing.append(label+' (use --extra "'+label+'=PATH")')
    return versions, notices, missing


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--extra', action='append', default=[], metavar='NAME=PATH')
    parser.add_argument('--allow-incomplete', action='store_true', help='Local testing only; mark missing notices in the application.')
    args = parser.parse_args()
    versions, notices, missing = collect(args.extra)
    if missing and not args.allow_incomplete:
        raise SystemExit('Missing build notices:\n  '+'\n  '.join(missing)+'\nSupply the original license files for the exact build versions.')
    target = Path(__file__).resolve().with_name('embedded_licenses.py')
    target.write_text('# Generated from the build environment. Do not edit.\nBUILD_VERSIONS = '+repr(versions)+'\nBUILD_NOTICES = '+repr(notices)+'\nMISSING_NOTICES = '+repr(missing)+'\n', encoding='utf-8')
    print(f'Wrote {target.name}: {len(notices)} notices; versions: {versions}')
    if missing:
        print('WARNING: incomplete notices: '+', '.join(missing))
