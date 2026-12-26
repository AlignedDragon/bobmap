import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from bobmap import build, cli, server
from bobmap.graph import ProjectError
from bobmap.metrics import crap


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


SHOP = {
    "shop/__init__.py": "",
    "shop/web.py": "from shop import orders\n",
    "shop/orders.py": "from shop.db import tables\n",
    "shop/db/__init__.py": "",
    "shop/db/tables.py": "import shop.helpers\n",
    "shop/helpers.py": "def late():\n    from shop import web\n",
}
RULES = "[importlinter]\nroot_package = shop\n[importlinter:contract:a]\nname = shop rule\n"
LAYERS = RULES + "type = layers\nlayers =\n    shop.web\n    shop.orders\n    shop.db\n"


def pairs(data, broken=False):
    return {(a, b) for a, b, _, rules in data["imports"] if rules or not broken}


def test_package_graph(tmp_path):
    data = build.collect(write(tmp_path, SHOP))
    assert data["tops"] == ["shop"]
    assert pairs(data) == {("shop.web", "shop.orders"), ("shop.orders", "shop.db.tables"),
                           ("shop.db.tables", "shop.helpers"), ("shop.helpers", "shop.web")}
    assert data["modules"]["shop.db"]["pkg"] and not data["modules"]["shop.web"]["pkg"]


def test_src_layout_and_ignored_folders(tmp_path):
    write(tmp_path, {f"src/{k}": v for k, v in SHOP.items()} | {"tests/__init__.py": "", ".venv/x/__init__.py": ""})
    assert build.collect(tmp_path)["tops"] == ["shop"]


def test_a_broken_rule_marks_every_import_in_the_chain_and_no_others(tmp_path):
    data = build.collect(write(tmp_path, {**SHOP, ".importlinter": LAYERS}))
    # db may not reach web, but does: db.tables -> helpers -> web
    assert pairs(data, broken=True) == {("shop.db.tables", "shop.helpers"), ("shop.helpers", "shop.web")}


@pytest.mark.parametrize("contract, expected", [
    ("type = forbidden\nsource_modules = shop.web\nforbidden_modules = shop.orders\n", {("shop.web", "shop.orders")}),
    ("type = independence\nmodules =\n    shop.web\n    shop.orders\n",
     {("shop.web", "shop.orders"), ("shop.orders", "shop.db.tables"), ("shop.db.tables", "shop.helpers"), ("shop.helpers", "shop.web")}),
    ("type = protected\nprotected_modules = shop.db\nallowed_importers = shop.web\n", {("shop.orders", "shop.db.tables")}),
])
def test_other_contract_types(tmp_path, contract, expected):
    data = build.collect(write(tmp_path, {**SHOP, ".importlinter": RULES + contract}))
    assert data["warnings"] == []
    assert pairs(data, broken=True) == expected


def test_acyclic_contract_names_an_import_in_the_cycle(tmp_path):
    data = build.collect(write(tmp_path, {**SHOP, ".importlinter": RULES + "type = acyclic_siblings\nancestors = shop\n"}))
    assert data["warnings"] == [] and len(pairs(data, broken=True)) == 1


def test_a_rule_about_a_missing_module_is_reported(tmp_path):
    data = build.collect(write(tmp_path, {**SHOP, ".importlinter": LAYERS.replace("shop.db", "shop.nope")}))
    assert "shop rule" in data["warnings"][0] and "nope" in data["warnings"][0]


SCRIPTS = {
    "a/utils.py": "", "b/utils.py": "", "a/main.py": "from utils import x\nimport os, utils\n",
    "b/deep/run.py": "import utils\nfrom . import near\n", "b/deep/near.py": "", "b/other.py": "import a.main\n",
    "b/old.py": "print 'python 2'\n",
}


def test_script_folders_resolve_bare_imports_nearest_first(tmp_path):
    data = build.collect(write(tmp_path, SCRIPTS))
    assert data["tops"] == ["a", "b"]
    assert pairs(data) == {("a.main", "a.utils"), ("b.deep.run", "b.utils"), ("b.deep.run", "b.deep.near"), ("b.other", "a.main")}
    [warning] = data["warnings"]
    assert warning.startswith("b/old.py does not parse on Python")


def test_only(tmp_path):
    write(tmp_path, SCRIPTS)
    data = build.collect(tmp_path, ["b/deep"])
    assert data["tops"] == ["b.deep"] and "a.main" not in data["modules"]
    with pytest.raises(ProjectError):
        build.collect(tmp_path, ["../x"])


def test_no_python(tmp_path):
    with pytest.raises(ProjectError, match="no Python"):
        build.collect(tmp_path)


