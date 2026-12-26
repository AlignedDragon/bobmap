"""Find a project's modules and build one import graph for them.

Packages (folders with __init__.py) go through grimp. Script folders (loose .py files that import
each other by bare name) are scanned here, the way Python would resolve them when a script runs.
"""
from __future__ import annotations

import ast
import importlib
import shutil
import sys
import tempfile
import tokenize
from collections import Counter
from pathlib import Path

import grimp

PYTHON = f"Python {sys.version_info[0]}.{sys.version_info[1]}"  # code for a newer Python may not parse on this one
SKIP = {"node_modules", "site-packages", "mutants", "__pycache__"}
NOT_PRODUCT = {"tests", "test", "docs", "doc", "examples", "example", "scripts", "benchmarks"}
NOT_PRODUCT_FILES = {"setup.py", "conftest.py", "noxfile.py"}


class ProjectError(Exception):
    """Something the user can fix; shown without a traceback."""


def read_source(path: Path) -> str:
    try:
        with tokenize.open(path) as f:  # honours the file's encoding line
            return f.read()
    except (SyntaxError, UnicodeDecodeError):
        return path.read_text(encoding="utf-8", errors="replace")


def shown_path(path: Path, root: Path) -> str:
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def is_environment(folder: Path) -> bool:
    return (folder / "pyvenv.cfg").exists() or (folder / "conda-meta").is_dir()


def _is_build_output(folder: Path) -> bool:  # what setuptools leaves; a source folder may be called "build" too
    return folder.name == "build" and ((folder / "lib").is_dir() or any(folder.glob("bdist.*")) or any(folder.glob("lib.*")))


def _dirs(folder: Path):
    return sorted(d for d in folder.iterdir()
                  if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")
                  and d.name not in SKIP and not is_environment(d) and not _is_build_output(d))


def skipped_dirs(folder: Path) -> list[Path]:
    kept = set(_dirs(folder))
    return sorted(d for d in folder.iterdir() if d.is_dir() and d not in kept)


def _has_python(folder: Path) -> bool:
    return any(folder.glob("*.py")) or any(_has_python(d) for d in _dirs(folder))


def _outermost(folder: Path, root: Path) -> Path | None:
    """The top-level package that `folder` belongs to, or None if it is not part of a package."""
    top = folder if (folder / "__init__.py").exists() else None
    for d in folder.parents:
        if (d / "__init__.py").exists():
            top = d
        elif not d.is_relative_to(root) or d == root:
            break
    return top


def discover(root: Path, include: list[str]) -> tuple[list[Path], list[Path], list[Path]]:
    """Return (packages, script folders, loose files at the root)."""
    chosen = list(dict.fromkeys((root / i).resolve() for i in include))
    if chosen and root not in chosen:  # --only . is the whole project
        for c in chosen:
            if not c.is_dir() or not c.is_relative_to(root):
                raise ProjectError(f"--only {c.name}: no such folder inside {root}")
        return [c for c in chosen if _outermost(c, root)], [c for c in chosen if not _outermost(c, root)], []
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


def _dotted(path: Path, base: Path) -> str:
    """A folder's or file's module name. Script folders may have dots in their names."""
    path = path.with_suffix("") if path.suffix == ".py" and not path.is_dir() else path
    return ".".join(p.replace(".", "_") for p in path.relative_to(base).parts)


def _grimp(packages: list[Path], options: dict) -> grimp.ImportGraph:
    names = [p.name for p in packages]
    saved_path, saved_modules = sys.path[:], {}
    for key in list(sys.modules):  # a project that shares a name with something we use, e.g. rich
        if key.split(".")[0] in names:
            saved_modules[key] = sys.modules.pop(key)
    sys.path[:0] = dict.fromkeys(str(p.parent) for p in packages)
    importlib.invalidate_caches()
    try:
        return grimp.build_graph(*names, cache_dir=None, **options)
    finally:
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)


