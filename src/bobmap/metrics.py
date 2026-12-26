"""Per-module and per-function complexity, coverage, CRAP and mutation score."""
from __future__ import annotations

import ast
import json
from pathlib import Path

from radon.visitors import ComplexityVisitor

from .graph import PYTHON, read_source, shown_path

# mutmut 3 exit codes. Anything else (None = not run yet, 34 = skipped, ...) is left out of the score.
CAUGHT = {1, 3, 24, 36, -24, 152, 255, 37}  # killed by a failing test, a timeout or the type checker
TOP_LEVEL = "(top-level code)"
MISSED = {0, 5, 33}  # survived, or no test reached it


def _definitions(tree: ast.AST):
    """(qualified name, node) of every function, also inside other functions and classes. Names as in coverage.py."""
    todo = [(tree, "")]
    while todo:
        node, prefix = todo.pop()
        for child in ast.iter_child_nodes(node):
            inner = prefix
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{prefix}{child.name}."
                if not isinstance(child, ast.ClassDef):
                    yield inner[:-1], child
            todo.append((child, inner))


def _functions(path: Path, shown: str, warnings: list[str]):
    """(qualified name, line, complexity) of every function and method, and of the top-level code."""
    try:
        tree = ast.parse(read_source(path))
        # radon leaves the functions inside a function out of its complexity, so each is counted once.
        found = {(name, node.lineno): ComplexityVisitor.from_ast(node).functions[0].complexity for name, node in _definitions(tree)}
        top_level = ComplexityVisitor.from_ast(tree).complexity
    except (SyntaxError, ValueError, RecursionError):
        if not any(w.startswith(f"{shown} ") for w in warnings):  # the import scan may have said so already
            warnings.append(f"{shown} does not parse on {PYTHON}: its functions are missing")
        return []
    if top_level > 1:  # scripts keep their loops and branches outside any function
        found[TOP_LEVEL, 1] = top_level
    return sorted(((n, line, c) for (n, line), c in found.items()), key=lambda x: x[1])


def _coverage(root: Path, warnings: list[str]) -> dict[Path, dict]:
    report = root / "coverage.json"
    if not report.exists():
        return {}
    try:
        files = json.loads(report.read_text(encoding="utf-8"))["files"]
    except (ValueError, KeyError):
        warnings.append("coverage.json is not a coverage.py JSON report: ignored")
        return {}
    found = {(root / name).resolve(): data for name, data in files.items()}
    changed = [p for p in found if p.exists() and p.stat().st_mtime > report.stat().st_mtime]
    if changed:
        warnings.append(f"coverage.json is older than {len(changed)} source file(s): run --test again")
    return found


def _mutation(root: Path, warnings: list[str]) -> dict[Path, tuple[int, int]]:
    out = {}
    base = root / "mutants"
    for meta in base.rglob("*.py.meta") if base.is_dir() else []:
        try:
            codes = json.loads(meta.read_text(encoding="utf-8")).get("exit_code_by_key", {}).values()
        except (ValueError, AttributeError):  # e.g. mutmut was stopped while writing it
            warnings.append(f"{meta.relative_to(root)} is not a mutmut result: ignored")
            continue
        caught, missed = sum(c in CAUGHT for c in codes), sum(c in MISSED for c in codes)
        if caught + missed:
            out[(root / meta.relative_to(base).with_suffix("")).resolve()] = caught, caught + missed
    return out


def crap(complexity: int, covered: float) -> float:
    """complexity^2 * (1 - coverage)^3 + complexity, with coverage from 0 to 1."""
    return complexity**2 * (1 - covered) ** 3 + complexity


def measure(root: Path, files: dict[str, Path], warnings: list[str]) -> dict[str, dict]:
    coverage, mutation = _coverage(root, warnings), _mutation(root, warnings)
    out = {}
    for module, path in files.items():
        shown, path = shown_path(path, root), path.resolve()
        cov = coverage.get(path)
        file_pct = cov["summary"]["percent_covered"] if cov else None
        regions = cov.get("functions", {}) if cov else {}
        functions = []
        for name, line, complexity in _functions(path, shown, warnings):
            region = regions.get("" if name == TOP_LEVEL else name)  # coverage.py calls top-level code ""
            pct = region["summary"]["percent_covered"] if region else file_pct
            score = None if pct is None else round(crap(complexity, pct / 100), 1)
            functions.append([name, line, complexity, None if pct is None else round(pct), score])
        m = {"fns": functions, "cc": max((f[2] for f in functions), default=None)}
        if cov:
            m["cov"] = round(file_pct, 1)
            m["crap"] = max((f[4] for f in functions), default=None)
        if path in mutation:
            m["mut"] = list(mutation[path])  # [caught, total]
        out[module] = m
    return out
