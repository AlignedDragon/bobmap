"""One test for each bug found in review."""
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from bobmap import build, cli, server
from test_bobmap import LAYERS, SHOP, pairs, shop_repo, write  # noqa: F401

APP = "[importlinter]\nroot_package = app\n"


def layers(*names, extra=""):
    return "[importlinter:contract:l]\nname = L\ntype = layers\nlayers =\n" + "".join(f"    {n}\n" for n in names) + extra


def test_relative_import_above_the_root_ends(tmp_path):
    write(tmp_path, {"a/m.py": "from ... import x\nfrom ..... import y\n", "x.py": ""})
    code = f"from pathlib import Path; from bobmap.build import collect; print(collect(Path({str(tmp_path)!r}))['imports'])"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20).stdout.strip() == "[]"


def test_relative_import_looks_only_in_its_own_folder(tmp_path):
    assert pairs(build.collect(write(tmp_path, {"p/utils.py": "", "p/q/m.py": "from . import utils\n"}))) == set()


def test_maps_can_be_built_at_the_same_time(tmp_path):
    big = {f"shop/m{i}.py": "from shop import web\n" for i in range(150)}
    roots = [write(tmp_path / n, {**SHOP, ".importlinter": LAYERS, **big, f"shop/only_{n}.py": ""}) for n in "ab"]
    here, wrong = os.getcwd(), []

    def work(root):
        for _ in range(8):
            try:
                if f"shop.only_{root.name}" not in build.collect(root)["modules"]:
                    wrong.append("other project")
            except Exception as e:
                wrong.append(repr(e))

    threads = [threading.Thread(target=work, args=(r,)) for r in roots * 2]
    [t.start() for t in threads], [t.join() for t in threads]
    assert wrong == [] and os.getcwd() == here


OPTIONS = "exclude_type_checking_imports = True\ninclude_external_packages = True\n"
FORBID = "[importlinter:contract:f]\nname = F\ntype = forbidden\nsource_modules = app.db\nforbidden_modules = requests\n"


@pytest.mark.parametrize("init", [{"app/__init__.py": ""}, {}])  # a package, and a script folder
def test_import_linter_graph_options(tmp_path, init):
    db = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from app import api\nimport requests\n"
    data = build.collect(write(tmp_path, {**init, "app/api.py": "", "app/db.py": db,
                                          ".importlinter": APP + OPTIONS + layers("app.api", "app.db") + FORBID}))
    assert pairs(data) == set() and "requests" not in data["modules"]
    [warning] = data["warnings"]
    assert "“F” is broken" in warning and "app.db imports requests (line 4)" in warning


def test_only_on_a_subpackage_keeps_imports_and_rules(tmp_path):
    write(tmp_path, {"app/__init__.py": "", "app/db.py": "", "app/api/__init__.py": "", "app/api/b.py": "",
                     "app/api/a.py": "from app.api import b\nfrom app import db\n", ".importlinter": APP + layers("app.api.b", "app.api.a")})
    data = build.collect(tmp_path, ["app/api"])
    assert data["tops"] == ["app.api"] and set(data["modules"]) == {"app.api", "app.api.a", "app.api.b"}
    assert pairs(data, broken=True) == {("app.api.a", "app.api.b")}


def test_ignored_import_is_not_red(tmp_path):
    data = build.collect(write(tmp_path, {
        "app/__init__.py": "", "app/hi/__init__.py": "", "app/hi/z.py": "", "app/lo/__init__.py": "import app.hi\n", "app/lo/q.py": "import app.hi.z\n",
        ".importlinter": APP + layers("app.hi", "app.lo", extra="ignore_imports =\n    app.lo -> app.hi\n")}))
    assert pairs(data, broken=True) == {("app.lo.q", "app.hi.z")}