def _package_folders(folder: Path):
    """(folder, has __init__.py) for a package and every folder in it that Python could import from."""
    yield folder, (folder / "__init__.py").exists()
    plain = set(_dirs(folder))
    for d in sorted(folder.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or (d.is_symlink() and folder.is_relative_to(d.resolve())):
            continue
        # Without __init__.py it is still importable, unless a module beside it has the same name.
        if (d / "__init__.py").exists() or (d in plain and _has_python(d) and not d.with_name(d.name + ".py").exists()):
            yield from _package_folders(d)


def _copy(packages: list[Path], to: Path) -> tuple[list[Path], dict[Path, Path]]:
    """Copy the packages' code, giving every folder the __init__.py that grimp needs. Returns copies and their originals."""
    copies, originals = [], {}
    for i, package in enumerate(packages):
        copies.append(to / str(i) / package.name)
        for folder, has_init in _package_folders(package):
            target = copies[-1] / folder.relative_to(package)
            target.mkdir(parents=True)
            for f in folder.glob("*.py"):
                if f.is_file():
                    shutil.copyfile(f, target / f.name)
                    originals[target / f.name] = f
            if not has_init:
                (target / "__init__.py").touch()
    return copies, originals


def _unparsable(files: dict[Path, Path], probe: Path) -> set[Path]:
    """Which of these files grimp cannot parse. It knows newer syntax than this Python, so ast alone is not enough."""
    suspects = {}
    for copy in files:
        try:
            ast.parse(copy.read_bytes())
        except (SyntaxError, ValueError, RecursionError):
            suspects[probe / f"m{len(suspects)}.py"] = copy
    probe.mkdir()
    (probe / "__init__.py").touch()
    for p, copy in suspects.items():
        shutil.copyfile(copy, p)
    bad = set()
    while True:
        try:
            _grimp([probe], {})
            return bad
        except grimp.exceptions.SourceSyntaxError as e:
            bad.add(suspects[Path(e.filename)])
            Path(e.filename).unlink()


def _build_packages(packages: list[Path], root: Path, options: dict, warnings: list[str]) -> grimp.ImportGraph:
    """grimp's graph, but with folders that lack __init__.py, and without the imports of files that do not parse."""
    if all(has_init for p in packages for _, has_init in _package_folders(p)):
        try:
            return _grimp(packages, options)
        except grimp.exceptions.SourceSyntaxError:
            pass
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        copies, originals = _copy(packages, base)
        bad: set[Path] = set()
        while True:
            try:
                graph = _grimp(copies, options)
                break
            except grimp.exceptions.SourceSyntaxError as e:
                bad |= {Path(e.filename)} if bad else _unparsable(originals, base / "bobmap_probe") | {Path(e.filename)}
                for copy in bad:
                    copy.write_text("")
        for copy in sorted(bad):
            warning = f"{shown_path(originals[copy], root)} does not parse: its imports and functions are missing"
            if warning not in warnings:
                warnings.append(warning)
    return graph


def _package_graph(packages: list[Path], root: Path, options: dict, files: dict[str, Path], warnings: list[str]):
    """Returns the graph and each package's name in it: its folder name, or its path where two share one."""
    if not packages:
        return grimp.ImportGraph(), {}
    count = Counter(p.name for p in packages)
    alone = [p for p in packages if count[p.name] == 1]
    names = {p: p.name for p in alone}
    graph = _build_packages(alone, root, options, warnings) if alone else grimp.ImportGraph()
    for p in packages:
        if p in names:
            continue
        names[p] = _dotted(p, root)
        part = _build_packages([p, *alone], root, options, warnings)
        rename = lambda m: names[p] + m[len(p.name):] if m == p.name or m.startswith(p.name + ".") else m
        for m in part.modules:
            graph.add_module(rename(m), is_squashed=part.is_module_squashed(m))
        for m in part.modules:
            for target in part.find_modules_directly_imported_by(m) if rename(m) != m else ():
                for d in part.get_import_details(importer=m, imported=target):
                    graph.add_import(importer=rename(m), imported=rename(target),
                                     line_number=d["line_number"], line_contents=d["line_contents"])
    for name in sorted(n for n, c in count.items() if c > 1):
        warnings.append(f"several packages are called {name}: they are shown as "
                        + ", ".join(names[p] for p in packages if p.name == name) + f", and a rule about {name} cannot find them")
    for p, name in names.items():
        for module in graph.modules:
            if module == name or module.startswith(name + "."):
                base = p.joinpath(*module[len(name):].split(".")[1:])
                path = base / "__init__.py" if (base / "__init__.py").exists() else base.with_name(base.name + ".py")
                if path.exists():
                    files[module] = path
    return graph, names


def _imports(tree: ast.AST, skip_type_checking: bool):
    todo = [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif skip_type_checking and isinstance(node, ast.If) and "TYPE_CHECKING" in (
                getattr(node.test, "id", None), getattr(node.test, "attr", None)):
            todo += node.orelse
        else:
            todo += ast.iter_child_nodes(node)


def _script_graph(graph, folders, loose, root: Path, options: dict, files: dict[str, Path], warnings: list[str]):
    by_path: dict[Path, str] = {}
    for path in [*loose, *(f for d in folders for f in _script_files(d))]:
        name = _dotted(path.parent if path.name == "__init__.py" else path, root)
        by_path[path] = name
        files[name] = path
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            graph.add_module(".".join(parts[:i]))
    own = set(graph.modules)

    def find(dotted: str, places: list[Path]) -> str | None:
        # Only files count: for a plain folder, Python prefers an installed package of the same name.
        for base in places:
            target = base.joinpath(*dotted.split("."))
            for candidate in (target.with_name(target.name + ".py"), target / "__init__.py"):
                if candidate in by_path:
                    return by_path[candidate]
        return None

    for path, name in by_path.items():
        source = read_source(path)
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError) as e:
            line = f" (line {e.lineno})" if getattr(e, "lineno", None) else ""
            warnings.append(f"{path.relative_to(root)} does not parse on {PYTHON}{line}: its imports and functions are missing")
            continue
        lines = source.splitlines()
        # The script's own folder first (Python puts it on sys.path), then each folder above it.
        above = [d for d in path.parents if d.is_relative_to(root)]
        for node in _imports(tree, options["exclude_type_checking_imports"]):
            places, level = above, getattr(node, "level", 0)
            if isinstance(node, ast.Import):
                wanted = [[a.name] for a in node.names]
            else:
                wanted = [[f"{node.module or ''}.{a.name}".strip("."), node.module or ""] for a in node.names]
                if level:  # relative: that one folder, or nothing if it is above the project
                    places = above[level - 1:level]
            for names in wanted:  # names to try, most specific first
                found = next((f for n in names if n and (f := find(n, places))), None)
                if not found and not level and options["include_external_packages"]:
                    top = names[0].split(".")[0]
                    if top not in own:
                        graph.add_module(top, is_squashed=True)
                        found = top
                if found and found != name:
                    graph.add_import(importer=name, imported=found, line_number=node.lineno,
                                     line_contents=lines[node.lineno - 1].strip())


def build(root: Path, include: list[str], options: dict | None = None):
    """Return (graph, {module: file}, top-level modules to show, warnings).

    With --only, the graph holds the whole packages, so that names and rules still work, and `tops` says which part to show.
    """
    options = {"include_external_packages": False, "exclude_type_checking_imports": False, **(options or {})}
    chosen, folders, loose = discover(root, include)
    if not (chosen or folders or loose):
        raise ProjectError(f"no Python code found in {root}")
    files: dict[str, Path] = {}
    warnings: list[str] = []
    homes = {c: _outermost(c, root) for c in chosen}
    graph, names = _package_graph(list(dict.fromkeys(homes.values())), root, options, files, warnings)
    _script_graph(graph, folders, loose, root, options, files, warnings)
    tops = {".".join([names[home], *c.relative_to(home).parts]) for c, home in homes.items()}
    tops |= {_dotted(p, root) for p in [*folders, *loose]}
    if missing := tops - graph.modules:
        raise ProjectError(f"no Python code found in {', '.join(sorted(missing))}")
    tops = sorted(t for t in tops if not any(t.startswith(o + ".") for o in tops))
    return graph, files, tops, warnings
