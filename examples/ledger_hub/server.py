"""LedgerHub — GitHub-like multi-repo LedgerService demo built on pure-stdlib OntoLite.

Run locally with zero third-party dependencies:

    PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# Allow running directly as `python3 examples/ledger_hub/server.py`
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import ontolite  # noqa: E402
from ontolite.console import ConsoleApp  # noqa: E402
from ontolite.models import OntoliteError, plain  # noqa: E402
from seed import REPO_SPECS, build_demo_actions, seed_workspace, simulate_agent_pr  # noqa: E402


def _load_ui_html() -> str:
    return (_THIS_DIR / "ui.html").read_text(encoding="utf-8")


class LedgerHubApp:
    """Multi-repo GitHub-style HTTP router composing OntoLite `ConsoleApp` + `kb.proposals`."""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        actor: str = "steward:maya",
        read_only: bool = False,
    ) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.actor = actor
        self.read_only = bool(read_only)
        self._repo_map: dict[str, Path] = {
            spec["slug"]: self.workspace_dir / spec["file"] for spec in REPO_SPECS
        }

    def list_repos(self) -> dict[str, Any]:
        """Return all ontology repos in the workspace with live governance & PR metrics."""
        repos: list[dict[str, Any]] = []
        for spec in REPO_SPECS:
            slug = spec["slug"]
            db_path = self._repo_map[slug]
            if not db_path.exists():
                continue
            with ontolite.open(db_path, actions=build_demo_actions()) as kb:
                ov = ConsoleApp(kb, read_only=self.read_only, actor=self.actor, title=slug).overview()
                repos.append(
                    {
                        "slug": slug,
                        "org": slug.split("/")[0],
                        "name": slug.split("/")[-1],
                        "description": kb.meta.get("repo:description") or spec["description"],
                        "topic": kb.meta.get("repo:topic") or spec["topic"],
                        "db_file": db_path.name,
                        "counts": ov["counts"],
                        "entity_types": [t["name"] for t in ov["entity_types"]],
                    }
                )
        return {"actor": self.actor, "read_only": self.read_only, "repos": repos}

    def _resolve_repo(self, slug: str) -> Path:
        path = self._repo_map.get(slug)
        if path is None or not path.exists():
            raise OntoliteError(f"unknown ledger repo: {slug}", code="not_found")
        return path

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, str, bytes]:
        """Route a multi-repo HTTP request to LedgerHub or an underlying repo's `ConsoleApp`."""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query_str = f"?{parsed.query}" if parsed.query else ""
        payload = body or {}

        try:
            if method == "GET" and path == "/":
                return int(HTTPStatus.OK), "text/html; charset=utf-8", _load_ui_html().encode("utf-8")

            if method == "GET" and path == "/api/repos":
                return self._json(HTTPStatus.OK, self.list_repos())

            # Repo-scoped routes: /api/repos/<org>/<name>/<subpath...>
            if path.startswith("/api/repos/"):
                rest = path[len("/api/repos/") :]
                parts = [unquote(p) for p in rest.split("/") if p]
                if len(parts) >= 3:
                    slug = f"{parts[0]}/{parts[1]}"
                    sub_path = "/" + "/".join(parts[2:])
                    db_path = self._resolve_repo(slug)

                    if method == "POST" and sub_path == "/simulate-agent-pr":
                        if self.read_only:
                            raise OntoliteError("LedgerHub is running in read-only mode", code="read_only")
                        return self._json(HTTPStatus.OK, simulate_agent_pr(db_path, slug))

                    with ontolite.open(db_path, actions=build_demo_actions()) as kb:
                        app = ConsoleApp(kb, read_only=self.read_only, actor=self.actor, title=slug)
                        return app.dispatch(method, f"/api{sub_path}{query_str}", payload)

            return self._json(HTTPStatus.NOT_FOUND, {"code": "not_found", "message": f"unknown route: {method} {path}"})
        except OntoliteError as exc:
            status = HTTPStatus.BAD_REQUEST
            if exc.code in {"not_found", "proposal_not_found", "branch_not_found"}:
                status = HTTPStatus.NOT_FOUND
            elif exc.code in {"read_only", "sql_forbidden"}:
                status = HTTPStatus.FORBIDDEN
            elif exc.code in {"branch_conflict", "proposal_exists", "proposal_not_open", "changes_requested", "approvals_required", "checks_failed"}:
                status = HTTPStatus.CONFLICT
            return self._json(status, {"code": exc.code, "message": str(exc)})

    @staticmethod
    def _json(status: HTTPStatus, data: Any) -> tuple[int, str, bytes]:
        return int(status), "application/json; charset=utf-8", json.dumps(plain(data), ensure_ascii=False).encode("utf-8")


def create_hub_server(
    workspace_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    actor: str = "steward:maya",
    read_only: bool = False,
) -> HTTPServer:
    """Create a stdlib `HTTPServer` hosting `LedgerHubApp`."""
    app = LedgerHubApp(workspace_dir, actor=actor, read_only=read_only)

    class _Handler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            body_obj: dict[str, Any] | None = None
            if method == "POST":
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    parsed = json.loads(raw.decode("utf-8") or "{}")
                    body_obj = parsed if isinstance(parsed, dict) else {}
                except json.JSONDecodeError:
                    body_obj = {}
            status, ctype, data = app.dispatch(method, self.path, body_obj)
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return HTTPServer((host, int(port)), _Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the GitHub-like OntoLite LedgerHub demo.")
    parser.add_argument("--dir", dest="workspace", default=str(_THIS_DIR / ".demo_workspace"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--actor", default="steward:maya")
    parser.add_argument("--read-only", dest="read_only", action="store_true")
    parser.add_argument("--reseed", action="store_true", help="Reset demo ledgers to fresh seeded state")
    parser.add_argument("--open", dest="open_browser", action="store_true")
    parser.add_argument("--check", action="store_true", help="Seed and run a non-blocking smoke verification then exit")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace)
    seed_workspace(workspace, force=args.reseed)

    if args.check:
        app = LedgerHubApp(workspace, actor=args.actor, read_only=args.read_only)
        status, _, raw = app.dispatch("GET", "/api/repos")
        assert status == 200, f"expected 200, got {status}"
        data = json.loads(raw.decode("utf-8"))
        print(f"LedgerHub check OK: {len(data['repos'])} repos ready in {workspace}")
        for r in data["repos"]:
            print(f"  - {r['slug']}: {r['counts']['entities']} entities, {r['counts']['open_proposals']} open PR(s)")
        return 0

    server = create_hub_server(workspace, host=args.host, port=args.port, actor=args.actor, read_only=args.read_only)
    url = f"http://{args.host}:{args.port}/"
    print(f"OntoLite LedgerHub running at {url}  (workspace: {workspace}, actor: {args.actor})")
    print("Press Ctrl+C to stop.")
    if args.open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down LedgerHub.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