def test_page_builds_in_an_ascii_locale(tmp_path):
    write(tmp_path, {"p/__init__.py": "", "p/m.py": "x = 'é'\n"})
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    r = subprocess.run([sys.executable, "-m", "bobmap", str(tmp_path), "-o", str(tmp_path / "x.html")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "−" in (tmp_path / "x.html").read_text(encoding="utf-8")


def test_subfolder_without_init_is_mapped(tmp_path):
    data = build.collect(write(tmp_path, {"app/__init__.py": "", "app/x.py": "", "app/ns/y.py": "from app import x\n", "app/data/z.txt": ""}))
    assert pairs(data) == {("app.ns.y", "app.x")}
    assert data["modules"]["app.ns.y"]["file"] == str(Path("app/ns/y.py")) and "app.data" not in data["modules"]


def test_unparsable_files_are_listed_and_the_rest_is_mapped(tmp_path):
    data = build.collect(write(tmp_path, {"app/__init__.py": "", "app/ok.py": "import app.bad\n", "app/bad.py": "print 'x'\n", "app/bad2.py": "def (\n"}))
    assert pairs(data) == {("app.ok", "app.bad")}
    assert len(data["warnings"]) == 2 and all(f"{n}.py does not parse" in w for n, w in zip(("bad", "bad2"), data["warnings"]))
    assert data["modules"]["app.bad"]["src"] == "print 'x'\n"


def test_library_import_is_not_a_plain_folder_of_the_same_name(tmp_path):
    data = build.collect(write(tmp_path, {"datasets/prep.py": "", "train/a.py": "from datasets import load_dataset\n", "train/b.py": "from datasets import prep\n"}))
    assert pairs(data) == {("train.b", "datasets.prep")}


def test_custom_contract_type(tmp_path):
    rule = ("from importlinter import Contract, ContractCheck\nclass My(Contract):\n    def check(self, graph, verbose):\n"
            "        return ContractCheck(kept=True)\n    def render_broken_contract(self, check): pass\n")
    config = APP + "contract_types =\n    my: app.my_rule.My\n[importlinter:contract:m]\nname = M\ntype = my\n"
    data = build.collect(write(tmp_path, {"app/__init__.py": "", "app/my_rule.py": rule, ".importlinter": config}))
    assert data["warnings"] == [] and "app.my_rule" not in sys.modules and str(tmp_path) not in sys.path


def test_source_folders_with_names_of_generated_ones(tmp_path):
    write(tmp_path, {"agent/a.py": "from env.gym import x\nimport build.b\n", "env/gym.py": "", "build/b.py": "", "dist/d.py": "",
                     "venv/pyvenv.cfg": "", "venv/lib/x.py": ""})
    data = build.collect(tmp_path)
    assert data["tops"] == ["agent", "build", "dist", "env"]
    assert pairs(data) == {("agent.a", "env.gym"), ("agent.a", "build.b")}


def test_setuptools_build_folder_is_left_out(tmp_path):
    assert build.collect(write(tmp_path, {"a/m.py": "", "build/lib/a/m.py": ""}))["tops"] == ["a"]


def test_only_with_two_packages_of_the_same_name(tmp_path):
    write(tmp_path, {"s1/app/__init__.py": "", "s1/app/one.py": "import app\nimport common\n", "s2/app/__init__.py": "", "s2/app/two.py": "import app\n",
                     "common/__init__.py": ""})
    data = build.collect(tmp_path, ["s1/app", "s2/app", "common"])
    assert data["tops"] == ["common", "s1.app", "s2.app"]
    assert pairs(data) == {("s1.app.one", "s1.app"), ("s1.app.one", "common"), ("s2.app.two", "s2.app")}
    assert all(m.get("file") for m in data["modules"].values()) and "called app" in data["warnings"][0]


def test_without_git(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert build.collect(write(tmp_path, SHOP))["commit"] is None


def test_broken_mutmut_file_is_a_warning(tmp_path):
    data = build.collect(write(tmp_path, {**SHOP, "mutants/shop/web.py.meta": ""}))
    assert "web.py.meta" in data["warnings"][0] and "mut" not in data["modules"]["shop.web"]


def test_only_with_dots(tmp_path):
    write(tmp_path, {"v1.0/m.py": "", "b/n.py": ""})
    assert build.collect(tmp_path, ["v1.0"])["tops"] == ["v1_0"]
    assert build.collect(tmp_path, ["."])["tops"] == ["b", "v1_0"]


def test_nested_functions_and_classes_are_measured(tmp_path):
    code = ("def outer(x):\n    def inner(y):\n        if y == 1: return 1\n        if y == 2: return 2\n        return 0\n    return x\n"
            "class A:\n    class B:\n        def deep(self, x):\n            return 1 if x else 2\n")
    write(tmp_path, {"app/m.py": code, "tests/test_m.py": "import sys\nsys.path.insert(0, 'app')\nimport m\ndef test():\n    assert m.outer(1) == 1\n"})
    cli.run_tests(tmp_path, [], "-q -p no:cacheprovider")
    fns = {f[0]: f[2:] for f in build.collect(tmp_path)["modules"]["app.m"]["fns"]}
    assert fns == {"outer": [1, 100, 1], "outer.inner": [3, 0, 12], "A.B.deep": [2, 0, 6]}


PROJECT = {"app/__init__.py": "", "app/m.py": "def f():\n    return 1\ndef g():\n    return 2\n", "tests/test_m.py": "from app import m\ndef test():\n    assert m.f() == 1\n"}


@pytest.fixture(autouse=True)
def this_python(request, monkeypatch):
    if "real_python" not in request.keywords:
        monkeypatch.setattr(cli, "project_python", lambda root: sys.executable)


def test_with_pytest_cov_configured(tmp_path):
    pytest.importorskip("pytest_cov")
    write(tmp_path, {**PROJECT, "pytest.ini": "[pytest]\naddopts = --cov=app\n"})
    cli.run_tests(tmp_path, [], "-q")
    assert build.collect(tmp_path)["modules"]["app.m"]["cov"] == 75


def test_with_a_coverage_minimum(tmp_path):
    write(tmp_path, {**PROJECT, ".coveragerc": "[report]\nfail_under = 95\n"})
    cli.run_tests(tmp_path, [], "-q")
    assert build.collect(tmp_path)["modules"]["app.m"]["cov"] == 75


def test_coverage_leaves_out_virtual_environments(tmp_path):
    write(tmp_path, {"main.py": "x = 1\n", "tests/test_a.py": "def test(): pass\n", ".venv/pyvenv.cfg": "", ".venv/lib/a.py": "", "myenv/pyvenv.cfg": "", "myenv/b.py": ""})
    cli.run_tests(tmp_path, [], "-q")
    files = {Path(f).name for f in json.loads((tmp_path / "coverage.json").read_text())["files"]}
    assert "main.py" in files and not files & {"a.py", "b.py"}


@pytest.mark.real_python
def test_project_python_is_not_bobmaps_own(tmp_path, monkeypatch):
    for folder in ("tool/bin", "system"):
        write(tmp_path, {f"{folder}/python3": "#!/bin/sh\n"})
        (tmp_path / folder / "python3").chmod(0o755)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "tool"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "tool/bin"), str(tmp_path / "system")]))
    assert cli.project_python(tmp_path / "project") == str(tmp_path / "system/python3")


def test_what_if_reports_rules_it_could_not_check(shop_repo):
    result = server.what_if(shop_repo, {}, "sh -c 'rm -r shop/db'", "x")
    assert any("shop rule" in w and "shop.db" in w for w in result["warnings"])


def test_what_if_lists_files_the_agent_committed(shop_repo):
    result = server.what_if(shop_repo, {}, "sh -c 'echo > shop/new.py; git add -A; git -c user.name=a -c user.email=a@a commit -qm x'", "x")
    assert "shop/new.py" in result["changed"]


def test_server_answers_when_the_build_crashes(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "collect", lambda *a, **k: 1 / 0)
    s = server.make_server(tmp_path, {}, None, 0, False)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError, match="500"):
            urllib.request.urlopen(f"http://127.0.0.1:{s.server_address[1]}")
    finally:
        s.shutdown()
