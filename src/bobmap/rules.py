"""Check Import Linter contracts against a graph and list the imports that break them."""
from __future__ import annotations

import contextlib
import dataclasses
from copy import deepcopy
from pathlib import Path

from importlinter import api  # noqa: F401  (importing it configures Import Linter)
from importlinter.application import use_cases
from importlinter.domain.contract import InvalidContractOptions

from .graph import ProjectError


def _links(value):
    """Every (importer, imported) pair in a contract's result, whatever its contract type."""
    if isinstance(value, dict):
        if isinstance(value.get("importer"), str) and isinstance(value.get("imported"), str):
            yield value["importer"], value["imported"]
        for v in value.values():
            yield from _links(v)
    elif isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, str) for v in value):
        yield value  # acyclic_siblings
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _links(v)
    elif dataclasses.is_dataclass(value):  # protected
        yield from _links(vars(value))


def check(graph, root: Path, config: Path | None) -> list[dict]:
    with contextlib.chdir(root):
        try:
            options = use_cases.read_user_options(str(config) if config else None)
        except FileNotFoundError:
            if config:
                raise ProjectError(f"no rules file at {config}") from None
            return []
        except Exception as e:
            raise ProjectError(f"cannot read the rules: {e}") from e
        use_cases._register_built_in_contract_types()
        source = use_cases.ConfigSource(filename=str(config) if config else None, user_options=options)
        out = []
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
                    # Groups of importers and imported modules can overlap: keep only imports that exist.
                    rule["broken"] = sorted({(a, b) for a, b in _links(result.metadata)
                                             if a in graph.modules and b in graph.modules
                                             and graph.direct_import_exists(importer=a, imported=b)})
                    if not rule["broken"]:
                        rule["error"] = "broken, but Import Linter named no import"
        return out

