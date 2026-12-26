"""bobmap: an architecture map for any Python project."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

from . import __version__
from .build import LIMITS, collect, page
from .graph import ProjectError, discover


def project_python(root: Path) -> str:
    """The project's own Python: bobmap may be installed somewhere without the project's packages."""
    homes = [root / ".venv", root / "venv"]
    if os.environ.get("VIRTUAL_ENV"):
        homes.insert(0, Path(os.environ["VIRTUAL_ENV"]))
    for home in homes:
        for python in (home / "bin/python", home / "Scripts/python.exe"):
            if python.exists():
                return str(python)
    return shutil.which("python3") or shutil.which("python") or sys.executable


def _has_coverage_config(root: Path) -> bool:
    if (root / ".coveragerc").exists():
        return True
    return any((root / f).exists() and mark in (root / f).read_text(errors="replace")
               for f, mark in (("pyproject.toml", "[tool.coverage"), ("setup.cfg", "[coverage:"), ("tox.ini", "[coverage:")))


def run_tests(root: Path, include: list[str], pytest_args: str) -> None:
    python = project_python(root)
    if subprocess.run([python, "-c", "import coverage, pytest"], capture_output=True).returncode:
        raise ProjectError(f"--test needs coverage and pytest in the project's Python:\n  {python} -m pip install coverage pytest")
    with tempfile.TemporaryDirectory() as tmp:
        rc = []
        if not _has_coverage_config(root):  # count files no test imports as 0%, not as missing
            packages, folders, loose = discover(root, include)
            where = [str(p) for p in ([root] if loose else [*packages, *folders])]
            conf = Path(tmp) / "coveragerc"
            conf.write_text("[run]\nsource =\n" + "".join(f"    {w}\n" for w in where)
                            + "[report]\ninclude_namespace_packages = true\n")
            rc = [f"--rcfile={conf}"]
        env = {**os.environ, "COVERAGE_FILE": str(Path(tmp) / "data")}
        tests = subprocess.run([python, "-m", "coverage", "run", *rc, "-m", "pytest", *shlex.split(pytest_args)], cwd=root, env=env)
        if tests.returncode:
            print(f"bobmap: pytest exited with {tests.returncode}; the map uses the coverage it reached", file=sys.stderr)
        report = subprocess.run([python, "-m", "coverage", "json", "-i", "-q", *rc, "-o", str(root / "coverage.json")], cwd=root, env=env)
        if report.returncode:
            raise ProjectError("coverage recorded nothing, so coverage.json was not written")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="bobmap", description="Open an architecture map of a Python project.")
    p.add_argument("path", nargs="?", default=".", help="project folder (default: here)")
    p.add_argument("-o", "--output", metavar="FILE", help="write one standalone HTML file instead of opening the live map")
    p.add_argument("--test", action="store_true", help="run pytest under coverage first")
    p.add_argument("--pytest-args", default="", metavar="ARGS", help="extra arguments for --test, as one string")
    p.add_argument("--only", action="append", default=[], metavar="DIR", help="map only this folder (repeatable)")
    p.add_argument("--rules", metavar="FILE", help="Import Linter config to use instead of the project's own")
    p.add_argument("--agent", default=os.environ.get("BOBMAP_AGENT"), metavar="CMD",
                   help="command for what-if; the prompt is added at the end (or set BOBMAP_AGENT)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="do not open a browser")
    p.add_argument("--web-fonts", action="store_true", help="load fonts from Google (off by default: the map makes no network requests)")
    p.add_argument("--json", action="store_true", help="print the map's data and exit")
    for key, what in (("cov", "lowest coverage %%"), ("crap", "highest CRAP"), ("mut", "lowest mutation score %%"),
                      ("cc", "highest complexity where there is no coverage")):
        p.add_argument(f"--max-{key}" if key in ("crap", "cc") else f"--min-{key}", dest=key, type=float,
                       default=LIMITS[key], help=f"{what} (default: {LIMITS[key]})")
    p.add_argument("--version", action="version", version=__version__)
    a = p.parse_args(argv)
    root = Path(a.path).resolve()
    try:
        if not root.is_dir():
            raise ProjectError(f"{a.path} is not a folder")
        if a.test:
            run_tests(root, a.only, a.pytest_args)
        options = {"include": a.only, "config": Path(a.rules).resolve() if a.rules else None,
                   "limits": {k: getattr(a, k) for k in LIMITS}}
        data = collect(root, **options)
        if a.json:
            json.dump(data, sys.stdout)
            return
        for w in data["warnings"]:
            print(f"bobmap: {w}", file=sys.stderr)
        broken = sum(bool(i[3]) for i in data["imports"])
        files = sum("file" in m for m in data["modules"].values())
        print(f"{data['name']}: {files} modules, {len(data['imports'])} imports, {broken} breaking a rule "
              f"({len(data['rules'])} checked)")
        if a.output:
            Path(a.output).write_text(page(data, web_fonts=a.web_fonts), encoding="utf-8")
            print(f"wrote {a.output}")
            return
        from .server import make_server
        server = make_server(root, options, a.agent, a.port, a.web_fonts)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        print(f"map at {url} (Ctrl-C to stop)")
        if not a.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
    except ProjectError as e:
        sys.exit(f"bobmap: {e}")
