"""MCP stdio server: JSON-RPC 2.0 lifecycle, notifications, discovery, and dispatch arguments."""

from __future__ import annotations

import io
import json
import sys
import unittest
from unittest import mock

from _support import HermeticTestCase, make_temp_repo

from orch import __version__
from orch.cli import wait_for_runs
from orch.mcp_server import SUPPORTED_PROTOCOL_VERSIONS, handle_request, serve_stdio
from orch.store import Store


class TestMcpProtocol(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = make_temp_repo(self.base)
        self.store = Store(self.orch_home)

    def call(self, method: str, params: dict | None = None, req_id: int | None = 1) -> dict | None:
        req: dict = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            req["id"] = req_id
        if params is not None:
            req["params"] = params
        return handle_request(self.store, req, state={})

    def test_initialize_negotiates_protocol_and_identifies_as_orch(self) -> None:
        for version in SUPPORTED_PROTOCOL_VERSIONS:
            resp = self.call("initialize", {"protocolVersion": version})
            assert resp is not None
            self.assertEqual(resp["result"]["protocolVersion"], version)
        old = self.call("initialize", {"protocolVersion": "1999-01-01"})
        assert old is not None
        self.assertEqual(old["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(old["result"]["serverInfo"], {"name": "orch", "version": __version__})
        self.assertEqual(old["result"]["capabilities"], {"tools": {}})

    def test_notifications_never_get_responses(self) -> None:
        self.assertIsNone(self.call("notifications/initialized", req_id=None))
        self.assertIsNone(self.call("notifications/cancelled", {"requestId": 9}, req_id=None))
        self.assertIsNone(self.call("notifications/roots/list_changed", req_id=None))
        # Even a (malformed) notification carrying an id is not answered.
        self.assertIsNone(self.call("notifications/initialized", req_id=5))

    def test_lifecycle_and_discovery_methods(self) -> None:
        self.assertEqual(self.call("ping", req_id=3), {"jsonrpc": "2.0", "id": 3, "result": {}})
        self.assertEqual(self.call("resources/list")["result"], {"resources": []})  # type: ignore[index]
        self.assertEqual(self.call("resources/templates/list")["result"], {"resourceTemplates": []})  # type: ignore[index]
        self.assertEqual(self.call("prompts/list")["result"], {"prompts": []})  # type: ignore[index]
        unknown = self.call("does/not/exist")
        assert unknown is not None
        self.assertEqual(unknown["error"]["code"], -32601)
        invalid = handle_request(self.store, ["not", "an", "object"])
        assert invalid is not None
        self.assertEqual(invalid["error"]["code"], -32600)
        missing_method = handle_request(self.store, {"jsonrpc": "2.0", "id": 4})
        assert missing_method is not None
        self.assertEqual(missing_method["error"]["code"], -32600)

    def test_tools_list_exposes_dispatch_options(self) -> None:
        resp = self.call("tools/list")
        assert resp is not None
        tools = {t["name"]: t for t in resp["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {"orch_preflight", "orch_dispatch", "orch_status", "orch_inspect", "orch_steer", "orch_verify", "orch_cancel"},
        )
        props = tools["orch_dispatch"]["inputSchema"]["properties"]
        for key in ("yolo", "push", "isolation", "claude_teams", "mode", "simulate_provider"):
            self.assertIn(key, props)
        self.assertNotIn("provider", tools["orch_dispatch"]["inputSchema"]["required"])

    def test_tool_errors_are_reported_in_band(self) -> None:
        missing = self.call("tools/call", {"name": "orch_dispatch", "arguments": {"repo": str(self.repo)}})
        assert missing is not None
        self.assertTrue(missing["result"]["isError"])
        self.assertIn("Missing required argument", missing["result"]["content"][0]["text"])
        unknown = self.call("tools/call", {"name": "orch_nope", "arguments": {}})
        assert unknown is not None
        self.assertTrue(unknown["result"]["isError"])
        no_provider = self.call(
            "tools/call",
            {"name": "orch_dispatch", "arguments": {"repo": str(self.repo), "title": "t", "prompt": "p"}},
        )
        assert no_provider is not None
        self.assertTrue(no_provider["result"]["isError"])
        self.assertIn("No provider given", no_provider["result"]["content"][0]["text"])

    def test_dispatch_forwards_yolo_push_and_client_name(self) -> None:
        state: dict[str, str] = {}
        handle_request(
            self.store,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-code", "version": "9.9"}}},
            state=state,
        )
        resp = handle_request(
            self.store,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "orch_dispatch",
                    "arguments": {
                        "repo": str(self.repo),
                        "provider": "mock",
                        "simulate_provider": "codex",
                        "title": "MCP yolo test",
                        "prompt": "Check MCP flags",
                        "yolo": True,
                        "push": False,
                        "isolation": "strict",
                    },
                },
            },
            state=state,
        )
        assert resp is not None
        self.assertFalse(resp["result"]["isError"], resp["result"]["content"][0]["text"])
        dispatched = json.loads(resp["result"]["content"][0]["text"])
        spec = json.loads((self.store.root / "runs" / dispatched["run_id"] / "spec.json").read_text())
        self.assertTrue(spec["yolo"])
        self.assertFalse(spec["auto_push"])
        self.assertEqual(spec["isolation"], "strict")
        self.assertEqual(dispatched["dispatched_by"], "claude-code (9.9)")
        wait_for_runs(self.store, [dispatched["run_id"]], timeout_sec=15)

    def test_serve_stdio_answers_requests_and_parse_errors_only(self) -> None:
        lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                "{not json",
                "",
            ]
        )
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(lines)), mock.patch.object(sys, "stdout", out):
            self.assertEqual(serve_stdio(self.store), 0)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(len(replies), 2)


if __name__ == "__main__":
    unittest.main()
