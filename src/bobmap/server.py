"""The live map: rebuilt on every page load, plus the agent what-if."""
from __future__ import annotations

import json
import secrets
import shlex
import subprocess
import tempfile
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .build import collect, page
from .graph import ProjectError

AGENT_SECONDS = 900


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise ProjectError("what-if needs git, and it is not installed") from None
    if r.returncode:
        raise ProjectError(f"git {args[0]}: {r.stderr.strip()}")
    return r.stdout.strip()


def what_if(root: Path, options: dict, agent: str, prompt: str) -> dict:
    """Let the agent change a throwaway copy of the last commit, then compare the two import graphs."""
    top = Path(_git(root, "rev-parse", "--show-toplevel"))
    if not options.get("config") and (root / ".importlinter").exists():
        options = {**options, "config": root / ".importlinter"}  # rules you have not committed yet count too
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp).resolve() / root.name
        _git(root, "worktree", "add", "--detach", str(tree))
        try:
            start = _git(tree, "rev-parse", "HEAD")  # the agent may commit, which moves HEAD
            copy = tree / root.relative_to(top)
            before = _edges(collect(copy, **options))  # not the live graph, which may hold uncommitted edits
            try:
                run = subprocess.run([*shlex.split(agent), prompt], cwd=copy, capture_output=True, encoding="utf-8", errors="replace",
                                     stdin=subprocess.DEVNULL, timeout=AGENT_SECONDS)
            except FileNotFoundError:
                raise ProjectError(f"agent command not found: {agent}") from None
            except subprocess.TimeoutExpired:
                raise ProjectError(f"the agent did not finish in {AGENT_SECONDS // 60} minutes") from None
            if run.returncode:
                raise ProjectError(f"the agent exited with {run.returncode}: {(run.stderr or run.stdout)[-600:]}")
            result = collect(copy, **options)
            after = _edges(result)
            _git(tree, "add", "-A")
            changed = _git(tree, "diff", "--cached", "--stat", start)
        finally:
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(tree)], capture_output=True)
    return {"added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()),
            "broken": sorted((*e, r) for e, rs in after.items() for r in rs - before.get(e, set())),
            "changed": changed, "warnings": result["warnings"]}  # e.g. a rule that names a module that is gone


def _edges(data: dict) -> dict[tuple[str, str], set[str]]:
    return {(a, b): {data["rules"][i]["name"] for i in broken} for a, b, _, broken in data["imports"]}


def make_server(root: Path, options: dict, agent: str | None, port: int, web_fonts: bool) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def send(self, status: int, body: str, kind: str):
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def local(self) -> bool:  # refuse other sites that point a domain name at this machine
            ok = self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")
            if not ok:
                self.send(403, "wrong host", "text/plain")
            return ok

        def do_GET(self):
            if not self.local():
                return
            if self.path != "/":
                return self.send(404, "not found", "text/plain")
            try:
                live = {"token": token, "agent": agent}
                self.send(200, page(collect(root, **options), live, web_fonts), "text/html")
            except ProjectError as e:
                self.send(500, str(e), "text/plain")
            except Exception as e:
                traceback.print_exc()
                self.send(500, f"{type(e).__name__}: {e}", "text/plain")

        def do_POST(self):
            if not self.local():
                return
            if self.path != "/whatif" or not secrets.compare_digest(self.headers.get("X-Bobmap", ""), token):
                return self.send(403, "refused", "text/plain")
            try:
                if not agent:
                    raise ProjectError("no agent set: start bobmap with --agent")
                prompt = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["prompt"]
                result = what_if(root, options, agent, prompt)
            except ProjectError as e:
                result = {"error": str(e)}
            except Exception as e:
                traceback.print_exc()
                result = {"error": f"{type(e).__name__}: {e}"}
            self.send(200, json.dumps(result), "application/json")

        def log_message(self, *args):
            pass

    try:
        return ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:  # port taken: let the system pick one
        return ThreadingHTTPServer(("127.0.0.1", 0), Handler)
