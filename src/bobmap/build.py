"""Turn a project folder into the data the viewer draws, and that data into one HTML file."""
from __future__ import annotations

import datetime
import json
import re
import subprocess
from importlib import resources
from pathlib import Path

from . import graph as g
from . import metrics, rules

LIMITS = {"cov": 80, "crap": 8, "mut": 70, "cc": 10}  # cc applies only where there is no coverage


def _commit(root: Path) -> str | None:
    r = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%h"], capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def collect(root: Path, include=(), config: Path | None = None, limits: dict | None = None) -> dict:
    root = root.resolve()
    graph, files, tops, warnings = g.build(root, list(include))
    checked = rules.check(graph, root, config)
    broken: dict[tuple[str, str], list[int]] = {}
    for i, rule in enumerate(checked):
        for pair in rule.pop("broken"):
            broken.setdefault(tuple(pair), []).append(i)
        if rule["error"]:
            warnings.append(f"rule “{rule['name']}” was not fully checked: {rule['error']}")
    measured = metrics.measure(root, files, warnings)
    modules, cycles = {}, {}
    for name in sorted(graph.modules):
        entry = {"pkg": bool(graph.find_children(name)), **measured.get(name, {})}
        if name in files:
            entry["file"] = str(files[name].relative_to(root))
            entry["src"] = g.read_source(files[name])
        modules[name] = entry
        if entry["pkg"] and (links := graph.nominate_cycle_breakers(name)):
            cycles[name] = sorted(links)
    imports = []
    for a in sorted(graph.modules):
        for b in sorted(graph.find_modules_directly_imported_by(a)):
            lines = sorted({d["line_number"] for d in graph.get_import_details(importer=a, imported=b)})
            imports.append([a, b, lines, broken.get((a, b), [])])
    return {"name": root.name, "commit": _commit(root), "date": datetime.date.today().isoformat(),
            "tops": tops, "limits": {**LIMITS, **(limits or {})}, "modules": modules, "imports": imports,
            "rules": checked, "cycles": cycles, "warnings": warnings}


def page(data: dict, live: dict | None = None, web_fonts: bool = False) -> str:
    template = (resources.files("bobmap") / "viewer.html").read_text()
    viz = (resources.files("importlinter") / "ui/static/viz-standalone.js").read_text()
    fonts = ('<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500'
             '&family=IBM+Plex+Sans:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400;6..72,500&display=swap">')
    safe = lambda v: json.dumps(v, separators=(",", ":")).replace("<", "\\u003c")
    parts = {"NAME": re.sub(r"[<>&\"]", "", data["name"]), "FONTS": fonts if web_fonts else "", "VIZ": viz,
             "DATA": safe(data), "LIVE": safe(live)}
    # One pass, so text inside the mapped project's own source can never be taken for a placeholder.
    return re.sub(r"\{\{(NAME|FONTS|VIZ|DATA|LIVE)\}\}", lambda m: parts[m[1]], template)