def test_project_named_like_a_dependency(tmp_path):
    data = build.collect(write(tmp_path, {"rich/__init__.py": "", "rich/mine.py": ""}))
    assert set(data["modules"]) == {"rich", "rich.mine"}


def test_crap():
    assert crap(5, 1) == 5
    assert crap(5, 0) == 30


CODE = "class A:\n    def tested(self, x):\n        return 1 if x else 2\n\n    def untested(self, x):\n        return 1 if x else 2\n\n\nfor i in range(2):\n    if i > 5:\n        print(i)\n"


def test_metrics_from_a_real_coverage_run_and_mutmut(tmp_path):
    write(tmp_path, {"app/m.py": CODE, "app/never.py": "def f():\n    return 1\n",
                     "tests/test_m.py": "import sys\nsys.path.insert(0, 'app')\nimport m\ndef test():\n    assert m.A().tested(1) == 1\n",
                     "mutants/app/m.py.meta": json.dumps({"exit_code_by_key": {"a": 1, "b": 0, "c": 33, "d": None, "e": 36}})})
    cli.run_tests(tmp_path, [], "-q -p no:cacheprovider")
    m = build.collect(tmp_path)["modules"]
    fns = {f[0]: f[2:] for f in m["app.m"]["fns"]}
    assert fns["A.tested"] == [2, 100, 2]
    assert fns["A.untested"] == [2, 0, 6]
    assert fns["(top-level code)"][0] == 3
    assert m["app.m"]["mut"] == [2, 4]
    assert m["app.never"]["cov"] == 0  # not imported by any test: 0%, not "no data"
    assert not (tmp_path / ".coverage").exists()


@pytest.fixture(autouse=True)
def this_python(monkeypatch):
    monkeypatch.setattr(cli, "project_python", lambda root: sys.executable)


def test_page_is_not_broken_by_the_code_it_shows(tmp_path):
    nasty = "x = '</script><script>alert(1)</script> {{VIZ}} <!--'\n"
    html = build.page(build.collect(write(tmp_path, {"p/__init__.py": nasty})))
    data = html.split('id="data">')[1].split("</script>")[0]
    assert json.loads(data)["modules"]["p"]["src"] == nasty


@pytest.fixture
def shop_repo(tmp_path):
    write(tmp_path, {**SHOP, ".importlinter": LAYERS})
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    git("init"), git("add", "-A"), git("commit", "-m", "x")
    return tmp_path


def test_what_if_compares_with_the_last_commit_and_cleans_up(shop_repo, tmp_path_factory):
    (shop_repo / "shop/web.py").write_text("")  # an uncommitted edit must not show up as the agent's
    agent = tmp_path_factory.mktemp("agent") / "agent.py"
    agent.write_text("import sys\nopen('shop/orders.py','a').write(sys.argv[1])\n")
    result = server.what_if(shop_repo, {}, f"{sys.executable} {agent}", "from shop import web\n")
    assert result["added"] == [("shop.orders", "shop.web")] and result["removed"] == []
    assert result["broken"] == [("shop.orders", "shop.web", "shop rule")]
    assert "web" not in (shop_repo / "shop/orders.py").read_text()
    trees = subprocess.run(["git", "-C", str(shop_repo), "worktree", "list"], capture_output=True, text=True).stdout
    assert len(trees.splitlines()) == 1


def test_what_if_uses_uncommitted_rules(shop_repo):
    (shop_repo / ".importlinter").write_text(LAYERS.replace("shop rule", "new rule"))
    result = server.what_if(shop_repo, {}, "sh -c 'echo \"import shop.web\" >> shop/orders.py'", "x")
    assert result["broken"] == [("shop.orders", "shop.web", "new rule")]


def test_what_if_reports_a_failing_agent(shop_repo):
    with pytest.raises(ProjectError, match="not found"):
        server.what_if(shop_repo, {}, "no-such-agent-xyz", "hi")


def test_server_serves_the_map_and_refuses_other_sites(shop_repo):
    s = server.make_server(shop_repo, {}, None, 0, False)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{s.server_address[1]}"

    def status(path="/", **kw):
        try:
            return urllib.request.urlopen(urllib.request.Request(url + path, **kw)).status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        assert status() == 200
        assert status(headers={"Host": "evil.example"}) == 403
        assert status("/whatif", data=b'{"prompt":"x"}') == 403
    finally:
        s.shutdown()


def test_command_line_writes_a_file(shop_repo, tmp_path_factory, capsys):
    out = tmp_path_factory.mktemp("out") / "map.html"
    cli.main([str(shop_repo), "-o", str(out)])
    assert "2 breaking a rule (1 checked)" in capsys.readouterr().out
    assert out.stat().st_size > 1_000_000
