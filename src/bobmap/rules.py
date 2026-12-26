"""Check Import Linter contracts against a graph and list the imports that break them."""
from __future__ import annotations

import contextlib
import dataclasses
import sys
from copy import deepcopy
from pathlib import Path

from importlinter import api  # noqa: F401  (importing it configures Import Linter)
from importlinter.application import use_cases
from importlinter.domain.contract import InvalidContractOptions

from .graph import ProjectError


def _links(value, need_lines: bool):
    """Every (importer, imported) pair in a contract's result, whatever its contract type.

    Layer results also name the two layers that way, and those are not an import: real ones have line numbers.
    """
    if isinstance(value, dict):
        if isinstance(value.get("importer"), str) and isinstance(value.get("imported"), str) and (
                "line_numbers" in value or not need_lines):
            yield value["importer"], value["imported"]
        for v in value.values():
            yield from _links(v, need_lines)
    elif isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, str) for v in value):
        yield value  # acyclic_siblings
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _links(v, need_lines)
    elif dataclasses.is_dataclass(value):  # protected
        yield from _links(vars(value), need_lines)


def read(root: Path, config: Path | None):
    """The project's Import Linter options, or None if it has no rules."""
    with contextlib.chdir(root):
        try:
            return use_cases.read_user_options(str(config) if config else None)
        except FileNotFoundError:
            if config:
                raise ProjectError(f"no rules file at {config}") from None
            return None
        except Exception as e:
            raise ProjectError(f"cannot read the rules: {e}") from e


def graph_options(options) -> dict:
    """The options that decide which imports the rules see."""
    if not options:
        return {}
    return {"include_external_packages": bool(use_cases._get_include_external_packages(options)),
            "exclude_type_checking_imports": bool(use_cases._get_exclude_type_checking_imports(options))}


@contextlib.contextmanager
def _importable(root: Path, needed: bool):
    """The project's own contract classes load from its folder, as in lint-imports, and are forgotten afterwards."""
    if not needed:
        yield
        return
    path, before = sys.path[:], set(sys.modules)
    sys.path.insert(0, str(root))
    try:
        yield
    finally:
        sys.path[:] = path
        for key in set(sys.modules) - before:
            if (getattr(sys.modules[key], "__file__", None) or "").startswith(str(root)):
                del sys.modules[key]


def check(graph, root: Path, config: Path | None, options) -> list[dict]:
    if not options:
        return []
    out = []
    use_cases._register_built_in_contract_types()
    source = use_cases.ConfigSource(filename=str(config) if config else None, user_options=options)
    with contextlib.chdir(root), _importable(root, "contract_types" in options.session_options):
        for number, spec in enumerate(options.contracts_options, 1):
            name = spec.get("name") or f"rule {number}"
            rule = {"name": name, "type": spec.get("type", "?"), "broken": [], "error": None}
            out.append(rule)
            try:
                cls = use_cases._get_contract_class(source, spec["type"])
                contract = cls(name=name, session_options=options.session_options, contract_options=spec)
                result = contract.check(deepcopy(graph), verbose=False)
            except InvalidContractOptions as e:
                rule["error"] = "; ".join(f"{k}: {v}" for k, v in e.errors.items())
            except Exception as e:  # e.g. a rule about a module that does not exist
                rule["error"] = f"{type(e).__name__}: {e}"
            else:
                if not result.kept:
                    pairs = set(_links(result.metadata, True)) or set(_links(result.metadata, False))
                    # Groups of importers and imported modules can overlap: keep only imports that exist.
                    rule["broken"] = sorted({(a, b) for a, b in pairs
                                             if a in graph.modules and b in graph.modules
                                             and graph.direct_import_exists(importer=a, imported=b)})
                    if not rule["broken"]:
                        rule["error"] = "broken, but Import Linter named no import"
    return out
