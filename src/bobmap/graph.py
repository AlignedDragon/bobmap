"""Find a project's modules and build one import graph for them.

Packages (folders with __init__.py) go through grimp. Script folders (loose .py files that import
each other by bare name) are scanned here, the way Python would resolve them when a script runs.
"""
from __future__ import annotations

import ast
import importlib
import sys
import tokenize
from pathlib import Path

import grimp

PYTHON = f"Python {sys.version_info[0]}.{sys.version_info[1]}"  # code for a newer Python may not parse on this one
SKIP = {"node_modules", "site-packages", "build", "dist", "venv", "env", "mutants", "__pycache__"}
NOT_PRODUCT = {"tests", "test", "docs", "doc", "examples", "example", "scripts", "benchmarks"}
NOT_PRODUCT_FILES = {"setup.py", "conftest.py", "noxfile.py"}


class ProjectError(Exception):
    """Something the user can fix; shown without a traceback."""


def read_source(path: Path) -> str:
    try:
        with tokenize.open(path) as f:  # honours the file's encoding line
            return f.read()
    except (SyntaxError, UnicodeDecodeError):
        return path.read_text(errors="replace")


def _dirs(folder: Path):
    return sorted(d for d in folder.iterdir()
                  if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")
                  and d.name not in SKIP and not (d / "pyvenv.cfg").exists())


def _has_python(folder: Path) -> bool:
    return any(folder.glob("*.py")) or any(_has_python(d) for d in _dirs(folder))


def discover(root: Path, include: list[str]) -> tuple[list[Path], list[Path], list[Path]]:
    """Return (packages, script folders, loose files at the root)."""
    if include:
        chosen = [(root / i).resolve() for i in include]
        for c in chosen:
            if not c.is_dir() or not c.is_relative_to(root):
                raise ProjectError(f"--only {c.name}: no such folder inside {root}")
        return ([c for c in chosen if (c / "__init__.py").exists()],
                [c for c in chosen if not (c / "__init__.py").exists()], [])
    if (root / "__init__.py").exists():  # pointed straight at a package
        return [root], [], []
    places = [root] + ([root / "src"] if (root / "src").is_dir() and not (root / "src/__init__.py").exists() else [])
    packages = [d for p in places for d in _dirs(p)
                if (d / "__init__.py").exists() and d.name not in NOT_PRODUCT]
    if packages:
        return packages, [], []
    folders = [d for d in _dirs(root) if d.name not in NOT_PRODUCT and _has_python(d)]
    loose = [f for f in sorted(root.glob("*.py")) if f.name not in NOT_PRODUCT_FILES]
    return [], folders, loose


def _script_files(folder: Path):
    yield from sorted(folder.glob("*.py"))
    for d in _dirs(folder):
        yield from _script_files(d)


def _package_graph(packages: list[Path], files: dict[str, Path]) -> grimp.ImportGraph:
    if not packages:
        return grimp.ImportGraph()
    parents = list(dict.fromkeys(str(p.parent) for p in packages))
    names = [p.name for p in packages]
    saved_path, saved_modules = sys.path[:], {}
    for key in list(sys.modules):  # a project that shares a name with something we use, e.g. rich
        if key.split(".")[0] in names:
            saved_modules[key] = sys.modules.pop(key)
    sys.path[:0] = parents
    importlib.invalidate_caches()
    try:
        graph = grimp.build_graph(*names, cache_dir=None)
    except grimp.exceptions.SourceSyntaxError as e:
        raise ProjectError(f"cannot parse {e.filename}, line {e.lineno}: {e.text}") from e
    finally:
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)
    homes = {p.name: p.parent for p in packages}
    for module in graph.modules:
        base = homes[module.split(".")[0]].joinpath(*module.split("."))
        path = base / "__init__.py" if (base / "__init__.py").exists() else base.with_suffix(".py")
        if path.exists():
            files[module] = path
    return graph


def _script_graph(graph, folders, loose, root: Path, files: dict[str, Path], warnings: list[str]):
    by_path: dict[Path, str] = {}
    for path in [*loose, *(f for d in folders for f in _script_files(d))]:
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        name = ".".join(p.replace(".", "_") for p in parts)
        by_path[path] = name
        files[name] = path
        for i in range(1, len(parts) + 1):
            graph.add_module(".".join(name.split(".")[:i]))

    def find(dotted: str, here: Path) -> str | None:
        # The script's own folder first (Python puts it on sys.path), then each folder above it.
        base = here
        while True:
            target = base.joinpath(*dotted.split("."))
            for candidate in (target.with_name(target.name + ".py"), target / "__init__.py"):
                if candidate in by_path:
                    return by_path[candidate]
            if base == root:
                break
            base = base.parent
        return dotted if dotted in graph.modules else None

    for path, name in by_path.items():
        source = read_source(path)
        try:
            tree = ast.parse(source)
        except SyntaxError as e:
            warnings.append(f"{path.relative_to(root)} does not parse on {PYTHON} (line {e.lineno}): its imports and functions are missing")
            continue
        lines = source.splitlines()
        for node in ast.walk(tree):
            wanted: list[list[str]] = []  # each entry: names to try, most specific first
            here = path.parent
            if isinstance(node, ast.Import):
                wanted = [[a.name] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                for _ in range(node.level - 1):
                    here = here.parent
                prefix = node.module or ""
                wanted = [[f"{prefix}.{a.name}".strip("."), prefix] for a in node.names]
            for options in wanted:
                found = next((f for o in options if o and (f := find(o, here))), None)
                if found and found != name:
                    graph.add_import(importer=name, imported=found, line_number=node.lineno,
                                     line_contents=lines[node.lineno - 1].strip())


def build(root: Path, include: list[str]):
    """Return (graph, {module: file}, top-level modules, warnings)."""
    packages, folders, loose = discover(root, include)
    if not (packages or folders or loose):
        raise ProjectError(f"no Python code found in {root}")
    files: dict[str, Path] = {}
    warnings: list[str] = []
    graph = _package_graph(packages, files)
    _script_graph(graph, folders, loose, root, files, warnings)
    tops = sorted({m.split(".")[0] for m in graph.modules})
    if include:  # e.g. --only services/api: start inside, not at "services"
        tops = sorted({p.name for p in packages} | {".".join(f.relative_to(root).parts) for f in folders})
    return graph, files, tops, warnings
