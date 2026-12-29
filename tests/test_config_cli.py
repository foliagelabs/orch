"""Configuration, `orch init`, `orch doctor`, webhook settings, and offline-first CLI behaviour."""

from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import stat
import sys
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError

from _support import HermeticTestCase, make_temp_repo

from orch.cli import main as cli_main
from orch.config import (
    ConfigError,
    config_dir,
    config_path,
    data_dir,
    load_config,
    setting,
    starter_config,
    tilde,
    workspace_root,
)
from orch.doctor import run_checks, summarize
from orch.store import Store
from orch.webhook import (
    DEFAULT_PREVIEW_HEADER,
    InsecureWebhook,
    WebhookNotConfigured,
    post_batch,
    read_env_file,
    resolve_webhook,
)
from orch.workspace import resolve_repo_path


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TestPathsAndSettings(HermeticTestCase):
    def test_xdg_defaults_and_overrides(self) -> None:
        self.assertEqual(data_dir(), self.orch_home.resolve())
        self.assertEqual(config_dir(), self.config_dir)
        del os.environ["ORCH_HOME"], os.environ["ORCH_CONFIG_DIR"]
        self.assertEqual(data_dir(), (self.home / ".local" / "share" / "orch").resolve())
        self.assertEqual(config_dir(), self.home / ".config" / "orch")
        os.environ["XDG_DATA_HOME"] = str(self.base / "xdg-data")
        os.environ["XDG_CONFIG_HOME"] = str(self.base / "xdg-config")
        self.assertEqual(data_dir(), (self.base / "xdg-data" / "orch").resolve())
        self.assertEqual(config_dir(), self.base / "xdg-config" / "orch")
        os.environ["XDG_CONFIG_HOME"] = "relative/ignored"  # XDG spec: relative paths are ignored
        self.assertEqual(config_dir(), self.home / ".config" / "orch")
        self.assertEqual(config_dir(self.base / "h"), self.base / "h" / ".config" / "orch")
        self.assertEqual(tilde(self.home / "code"), "~/code")

    def test_env_beats_config_beats_default(self) -> None:
        self.assertEqual(setting("machine", "fallback"), "fallback")
        self.write_config({"machine": "from-config", "//machine": "comment keys are ignored"})
        self.assertEqual(setting("machine", "fallback"), "from-config")
        self.assertNotIn("//machine", load_config())
        os.environ["ORCH_MACHINE"] = "from-env"
        self.assertEqual(setting("machine", "fallback"), "from-env")

    def test_workspace_root_resolution_order(self) -> None:
        cwd = Path.cwd().resolve()
        self.assertEqual(workspace_root(), cwd)
        self.write_config({"workspace_root": str(self.base / "cfg-root")})
        self.assertEqual(workspace_root(), (self.base / "cfg-root").resolve())
        os.environ["ORCH_WORKSPACE_ROOT"] = str(self.base / "env-root")
        self.assertEqual(workspace_root(), (self.base / "env-root").resolve())

        repo = make_temp_repo(self.base / "env-root", name="app")
        self.assertEqual(resolve_repo_path("app"), ("app", repo.resolve()))
        self.assertEqual(resolve_repo_path(str(repo))[1], repo.resolve())
        with self.assertRaises(ValueError):
            resolve_repo_path("../escape")
        with self.assertRaises(ValueError):
            resolve_repo_path("missing-repo")

    def test_invalid_config_fails_closed_with_helpful_errors(self) -> None:
        bad_cases = [
            "{not json",
            "[1, 2]",
            json.dumps({"include_roots": "/workspace/acme"}),
            json.dumps({"project_map": {"/a": 1}}),
            json.dumps({"status_url": 42}),
            json.dumps({"auto_push": "yes"}),
            json.dumps({"memory_limits": {"solo": ["4G"]}}),
            json.dumps({"status_token": "do-not-store-secrets-here"}),
        ]
        for text in bad_cases:
            with self.subTest(text=text):
                config_path().parent.mkdir(parents=True, exist_ok=True)
                config_path().write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config()
        code, _, err = run_cli("status")
        self.assertEqual(code, 2)
        self.assertIn("config error", err)


_REAL_WHICH = __import__("shutil").which


@contextlib.contextmanager
def hide_tools(*names: str):
    """Pretend binaries are absent so doctor never executes real provider CLIs in tests."""

    def which(name: str, *args, **kwargs):
        return None if name in names else _REAL_WHICH(name, *args, **kwargs)

    with mock.patch("shutil.which", side_effect=which):
        yield


PROVIDER_CLIS = ("claude", "codex", "agy")


