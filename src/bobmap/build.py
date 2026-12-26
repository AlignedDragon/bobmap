"""Turn a project folder into the data the viewer draws, and that data into one HTML file."""
from __future__ import annotations

import datetime
import json
import re
import subprocess
import threading
from importlib import resources
from pathlib import Path

from . import graph as g
from . import metrics, rules

LIMITS = {"cov": 80, "crap": 8, "mut": 70, "cc": 10}  # cc applies only where there is no coverage

_LOCK = threading.Lock()  # building changes the process's folder and import path; the server uses threads


def _commit(root: Path) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%h"], capture_output=True, text=True)
    except FileNotFoundError:  # git is not installed
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def collect(root: Path, include=(), config: Path | None = None, limits: dict | None = None) -> dict:
    with _LOCK:
        return _collect(root.resolve(), list(include), config, limits)


def _collect(root: Path, include: list[str], config: Path | None, limits: dict | None) -> dict:
    options = rules.read(root, config)
    graph, files, tops, warnings = g.build(root, include, rules.graph_options(options))
    shown = {m for m in graph.modules if any(m == t or m.startswith(t + ".") for t in tops)}
    files = {m: f for m, f in files.items() if m in shown}
    checked = rules.check(graph, root, config, options)
    broken: dict[tuple[str, str], list[int]] = {}
    for i, rule in enumerate(checked):
        for a, b in rule.pop("broken"):
            broken.setdefault((a, b), []).append(i)
            if a in shown and graph.is_module_squashed(b):
                lines = ", ".join(str(d["line_number"]) for d in graph.get_import_details(importer=a, imported=b))
                warnings.append(f"rule “{rule['name']}” is broken by an import that has no arrow: {a} imports {b} (line {lines})")
        if rule["error"]:
            warnings.append(f"rule “{rule['name']}” was not fully checked: {rule['error']}")
    measured = metrics.measure(root, files, warnings)
    modules, cycles = {}, {}
    for name in sorted(shown):
        entry = {"pkg": bool(graph.find_children(name)), **measured.get(name, {})}
        if name in files:
            entry["file"] = g.shown_path(files[name], root)
            entry["src"] = g.read_source(files[name])
        modules[name] = entry
        if entry["pkg"] and (links := graph.nominate_cycle_breakers(name)):
            cycles[name] = sorted(links)
    imports = []
    for a in sorted(shown):
        for b in sorted(graph.find_modules_directly_imported_by(a) & shown):
            lines = sorted({d["line_number"] for d in graph.get_import_details(importer=a, imported=b)})
            imports.append([a, b, lines, broken.get((a, b), [])])
    return {"name": root.name, "commit": _commit(root), "date": datetime.date.today().isoformat(),
            "tops": tops, "limits": {**LIMITS, **(limits or {})}, "modules": modules, "imports": imports,
            "rules": checked, "cycles": cycles, "warnings": warnings}


def page(data: dict, live: dict | None = None, web_fonts: bool = False) -> str:
    template = (resources.files("bobmap") / "viewer.html").read_text(encoding="utf-8")
    viz = (resources.files("importlinter") / "ui/static/viz-standalone.js").read_text(encoding="utf-8")
    fonts = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500'
             '&family=IBM+Plex+Sans:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400;6..72,500&display=swap">')
    safe = lambda v: json.dumps(v, separators=(",", ":")).replace("<", "\\u003c")
    parts = {"NAME": re.sub(r"[<>&\"]", "", data["name"]), "FONTS": fonts if web_fonts else "", "VIZ": viz,
             "DATA": safe(data), "LIVE": safe(live)}
    # One pass, so text inside the mapped project's own source can never be taken for a placeholder.
    return re.sub(r"\{\{(NAME|FONTS|VIZ|DATA|LIVE)\}\}", lambda m: parts[m[1]], template)
