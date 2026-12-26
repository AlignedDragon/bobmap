# bobmap

An Uncle Bob style map of any Python project. One command draws the import graph and shows, on the same picture:

- **red arrows** for imports that break your layer rules
- **node colours** for coverage, [CRAP](https://www.artima.com/weblogs/viewpost.jsp?thread=210575) and mutation score
- **the code** of any module, one click away
- **what if**: an agent of your choice tries a change in a scratch copy, and you see which imports and rules it would break

## Use

With [uv](https://docs.astral.sh/uv/), from any project folder:

```bash
uvx --from git+https://github.com/AlignedDragon/bobmap bobmap
```

Or install it once, then type `bobmap` anywhere:

```bash
uv tool install git+https://github.com/AlignedDragon/bobmap
```

| Command | What it does |
|---|---|
| `bobmap` | Opens a live map of this folder. Reload the page to see new edits. |
| `bobmap path/to/project` | The same, for another folder. |
| `bobmap --test` | Runs pytest under coverage first, so the map has coverage and CRAP. |
| `bobmap -o map.html` | Writes one standalone file to share. **It contains your source code.** |
| `bobmap --only services/api` | Maps only that folder. Repeatable. |
| `bobmap --agent "aider --yes --no-git --message"` | Turns on what-if. The prompt is added at the end of the command. |

`bobmap --help` lists the rest, including the limits.

## What it maps

- Packages (folders with `__init__.py`), at the top level or in `src/`. Tests, docs, examples and scripts are left out; add them with `--only`. Folders inside a package count even without `__init__.py`.
- If there are no packages, folders of loose scripts. An import like `from utils import x` is looked up in the script's own folder, then in each folder above it.

It reads your code and never runs it, except for `--test`, the agent, and contract types of your own (Import Linter's `contract_types`). The map makes no network requests unless you pass `--web-fonts`.

## Rules

Rules are [Import Linter contracts](https://import-linter.readthedocs.io/en/stable/contract_types/), in `.importlinter`, `setup.cfg` or `pyproject.toml`. All contract types work, and so do `exclude_type_checking_imports` and `include_external_packages`. Packages outside the project are not drawn: if one breaks a rule, the map says so in a note. For example, `.importlinter`:

```ini
[importlinter]
root_package = shop

[importlinter:contract:layers]
name = shop layers
type = layers
layers =
    shop.web
    shop.orders
    shop.db
```

A layer may import only from the layers below it. When a rule is broken through a chain of imports, every import in the chain is red.

## Measures

| Measure | Limit | Where it comes from |
|---|---|---|
| Coverage | at least 80% | `coverage.json` in the project folder (`bobmap --test`, or `coverage json`) |
| CRAP | at most 8 | complexity² × (1 − coverage)³ + complexity, for the worst function |
| Mutation score | at least 70% | `mutants/`, left by [mutmut 3](https://mutmut.readthedocs.io/) |
| Complexity | at most 10 | [radon](https://radon.readthedocs.io/); used only where there is no coverage |

A module is red if it misses any limit. A package's colour is darker the larger the share of its modules that do. Code outside functions is scored as one entry, `(top-level code)`.

## Limits

- `import-linter` is pinned to an exact version, because bobmap uses its internals.
- A file that does not parse is listed and the rest is mapped. That includes syntax newer than the Python running bobmap. Pick a newer one with `uv tool install --python 3.13 …`.
- Imports made with `importlib` or built from strings are not seen.
- What-if starts from your last commit, not from unsaved edits.

## Develop

```bash
uv run pytest
```