class TestInitAndDoctor(HermeticTestCase):
    def test_init_writes_documented_private_config_and_refuses_to_clobber(self) -> None:
        root = self.base / "code"
        root.mkdir()
        code, out, _ = run_cli("init", "--workspace-root", str(root), "--provider", "mock")
        self.assertEqual(code, 0, out)
        path = config_path()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        cfg = load_config()
        self.assertEqual(cfg["workspace_root"], str(root.resolve()))
        self.assertEqual(cfg["default_provider"], "mock")
        self.assertEqual(cfg["status_url"], "")
        self.assertEqual(cfg["include_roots"], [])
        raw = json.loads(path.read_text())
        self.assertTrue(any(k.startswith("//") for k in raw), "starter config should be self-documenting")
        self.assertEqual(workspace_root(), root.resolve())

        code, _, err = run_cli("init")
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        code, _, _ = run_cli("init", "--force", "--provider", "codex", "--workspace-root", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(load_config()["default_provider"], "codex")

    def test_init_print_and_home_paths_are_tilde_collapsed(self) -> None:
        code, out, _ = run_cli("init", "--print", "--workspace-root", str(self.home / "code"), "--provider", "claude")
        self.assertEqual(code, 0)
        printed = json.loads(out)
        self.assertEqual(printed["workspace_root"], "~/code")
        self.assertFalse(config_path().exists())
        self.assertEqual(set(starter_config(workspace_root="~", default_provider="mock")) >= {"workspace_root", "project_map"}, True)

    def test_doctor_reports_and_falls_back_gracefully(self) -> None:
        with hide_tools(*PROVIDER_CLIS):
            code, out, _ = run_cli("doctor", "--json")
        report = json.loads(out)
        names = {c["name"] for c in report["checks"]}
        self.assertTrue({"python", "git", "store", "containment", "config", "workspace", "webhook"} <= names)
        self.assertEqual(code, 0 if report["ok"] else 1)
        self.assertNotIn(str(self.home), out)  # paths are shown as ~/...

        with hide_tools(*PROVIDER_CLIS):
            code, out, _ = run_cli("doctor")
        self.assertIn("orch doctor (v", out)
        self.assertRegex(out, r"(ready|not ready): \d+ ok")

        # Simulate macOS / containers: no systemd-run, tmux, or provider CLIs on PATH.
        with hide_tools("systemd-run", "tmux", *PROVIDER_CLIS):
            checks = {c["name"]: c for c in run_checks(store_root=self.orch_home)}
        self.assertIn(checks["containment"]["status"], ("warn", "info"))
        self.assertIn("process-group fallback", checks["containment"]["detail"])
        self.assertEqual(checks["providers"]["status"], "warn")
        self.assertEqual(checks["claude"]["status"], "info")
        self.assertTrue(summarize(list(checks.values()))["ok"])

    def test_doctor_reports_provider_versions_without_spending_tokens(self) -> None:
        # Stand-in binary that prints a version line (the interpreter itself works even on noexec /tmp).
        def which(name: str, *args, **kwargs):
            if name == "codex":
                return sys.executable
            return None if name in PROVIDER_CLIS else _REAL_WHICH(name, *args, **kwargs)

        with mock.patch("shutil.which", side_effect=which):
            checks = {c["name"]: c for c in run_checks(store_root=self.orch_home)}
        self.assertEqual(checks["codex"]["status"], "ok")
        self.assertTrue(checks["codex"]["detail"].startswith("Python 3"), checks["codex"]["detail"])
        self.assertEqual(checks["claude"]["status"], "info")
        self.assertNotIn("providers", checks)  # at least one provider CLI was found

    def test_doctor_flags_broken_config_and_open_secret_files(self) -> None:
        self.write_config({"status_url": "ftp://nope"})
        env_file = self.config_dir / "status.env"
        env_file.write_text("ORCH_STATUS_TOKEN=abc\n")
        env_file.chmod(0o644)
        checks = {c["name"]: c for c in run_checks(store_root=self.orch_home)}
        self.assertEqual(checks["webhook"]["status"], "fail")
        self.assertEqual(checks["secrets"]["status"], "warn")
        env_file.chmod(0o600)
        checks = {c["name"]: c for c in run_checks(store_root=self.orch_home)}
        self.assertEqual(checks["secrets"]["status"], "ok")


class _Redirector(BaseHTTPRequestHandler):
    hits: list[dict[str, str]] = []

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        type(self).hits.append(dict(self.headers.items()))
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.2:9/steal")
        self.send_header("Content-Length", "0")
        self.end_headers()


class TestWebhookSettings(HermeticTestCase):
    def test_not_configured_by_default(self) -> None:
        with self.assertRaises(WebhookNotConfigured) as ctx:
            resolve_webhook()
        self.assertIn("ORCH_STATUS_URL", str(ctx.exception))
        self.assertIn("--dry-run", str(ctx.exception))

    def test_sources_precedence_and_preview_header(self) -> None:
        env_file = self.config_dir / "status.env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text("STATUS_URL=https://file.example.com/\nSTATUS_WRITE_SECRET=file-token\nSTATUS_PREVIEW=pr-7\n")
        hook = resolve_webhook()
        self.assertEqual((hook.url, hook.token, hook.preview), ("https://file.example.com", "file-token", "pr-7"))
        self.assertEqual(hook.headers()[DEFAULT_PREVIEW_HEADER], "pr-7")

        self.write_config({"status_url": "https://config.example.com", "status_preview_header": "X-Team-Preview"})
        hook = resolve_webhook()
        self.assertEqual(hook.url, "https://config.example.com")
        self.assertEqual(hook.headers()["X-Team-Preview"], "pr-7")
        self.assertNotIn(DEFAULT_PREVIEW_HEADER, hook.headers())

        os.environ["ORCH_STATUS_URL"] = "https://env.example.com"
        os.environ["ORCH_STATUS_TOKEN"] = "env-token"
        hook = resolve_webhook()
        self.assertEqual((hook.url, hook.token), ("https://env.example.com", "env-token"))
        self.assertEqual(resolve_webhook(url="https://arg.example.com").url, "https://arg.example.com")
        self.assertEqual(hook.endpoint("agents"), "https://env.example.com/api/status/agents/_batch")

        custom = self.base / "elsewhere.env"
        custom.write_text("ORCH_STATUS_TOKEN=custom-token\n")
        del os.environ["ORCH_STATUS_TOKEN"]
        self.write_config({"status_url": "https://config.example.com", "status_env_file": str(custom)})
        self.assertEqual(resolve_webhook().token, "custom-token")
        self.assertEqual(read_env_file(self.base / "missing.env"), {})

    def test_refuses_plaintext_credentials_to_remote_hosts(self) -> None:
        os.environ["ORCH_STATUS_TOKEN"] = "secret"
        with self.assertRaises(InsecureWebhook):
            resolve_webhook(url="http://status.example.com")
        self.assertEqual(resolve_webhook(url="http://127.0.0.1:8080").token, "secret")
        self.assertEqual(resolve_webhook(url="http://localhost:8080").token, "secret")
        os.environ["ORCH_STATUS_ALLOW_INSECURE"] = "1"
        self.assertEqual(resolve_webhook(url="http://status.example.com").token, "secret")
        with self.assertRaises(ValueError):
            resolve_webhook(url="ftp://status.example.com")

    def test_redirects_are_never_followed(self) -> None:
        _Redirector.hits = []
        srv = HTTPServer(("127.0.0.1", 0), _Redirector)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            hook = resolve_webhook(url=f"http://127.0.0.1:{srv.server_address[1]}", token="secret")
            with self.assertRaises(HTTPError) as ctx:
                post_batch(hook, "agents", [{"id": "x"}], timeout=5)
            self.assertEqual(ctx.exception.code, 302)
            ctx.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(len(_Redirector.hits), 1)  # the token never travelled to the Location target


class TestOfflineFirstCli(HermeticTestCase):
    def test_publishing_commands_explain_missing_webhook(self) -> None:
        for argv in (("push-dashboard",), ("push-usage",), ("sync-usage", "--no-limits")):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("No status webhook is configured", err)
                self.assertIn("ORCH_STATUS_URL", err)

    def test_sync_usage_json_works_locally_without_webhook(self) -> None:
        code, out, err = run_cli("sync-usage", "--json", "--no-limits", "--machine", "dev-workstation")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["dryRun"])
        self.assertEqual(payload["machine"], "dev-workstation")
        self.assertIn("nothing was sent", err)
        self.assertFalse((self.orch_home / "usage" / "files-v1.json").exists())

    def test_dispatch_uses_default_provider_and_cli_errors_are_clean(self) -> None:
        repo = make_temp_repo(self.base)
        code, _, err = run_cli("dispatch", "--repo", str(repo), "--title", "t", "--prompt", "p")
        self.assertEqual(code, 1)
        self.assertIn("No provider given", err)
        self.write_config({"default_provider": "mock"})
        code, out, err = run_cli(
            "dispatch", "--repo", str(repo), "--title", "Mock", "--prompt", "p", "--simulate", "claude",
            "--mock-duration", "0.2", "--wait", "--json",
        )
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual((doc["provider"], doc["status"]), ("claude", "done-unverified"))
        self.assertIn("done-unverified", run_cli("status")[1])
        self.assertEqual(json.loads(run_cli("inspect", doc["runId"])[1])["run"]["status"], "done-unverified")
        code, _, err = run_cli("cancel", doc["runId"])
        self.assertEqual(code, 1)
        self.assertIn("already finished", err)
        code, _, err = run_cli("inspect", "no-such-run")
        self.assertEqual(code, 1)
        self.assertIn("Unknown run_id", err)
        self.assertEqual(Store(self.orch_home).get_run(doc["runId"])["status"], "done-unverified")  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
