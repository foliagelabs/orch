"""Usage tracking: prices, project resolver, privacy contract, unified sync (zero token spend)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

from _support import HermeticTestCase

from orch.cli import main as cli_main
from orch.config import DEFAULT_HASH_SALT
from orch.projects import OTHER_LABEL, ProjectResolver, encode_claude_project_dir, repo_from_run_id
from orch.store import Store
from orch.usage_prices import CHECKED, OPENAI_CHECKED, OPENAI_SOURCE, SOURCE, cost as anthropic_cost, openai_cost
from orch.usage_sync import account_key, collect_usage_payload, mask_email, sync_usage_to_dashboard
from orch.webhook import USER_AGENT


def _sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class TestPricesAndHashing(HermeticTestCase):
    def test_prices(self) -> None:
        # Anthropic pricing: standard, dated suffix, long-prompt Haiku 5.5, US geo, web search.
        c_opus = anthropic_cost(
            "claude-opus-5-5",
            {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000},
        )
        self.assertAlmostEqual(c_opus or 0.0, 24.20, places=4)
        c_dated = anthropic_cost("claude-haiku-4-5-20251001", {"input_tokens": 1_000_000, "output_tokens": 0})
        self.assertAlmostEqual(c_dated or 0.0, 1.0, places=4)
        c_long = anthropic_cost("claude-haiku-5-5", {"input_tokens": 120_000, "output_tokens": 1000})
        self.assertAlmostEqual(c_long or 0.0, (120_000 * 0.50 + 1000 * 2.50) / 1e6, places=6)
        c_geo = anthropic_cost(
            "claude-opus-5-5",
            {"input_tokens": 1_000_000, "inference_geo": "us", "server_tool_use": {"web_search_requests": 2}},
        )
        self.assertAlmostEqual(c_geo or 0.0, 4.42, places=4)
        self.assertIsNone(anthropic_cost("claude-unknown-99", {"input_tokens": 100}))

        # OpenAI pricing: standard, cache_write unpriced, unknown model unpriced.
        c_codex = openai_cost(
            "gpt-5.3-codex",
            {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000},
        )
        self.assertAlmostEqual(c_codex or 0.0, 15.925, places=4)
        self.assertIsNone(openai_cost("gpt-5.3-codex", {"input_tokens": 100, "cache_write_input_tokens": 5}))
        self.assertIsNone(openai_cost("gpt-6.3-astra", {"input_tokens": 100}))

    def test_account_hash_salt_defaults_to_orch_and_is_configurable(self) -> None:
        self.assertEqual(DEFAULT_HASH_SALT, "orch:")
        self.assertEqual(account_key("anthropic", "acct-1"), _sha12("orch:acct-1"))
        self.assertEqual(account_key("google", "acct-1"), "google:" + _sha12("orch:acct-1"))
        os.environ["ORCH_HASH_SALT"] = "team-salt:"
        self.assertEqual(account_key("anthropic", "acct-1"), _sha12("team-salt:acct-1"))
        del os.environ["ORCH_HASH_SALT"]
        self.write_config({"hash_salt": "cfg-salt:"})
        self.assertEqual(account_key("openai", "acct-1"), "openai:" + _sha12("cfg-salt:acct-1"))
        self.assertEqual(mask_email("alice@example.com"), "al…@example.com")
        self.assertEqual(mask_email("not-an-email"), "")


class TestProjectResolver(HermeticTestCase):
    ORCH_HOME = Path("/srv/orch-home")
    APP_WS = "/srv/orch-home/workspaces/app-claude-20261216-234416-ccbe"

    def test_run_id_parsing(self) -> None:
        self.assertEqual(repo_from_run_id("my-app-claude-20261216-234416-ccbe"), "my-app")
        self.assertEqual(repo_from_run_id("api-codex-20261216-234416-ccbe-sub"), "api")
        self.assertEqual(repo_from_run_id("plain"), "plain")

    def test_label_rules_and_precedence(self) -> None:
        r = ProjectResolver(
            orch_home=self.ORCH_HOME,
            runs=[{"workspace_path": self.APP_WS, "repo": "app"}],
            workspace_root="/workspace/acme",
            project_map={"/workspace/acme/monorepo/services/billing": "billing"},
            home=self.home,
        )
        cases = {
            "/workspace/acme/app": "app",
            "/workspace/acme/app/src/lib": "app",
            "/workspace/acme": "acme",
            "/workspace/acme/monorepo/services/billing/api": "billing",
            "/workspace/acme/monorepo/web": "monorepo",
            f"{self.APP_WS}/src": "orch:app",
            "/srv/orch-home/workspaces/web-codex-20261216-234416-125b": "orch:web",
            "/opt/personal/side-project": "side-project",  # no include_roots: every project counts
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(r.label_for_path(path), expected)
        self.assertIsNone(r.label_for_path(""))
        self.assertIsNone(r.label_for_path(None))

    def test_include_roots_restrict_scope(self) -> None:
        r = ProjectResolver(
            orch_home=self.ORCH_HOME,
            include_roots=["/workspace/acme"],
            project_map={"/opt/shared/tooling": "tooling"},
            workspace_root="/opt",  # ignored for scoping once include_roots is set
            home=self.home,
        )
        self.assertTrue(r.restricted)
        self.assertEqual(r.label_for_path("/workspace/acme/app"), "app")
        self.assertEqual(r.label_for_path("/opt/shared/tooling/x"), "tooling")
        self.assertEqual(r.label_for_path("/srv/orch-home/workspaces/web-codex-20261216-234416-125b"), "orch:web")
        self.assertIsNone(r.label_for_path("/opt/personal/side-project"))
        self.assertIsNone(r.label_for_path("/workspace/acme-corp/x"))  # sibling, not a child
        self.assertNotEqual(r.fingerprint("orch:"), ProjectResolver(orch_home=self.ORCH_HOME, home=self.home).fingerprint("orch:"))

    def test_discovered_repo_labels_never_leak_home_directory_names(self) -> None:
        widget = self.base / "code" / "widget"
        (widget / ".git" / "worktrees" / "feature-x").mkdir(parents=True)
        worktree = self.base / "wt" / "feature-x"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {widget}/.git/worktrees/feature-x\n")
        (self.home / ".git").mkdir()  # a dotfiles repo at $HOME must not become a label
        r = ProjectResolver(orch_home=self.ORCH_HOME, home=self.home)
        self.assertEqual(r.label_for_path(str(widget / "src" / "deleted-later")), "widget")
        self.assertEqual(r.label_for_path(str(worktree / "pkg")), "widget")
        self.assertEqual(r.label_for_path(str(self.home)), "home")
        self.assertEqual(r.label_for_path(str(self.home / "notes")), "notes")

    def test_claude_encoded_directory_matching(self) -> None:
        acme = self.base / "workspace" / "acme"
        for child in ("app", "web"):
            (acme / child).mkdir(parents=True)
        orch_home = self.base / "orch-home"
        restricted = ProjectResolver(orch_home=orch_home, include_roots=[acme], home=self.home)
        web = encode_claude_project_dir(acme / "web")
        self.assertEqual(restricted.label_for_claude_dir(web), "web")
        self.assertEqual(restricted.label_for_claude_dir(web + "--claude-worktrees-fix-1"), "web")
        orch_dir = encode_claude_project_dir(orch_home / "workspaces" / "api-claude-20261216-234416-aaaa")
        self.assertEqual(restricted.label_for_claude_dir(orch_dir), "orch:api")
        self.assertIsNone(restricted.label_for_claude_dir("-opt-personal-side-project"))
        everything = ProjectResolver(orch_home=orch_home, home=self.home)
        self.assertEqual(everything.label_for_claude_dir("-opt-personal-side-project"), OTHER_LABEL)


def _claude_line(session: str, ts: str, msg_id: str, model: str, usage: dict, cwd: str | None = None) -> dict:
    line = {"type": "assistant", "sessionId": session, "timestamp": ts, "message": {"id": msg_id, "model": model, "usage": usage}}
    if cwd is not None:
        line["cwd"] = cwd
    return line


class _DashboardMock(BaseHTTPRequestHandler):
    posted: list[tuple[str, dict[str, str], list[dict]]] = []
    fail_next = True

    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        if type(self).fail_next:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        type(self).posted.append((self.path, dict(self.headers.items()), body))
        resp = json.dumps({"written": len(body)}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class TestUsageSync(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.orch_home)
        self.acme = self.base / "workspace" / "acme"
        self.billing = self.acme / "monorepo" / "services" / "billing"
        for path in (self.acme / "app", self.acme / "web", self.billing):
            path.mkdir(parents=True)
        self.user_config = self.home / ".config" / "orch"
        self.legacy_state = self.home / ".local" / "state" / "acme-usage"

    def _write_json(self, rel: str, obj: object) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")
        return path

    def _write_jsonl(self, rel: str, items: list[dict]) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(x) + "\n" for x in items), encoding="utf-8")
        return path

    def _write_codex_auth(self, account_id: str, email: str) -> None:
        claims = {"email": email, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
        self._write_json(".codex/auth.json", {"tokens": {"account_id": account_id, "id_token": f"hdr.{payload}.sig"}})

    def _config(self, billing_label: str = "billing") -> None:
        self.write_config(
            {
                "include_roots": [str(self.acme)],
                "project_map": {str(self.billing): billing_label},
                "legacy_usage_state_dir": str(self.legacy_state),
            },
            directory=self.user_config,
        )

    def test_unified_sync_scope_dedup_privacy_and_incremental_cache(self) -> None:
        self._config()
        now_ts = time.time()
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 60))
        local_stamp = time.strftime("%Y-%m-%dT%H:%M", time.localtime(now_ts - 30))

        claude_uuid, codex_raw, google_raw = "claude-acct-uuid-123", "openai-acct-id-456", "carol@example.com"
        claude_key = account_key("anthropic", claude_uuid)
        codex_key = account_key("openai", codex_raw)
        google_key = account_key("google", google_raw)

        self._write_json(
            ".claude.json",
            {
                "oauthAccount": {
                    "accountUuid": claude_uuid,
                    "emailAddress": "alice@example.com",
                    "organizationRateLimitTier": "default_claude_max_20x",
                    "organizationName": "Secret Org Name Never Post",
                }
            },
        )
        self._write_codex_auth(codex_raw, "bob@example.com")
        self._write_json(".gemini/google_accounts.json", {"active": google_raw})
        # Read-only legacy state directory configured via legacy_usage_state_dir.
        self.legacy_state.mkdir(parents=True)
        (self.legacy_state / "accounts.jsonl").write_text(json.dumps({"at": now_ts - 3600, "key": claude_key}) + "\n")
        (self.legacy_state / "sessions.json").write_text(json.dumps({"sid-orch-seen": claude_key}))
        (self.legacy_state / "statusline.json").write_text(
            json.dumps(
                {
                    "at": local_stamp,
                    "account": claude_key,
                    "rate_limits": {
                        "five_hour": {"used_percentage": 18, "resets_at": int(now_ts) + 3600},
                        "seven_day": {"used_percentage": 42, "resets_at": int(now_ts) + 86400},
                    },
                }
            )
        )

        opus = "claude-opus-5-5"
        app_ws = self.orch_home / "workspaces" / "app-claude-20261216-234416-ccbe"
        sibling = self.base / "workspace" / "acme-corp" / "x"
        projects = ".claude/projects"
        # 1) Regular checkout under an include root.
        self._write_jsonl(
            f"{projects}/{encode_claude_project_dir(self.acme / 'app')}/s1.jsonl",
            [_claude_line("sid-app-1", ts, "msg-a1", opus, {"input_tokens": 1000, "output_tokens": 250, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200}, cwd=str(self.acme / "app"))],
        )
        # 2) orch workspace transcript whose session matches SQLite run (must not double count).
        self._write_jsonl(
            f"{projects}/{encode_claude_project_dir(app_ws)}/s-orch.jsonl",
            [_claude_line("sid-orch-seen", ts, "msg-o1", opus, {"input_tokens": 500, "output_tokens": 120, "cache_read_input_tokens": 1000}, cwd=str(app_ws))],
        )
        # 3) project_map override inside a monorepo.
        self._write_jsonl(
            f"{projects}/{encode_claude_project_dir(self.billing)}/b.jsonl",
            [_claude_line("sid-bill", ts, "msg-b1", opus, {"input_tokens": 10, "output_tokens": 5}, cwd=str(self.billing / "api"))],
        )
        # 4) Transcript without cwd: falls back to the discovered repo behind the encoded dir name.
        self._write_jsonl(
            f"{projects}/{encode_claude_project_dir(self.acme / 'web')}/w.jsonl",
            [_claude_line("sid-web", ts, "msg-w1", opus, {"input_tokens": 20, "output_tokens": 7})],
        )
        # 5) Sibling directory whose encoded name shares the root prefix: exact cwd excludes it.
        self._write_jsonl(
            f"{projects}/{encode_claude_project_dir(sibling)}/x.jsonl",
            [_claude_line("sid-sib", ts, "msg-x1", opus, {"input_tokens": 77777, "output_tokens": 1}, cwd=str(sibling))],
        )
        # 6) Unrelated personal project outside include_roots: never read.
        self._write_jsonl(
            f"{projects}/-opt-personal-side-project/ignored.jsonl",
            [_claude_line("sid-ignored", ts, "msg-ign", opus, {"input_tokens": 99999, "output_tokens": 99999}, cwd="/opt/personal/side-project")],
        )

        rate_limits = {
            "secondary": {"window_minutes": 10080, "used_percent": 31, "resets_at": int(now_ts) + 86400},
            "primary": {"window_minutes": 300, "used_percent": 12, "resets_at": int(now_ts) + 3600},
        }

        def rollout(cwd: str, usage: dict, limits: dict | None = None) -> list[dict]:
            info: dict = {"last_token_usage": usage}
            if limits:
                info["rate_limits"] = limits
            return [
                {"timestamp": ts, "type": "session_meta", "payload": {"cwd": cwd, "creator_account_id": codex_raw, "plan_type": "pro"}},
                {"timestamp": ts, "type": "turn_context", "payload": {"model": "gpt-5.3-codex"}},
                {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": info}},
            ]

        codex_ws = self.orch_home / "workspaces" / "web-codex-20261216-234416-125b"
        codex_rollout = self._write_jsonl(
            ".codex/sessions/2026/12/16/rollout-test.jsonl",
            rollout(str(codex_ws), {"input_tokens": 400, "cached_input_tokens": 150, "output_tokens": 60}, rate_limits),
        )
        self._write_jsonl(
            ".codex/sessions/2026/12/16/rollout-personal.jsonl",
            rollout("/opt/personal/side-project", {"input_tokens": 5000, "output_tokens": 5000}),
        )

        def add_run(run_id: str, repo: str, provider: str, model: str, ws: str, metrics: dict, session: str = "") -> None:
            self.store.create_run(
                run_id=run_id, repo=repo, repo_path=f"/srv/src/{repo}", workspace_path=ws, branch=f"orch/{run_id}",
                title=f"{repo} run", provider=provider, model=model, effort="high", mode="swarm", isolation="dev",
                operator="alice", host="dev-workstation",
            )
            self.store.update_run(run_id, status="done", session_id=session, metrics=metrics)

        add_run("app-claude-20261216-234416-ccbe", "app", "claude", opus, str(app_ws),
                {"newInputTokens": 500, "outputTokens": 120, "cacheReadTokens": 1000, "costUsd": 0.5}, "sid-orch-seen")
        add_run("api-claude-20261216-234416-aaaa", "api", "claude", "claude-sonnet-5-5",
                str(self.orch_home / "workspaces" / "api-claude-20261216-234416-aaaa"),
                {"newInputTokens": 300, "outputTokens": 80, "costUsd": 0.12}, "sid-not-on-disk")
        add_run("docs-agy-20261216-234416-079d", "docs", "agy", "gemini-4-neon-high", "/srv/ws-agy",
                {"newInputTokens": 2000, "outputTokens": 400, "cacheReadTokens": 3000})

        agy_limits = {
            "windows": [
                {"key": "seven_day", "label": "Weekly", "used_percentage": 35, "resets_at": int(now_ts) + 86400},
                {"key": "five_hour", "label": "5-hour", "used_percentage": 2, "resets_at": int(now_ts) + 3600},
            ],
            "at": ts,
        }

        with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
            dry = sync_usage_to_dashboard(self.store, dry_run=True, days=2, machine="dev-workstation", home=self.home, now=now_ts)

        # Dry-run never writes the offset cache or the account timeline.
        self.assertTrue(dry["dryRun"])
        self.assertFalse((self.store.root / "usage" / "files-v1.json").exists())
        self.assertFalse((self.store.root / "usage" / "accounts.jsonl").exists())

        # Privacy: no raw emails, org names, out-of-scope project names, or filesystem paths.
        blob = json.dumps(dry)
        for forbidden in ("alice@example.com", "bob@example.com", "carol@example.com", "Secret Org Name", "side-project", "acme-corp", str(self.base)):
            self.assertNotIn(forbidden, blob)

        cur = dry["current"]
        self.assertEqual((cur["id"], cur["machine"], cur["account"]), ("dev-workstation", "dev-workstation", claude_key))
        self.assertEqual(cur["prices"]["checked"], CHECKED)
        self.assertEqual(cur["prices"]["source"], SOURCE)
        self.assertEqual(cur["prices"]["openai"], {"checked": OPENAI_CHECKED, "source": OPENAI_SOURCE})
        self.assertTrue(all(r["machine"] == "dev-workstation" for r in dry["usage"]))
        self.assertEqual(dry["summary"]["scope"], "include_roots")

        accts = {a["id"]: a for a in dry["accounts"]}
        self.assertEqual(set(accts), {claude_key, codex_key, google_key})
        self.assertEqual(accts[claude_key]["email"], "al…@example.com")
        self.assertEqual(accts[codex_key]["email"], "bo…@example.com")
        self.assertEqual(accts[google_key]["email"], "ca…@example.com")
        for key in (claude_key, codex_key, google_key):
            self.assertEqual(accts[key]["lastMachine"], "dev-workstation")
            self.assertEqual([w["key"] for w in accts[key]["limits"]["windows"]], ["seven_day", "five_hour"])

        usage = {(r["lane"], r["provider"]): r for r in dry["usage"]}
        self.assertEqual(
            set(usage),
            {
                ("app", "anthropic"),
                ("orch:app", "anthropic"),
                ("billing", "anthropic"),
                ("web", "anthropic"),
                ("orch:api", "anthropic"),
                ("orch:web", "openai"),
                ("orch:docs", "google"),
            },
        )
        # orch:app counted once from the transcript, not again from the SQLite run.
        self.assertEqual((usage[("orch:app", "anthropic")]["turns"], usage[("orch:app", "anthropic")]["input"]), (1, 500))
        # Codex uncached input subtracts cached_input_tokens: 400 - 150 = 250.
        self.assertEqual(usage[("orch:web", "openai")]["input"], 250)
        self.assertEqual(usage[("orch:web", "openai")]["cacheRead"], 150)

        # POST to a local mock webhook: credentials come from status.env (ORCH_* beats legacy alias).
        (self.user_config / "status.env").write_text(
            "# test credentials\n"
            "STATUS_WRITE_SECRET=legacy-alias-loses\n"
            "export ORCH_STATUS_TOKEN='test-write-secret'\n"
            "CF_ACCESS_CLIENT_ID=cf-id\n"
            "CF_ACCESS_CLIENT_SECRET=cf-sec\n",
            encoding="utf-8",
        )
        _DashboardMock.posted = []
        _DashboardMock.fail_next = True
        srv = HTTPServer(("127.0.0.1", 0), _DashboardMock)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{port}"
        try:
            # 1) A failed POST must NOT persist the offset cache.
            with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
                with self.assertRaises(OSError):
                    sync_usage_to_dashboard(self.store, days=2, machine="dev-workstation", status_url=url, home=self.home, now=now_ts)
            self.assertFalse((self.store.root / "usage" / "files-v1.json").exists())

            # 2) Success writes accounts, machines, usage AND persists the cache.
            _DashboardMock.fail_next = False
            with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
                res = sync_usage_to_dashboard(self.store, days=2, machine="dev-workstation", status_url=url, home=self.home, now=now_ts)
            self.assertEqual((res["writtenAccounts"], res["writtenMachines"], res["writtenUsage"]), (3, 1, 7))
            self.assertTrue((self.store.root / "usage" / "files-v1.json").is_file())
            self.assertEqual(
                [p for p, _, _ in _DashboardMock.posted],
                ["/api/status/accounts/_batch", "/api/status/machines/_batch", "/api/status/usage/_batch"],
            )
            hdrs = {k.lower(): v for k, v in _DashboardMock.posted[0][1].items()}
            self.assertEqual(hdrs["user-agent"], USER_AGENT)
            self.assertTrue(USER_AGENT.startswith("orch/"))
            self.assertEqual(hdrs["authorization"], "Bearer test-write-secret")
            self.assertEqual(hdrs["cf-access-client-id"], "cf-id")
            self.assertEqual(hdrs["cf-access-client-secret"], "cf-sec")

            # 3) Incremental: cached session dedup survives, only appended Codex lines are new.
            with codex_rollout.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "timestamp": ts,
                            "type": "event_msg",
                            "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}}},
                        }
                    )
                    + "\n"
                )
            with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
                again = collect_usage_payload(self.store, days=2, machine="dev-workstation", home=self.home, now=now_ts)
            again_map = {(r["lane"], r["provider"]): r for r in again["usage"]}
            self.assertEqual(again_map[("orch:app", "anthropic")]["turns"], 1)
            self.assertEqual(again_map[("orch:web", "openai")]["turns"], 2)
            self.assertEqual(again_map[("orch:web", "openai")]["input"], 330)  # 250 + 80
        finally:
            srv.shutdown()
            srv.server_close()

        # 4) Changing the project map invalidates cached labels instead of serving stale ones.
        self._config(billing_label="payments")
        with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
            relabelled = collect_usage_payload(self.store, days=2, machine="dev-workstation", home=self.home, now=now_ts)
        lanes = {r["lane"] for r in relabelled["usage"]}
        self.assertIn("payments", lanes)
        self.assertNotIn("billing", lanes)

    def test_default_scope_counts_every_project_by_repo_name(self) -> None:
        now_ts = time.time()
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 60))
        project = self.base / "elsewhere" / "side-project"
        (project / ".git").mkdir(parents=True)
        self._write_jsonl(
            f".claude/projects/{encode_claude_project_dir(project / 'src')}/s.jsonl",
            [_claude_line("sid-1", ts, "m-1", "claude-opus-5-5", {"input_tokens": 3, "output_tokens": 4}, cwd=str(project / "src"))],
        )
        payload = collect_usage_payload(self.store, days=2, machine="dev-workstation", fetch_limits=False, home=self.home, now=now_ts)
        self.assertEqual([r["lane"] for r in payload["usage"]], ["side-project"])
        self.assertEqual(payload["summary"]["scope"], "all-projects")

    def test_broken_config_fails_closed(self) -> None:
        self.user_config.mkdir(parents=True)
        (self.user_config / "config.json").write_text('{"include_roots": ["/workspace/acme"],', encoding="utf-8")
        from orch.config import ConfigError

        with self.assertRaises(ConfigError):
            collect_usage_payload(self.store, days=2, fetch_limits=False, home=self.home)

    def test_google_limits_emitted_with_zero_runs_and_labels_hide_email(self) -> None:
        now_ts = time.time()
        google_raw = "solo-agy@example.com"
        google_key = account_key("google", google_raw)
        self._write_json(".gemini/google_accounts.json", {"active": google_raw})
        self._write_json(
            ".config/orch/usage-labels.json",
            {google_key: {"label": "Primary Google", "tier": "ultra", "secret": "drop-me"}},
        )
        agy_limits = {
            "windows": [
                {"key": "seven_day", "label": "Weekly", "used_percentage": 10, "resets_at": int(now_ts) + 86400},
                {"key": "five_hour", "label": "5-hour", "used_percentage": 1, "resets_at": int(now_ts) + 3600},
            ],
            "at": "2026-12-16T20:00:00+00:00",
        }
        with mock.patch("orch.usage_sync.agy_quota_limits", return_value=agy_limits):
            payload = collect_usage_payload(self.store, days=2, machine="dev-workstation", home=self.home, now=now_ts)
        self.assertEqual(payload["usage"], [])
        self.assertEqual(len(payload["accounts"]), 1)
        g_doc = payload["accounts"][0]
        self.assertEqual(g_doc["id"], google_key)
        self.assertEqual(g_doc["provider"], "google")
        self.assertEqual(g_doc["label"], "Primary Google")
        self.assertEqual(g_doc["tier"], "ultra")
        self.assertEqual(g_doc["email"], "")  # Labelled account hides email.
        self.assertNotIn("secret", g_doc)
        self.assertEqual(g_doc["lastMachine"], "dev-workstation")
        self.assertEqual(len(g_doc["limits"]["windows"]), 2)

        # `orch sync-usage --dry-run --no-limits` works offline with no config at all.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["sync-usage", "--dry-run", "--no-limits", "--machine", "dev-workstation"])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["dryRun"])
        self.assertEqual(cli_out["machine"], "dev-workstation")
        self.assertNotIn("solo-agy@example.com", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
