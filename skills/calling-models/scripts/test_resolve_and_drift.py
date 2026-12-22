#!/usr/bin/env python3
"""Unit tests for agents-query.py (show/resolve), check-drift.py, and tool-call.py gemini."""
import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TOOL_CALL = HERE / "tool-call.py"
AGENTS_QUERY = HERE / "agents-query.py"
CHECK_DRIFT = HERE / "check-drift.py"
TEST_KEY = "unit-test-gateway-secret"
COMMIT = "1234567" + "a" * 33
COMMIT_2 = "89abcde" + "b" * 33
COMMIT_3 = "fedcba9" + "c" * 33


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agents_query = _load("agents_query_test_mod", AGENTS_QUERY)
check_drift = _load("check_drift_test_mod", CHECK_DRIFT)


class MockGateway:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.tool_models_override = None
        self.v1_models = ["provider/chat-ok", "ag/gemini-4-hydrogen-xhigh", "ag/gemini-3.8-flash-tiered"]
        self.ua_models = ["ag/gemini-4-hydrogen-xhigh", "ag/gemini-3.8-flash-tiered"]
        self.enabled_tools = ["jev", "gemini"]
        self.gemini_models_status = 200
        self.gemini_models = [
            {
                "id": "gemini4-carbon",
                "name": "Carbon",
                "modes": ["ask"],
                "efforts": ["default", "high"],
                "default_effort": "high",
                "timeout_s": 600,
            },
            {
                "id": "gemini4-h",
                "name": "Hydrogen",
                "modes": ["ask", "task"],
                "efforts": ["default"],
                "default_effort": "default",
                "timeout_s": 110,
            },
        ]


def start_mock_gateway():
    state = MockGateway()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            auth = self.headers.get("Authorization")
            ua = self.headers.get("User-Agent")
            with state.lock:
                state.calls.append({"path": parsed.path, "auth": auth, "ua": ua})
            if auth != f"Bearer {TEST_KEY}":
                echoed = auth.removeprefix("Bearer ") if auth else ""
                return self.reply(401, {"error": f"bad token {echoed}"})

            if parsed.path == "/tool/":
                return self.reply(200, {"object": "list", "data": [{"id": t} for t in state.enabled_tools]})
            if parsed.path == "/tool/gemini/healthz":
                return self.reply(200, {"status": "ok", "queue_depth": 0})
            if parsed.path == "/tool/jev/health":
                return self.reply(200, {"status": "ok"})
            if parsed.path == "/tool/gemini/schema":
                return self.reply(200, {"tool": "gemini", "version": 2})
            if parsed.path == "/tool/gemini/models":
                if state.gemini_models_status != 200:
                    return self.reply(state.gemini_models_status, {"error": f"status {state.gemini_models_status}"})
                models = state.tool_models_override if state.tool_models_override is not None else state.gemini_models
                return self.reply(200, {"models": models})
            if parsed.path == "/v1/models":
                if ua and ua.startswith("test-ua/"):
                    return self.reply(200, {"object": "list", "data": [{"id": m} for m in state.ua_models]})
                return self.reply(200, {"object": "list", "data": [{"id": m} for m in state.v1_models]})
            return self.reply(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


def make_routes_tsv(base_origin):
    return (
        "api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n"
        f"tool\t{base_origin}/tool\tcpa-tool\tTEST_GATEWAY_TOKEN\t/\tbearer\tavailable\tmock tool gateway\n"
        f"v1-main\t{base_origin}/v1\tresponses\tTEST_GATEWAY_TOKEN\t/models\tbearer\tavailable\tmock v1\n"
        f"v1-ua\t{base_origin}/v1\tresponses\tTEST_GATEWAY_TOKEN\t/models\tbearer\tavailable\tmock ua\n"
        "host-managed\t-\thost-managed\thost-managed\t-\t-\tunavailable\thost managed\n"
    )


def make_targets_json():
    return {
        "schema_version": 1,
        "updated_at": "2026-12-04",
        "policy": {
            "retired_ports": [19999],
            "ua_checks": [
                {
                    "api_id": "v1-ua",
                    "user_agent": "test-ua/1.0",
                    "allowed_prefixes": ["ag/gemini-4-hydrogen"],
                    "forbidden_models": ["ag/gemini-4-carbon-high"],
                }
            ],
        },
        "targets": [
            {
                "id": "gemini4-carbon",
                "aliases": ["carbon", "cpa-gemini-carbon", "gemini4-carbon"],
                "kind": "cpa-tool",
                "api_id": "tool",
                "tool": "gemini",
                "model": "gemini4-carbon",
                "mode": "ask",
                "allowed_modes": ["ask"],
                "effort": "high",
                "default_effort": "high",
                "allowed_efforts": ["default", "high"],
                "timeout_s": 600,
                "client": "cpa-gemini",
                "ask_first": False,
                "state": "available",
                "entry_doc": "local/entries.md",
                "empty_note": "",
                "empty_list": [],
                "empty_obj": {},
                "null_field": None,
            },
            {
                "id": "provider/chat-ok",
                "aliases": ["provider/chat-ok", "chat-ok"],
                "kind": "cpa-v1",
                "api_id": "v1-main",
                "model": "provider/chat-ok",
                "protocols": ["chat"],
                "client": "llm-call",
                "ask_first": False,
                "state": "available",
                "entry_doc": "local/entries.md",
            },
            {
                "id": "ag/gemini-4-hydrogen-xhigh",
                "aliases": ["ag/gemini-4-hydrogen-xhigh", "ua-hydrogen"],
                "kind": "cpa-v1",
                "api_id": "v1-ua",
                "model": "ag/gemini-4-hydrogen-xhigh",
                "requires_user_agent": "test-ua/",
                "client": "native",
                "ask_first": False,
                "state": "available",
            },
            {
                "id": "deprecated-model",
                "aliases": ["deprecated-model", "old-carbon"],
                "kind": "cpa-v1",
                "api_id": "v1-main",
                "model": "provider/old",
                "client": "llm-call",
                "ask_first": True,
                "state": "unverified",
                "replacement": "gemini4-carbon",
                "reason": "Deprecated in favor of gemini4-carbon",
            },
            {
                "id": "ambig-a",
                "aliases": ["shared-alias"],
                "kind": "harness",
                "api_id": "host-managed",
                "client": "codex",
                "invoke": "codex exec -m test-model-a -",
                "ask_first": False,
                "state": "available",
            },
            {
                "id": "ambig-b",
                "aliases": ["shared-alias"],
                "kind": "harness",
                "api_id": "host-managed",
                "client": "codex",
                "invoke": "codex exec -m test-model-b -",
                "ask_first": False,
                "state": "available",
            },
        ],
    }


class ResolveAndShowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="resolve-test-")
        self.root = Path(self.tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        self.cache_dir = self.root / "cache"
        self.server, self.thread, self.mock = start_mock_gateway()
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        (self.local / "api-routes.tsv").write_text(make_routes_tsv(self.origin), encoding="utf-8")
        (self.local / "targets.json").write_text(json.dumps(make_targets_json()), encoding="utf-8")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGENTS_LOCAL_ROOT": str(self.local),
                "AGENTS_CACHE_DIR": str(self.cache_dir),
                "TEST_GATEWAY_TOKEN": TEST_KEY,
                "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agents-query.py", *argv]):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = agents_query.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_show_gateway_and_targets(self):
        self.assertIn("gateway", agents_query.TABLES)
        self.assertIn("targets", agents_query.TABLES)
        with mock.patch.dict(os.environ, {"AGENTS_LOCAL_ROOT": ""}, clear=False):
            for name, expected in (("gateway", "# gateway doc\n"), ("targets", '{"schema_version": 1}\n')):
                with mock.patch.object(agents_query, "read_table", return_value=(COMMIT, expected)) as rt:
                    code, out, err = self.run_cli("show", name)
                self.assertEqual(code, 0)
                self.assertEqual(out, expected)
                self.assertIn(f"{COMMIT}/{agents_query.TABLES[name]}", err)
                rt.assert_called_once_with(agents_query.TABLES[name])
        # With AGENTS_LOCAL_ROOT set, show reads from local dir cleanly
        code_l, out_l, err_l = self.run_cli("show", "targets")
        self.assertEqual(code_l, 0, err_l)
        self.assertIn("gemini4-carbon", out_l)
        self.assertIn(str(self.local / "targets.json"), err_l)

    def test_resolve_local_alias_normalization_and_o2(self):
        code, out, err = self.run_cli("resolve", "  CPA Gemini-Carbon ", "--json", "--source", "local")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["id"], "gemini4-carbon")
        self.assertEqual(data["tool_base_url"], f"{self.origin}/tool/gemini")
        self.assertEqual(data["wire_protocol"], "cpa-tool")
        self.assertEqual(data["credential_ref"], "TEST_GATEWAY_TOKEN")
        self.assertEqual(data["auth_scheme"], "bearer")
        self.assertEqual(data["route_state"], "available")
        self.assertFalse(data["ask_first"])
        self.assertEqual(data["source"], str(self.local / "targets.json"))
        for omitted in ("empty_note", "empty_list", "empty_obj", "null_field"):
            self.assertNotIn(omitted, data)
        self.assertNotIn(TEST_KEY, out + err)

    def test_resolve_harness_omits_dash_base_url(self):
        res = agents_query.resolve_target("ambig-a", source="local")
        self.assertEqual(res["id"], "ambig-a")
        self.assertNotIn("base_url", res)
        self.assertNotIn("tool_base_url", res)
        self.assertNotIn("auth_scheme", res)
        self.assertEqual(res["route_state"], "unavailable")

    def test_resolve_cloud_default_caches_300s_and_ignores_data_root_local(self):
        data_root = self.root / "data"
        (data_root / "local").mkdir(parents=True)
        (data_root / "private").mkdir(parents=True)
        (data_root / "local" / "targets.json").write_text(
            json.dumps({"schema_version": 1, "targets": []}), encoding="utf-8"
        )
        (data_root / "local" / "api-routes.tsv").write_text(make_routes_tsv("http://127.0.0.1:1"), encoding="utf-8")
        (data_root / "private" / "credentials.env").write_text(f"TEST_GATEWAY_TOKEN={TEST_KEY}\n", encoding="utf-8")

        remote_targets = json.dumps(make_targets_json())
        remote_routes = make_routes_tsv(self.origin)
        clean_env = {"AGENTS_DATA_ROOT": str(data_root)}

        with mock.patch.dict(os.environ, clean_env):
            os.environ.pop("AGENTS_LOCAL_ROOT", None)
            os.environ.pop("TEST_GATEWAY_TOKEN", None)
            with mock.patch.object(
                agents_query,
                "read_tables",
                return_value=(COMMIT, {"local/targets.json": remote_targets, "local/api-routes.tsv": remote_routes}),
            ) as rt:
                # 1. Default without AGENTS_LOCAL_ROOT ignores AGENTS_DATA_ROOT/local and fetches remote once
                code, out, err = self.run_cli("resolve", "carbon", "--json", "--live")
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertEqual(data["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")
                self.assertTrue(data["live"]["verified"])  # credential came from AGENTS_DATA_ROOT/private/credentials.env
                rt.assert_called_once()
                self.assertEqual(tuple(rt.call_args.args[0]), ("local/targets.json", "local/api-routes.tsv"))

                # 2. Second call within 300s hits cache without fetching remote again
                code2, out2, err2 = self.run_cli("resolve", "carbon", "--json")
                self.assertEqual(code2, 0, err2)
                self.assertEqual(rt.call_count, 1)
                self.assertIn("from cache", err2)
                self.assertNotIn("STALE", err2)
                self.assertEqual(json.loads(out2)["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")

                # 3. --refresh bypasses fresh 300s cache and fetches live origin/main
                rt.return_value = (COMMIT_2, {"local/targets.json": remote_targets, "local/api-routes.tsv": remote_routes})
                code3, out3, err3 = self.run_cli("resolve", "carbon", "--json", "--refresh")
                self.assertEqual(code3, 0, err3)
                self.assertEqual(rt.call_count, 2)
                self.assertEqual(json.loads(out3)["source"], f"{agents_query.SOURCE}/{COMMIT_2}/local/targets.json")

                # 4. Expired cache (> 300s) triggers refetch
                cache_file = self.cache_dir / "targets.json"
                rec = json.loads(cache_file.read_text(encoding="utf-8"))
                rec["fetched_at"] = time.time() - 301
                cache_file.write_text(json.dumps(rec), encoding="utf-8")
                rt.return_value = (COMMIT_3, {"local/targets.json": remote_targets, "local/api-routes.tsv": remote_routes})
                code4, out4, err4 = self.run_cli("resolve", "carbon", "--json")
                self.assertEqual(code4, 0, err4)
                self.assertEqual(rt.call_count, 3)
                self.assertEqual(json.loads(out4)["source"], f"{agents_query.SOURCE}/{COMMIT_3}/local/targets.json")

    def test_resolve_stale_cache_fallback_and_remote_without_cache_exits_2(self):
        remote_targets = json.dumps(make_targets_json())
        remote_routes = make_routes_tsv(self.origin)
        os.environ.pop("AGENTS_LOCAL_ROOT", None)

        # Remote error with no cache -> exit 2
        with mock.patch.object(
            agents_query,
            "read_tables",
            side_effect=subprocess.CalledProcessError(128, ["git", "fetch"], stderr="network down"),
        ):
            code, _, err = self.run_cli("resolve", "carbon", "--json")
            self.assertEqual(code, 2)
            self.assertIn("读取 GitHub 私有仓库失败", err)

        # Seed cache then mark expired; remote error falls back to STALE cache
        with mock.patch.object(
            agents_query,
            "read_tables",
            return_value=(COMMIT, {"local/targets.json": remote_targets, "local/api-routes.tsv": remote_routes}),
        ):
            code, _, err = self.run_cli("resolve", "carbon", "--json")
            self.assertEqual(code, 0, err)

        cache_file = self.cache_dir / "targets.json"
        rec = json.loads(cache_file.read_text(encoding="utf-8"))
        rec["fetched_at"] = time.time() - 305
        cache_file.write_text(json.dumps(rec), encoding="utf-8")

        with mock.patch.object(
            agents_query,
            "read_tables",
            side_effect=subprocess.TimeoutExpired(["git", "fetch"], 15),
        ):
            code, out, err = self.run_cli("resolve", "carbon", "--json")
            self.assertEqual(code, 0, err)
            self.assertIn("STALE cache", err)
            self.assertEqual(json.loads(out)["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")

        # --refresh with a fresh cache also falls back to STALE cache if remote fails
        rec["fetched_at"] = time.time() - 10
        cache_file.write_text(json.dumps(rec), encoding="utf-8")
        with mock.patch.object(
            agents_query,
            "read_tables",
            side_effect=subprocess.CalledProcessError(128, ["git", "fetch"], stderr="boom"),
        ):
            code, out, err = self.run_cli("resolve", "carbon", "--json", "--refresh")
            self.assertEqual(code, 0, err)
            self.assertIn("STALE cache", err)
            self.assertEqual(json.loads(out)["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")

    def test_resolve_supports_read_table_monkeypatch(self):
        remote_targets = json.dumps(make_targets_json())
        remote_routes = make_routes_tsv(self.origin)
        os.environ.pop("AGENTS_LOCAL_ROOT", None)

        def fake_read(path, deadline=None):
            if path == "local/targets.json":
                return COMMIT, remote_targets
            if path == "local/api-routes.tsv":
                return COMMIT, remote_routes
            raise AssertionError(path)

        with mock.patch.object(agents_query, "read_table", side_effect=fake_read) as rt:
            code, out, err = self.run_cli("resolve", "carbon", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(rt.call_count, 2)
        self.assertEqual(json.loads(out)["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")

    def test_resolve_source_remote_ignores_local_root_and_source_local_uses_data_root(self):
        remote_targets = json.dumps(make_targets_json())
        remote_routes = make_routes_tsv(self.origin)

        # Even with AGENTS_LOCAL_ROOT set, --source remote ignores it and reads remote
        with mock.patch.object(
            agents_query,
            "read_tables",
            return_value=(COMMIT, {"local/targets.json": remote_targets, "local/api-routes.tsv": remote_routes}),
        ):
            code, out, err = self.run_cli("resolve", "carbon", "--json", "--source", "remote")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["source"], f"{agents_query.SOURCE}/{COMMIT}/local/targets.json")

        # With AGENTS_LOCAL_ROOT unset, --source local reads <AGENTS_DATA_ROOT>/local strictly
        data_root = self.root / "data"
        (data_root / "local").mkdir(parents=True)
        (data_root / "local" / "targets.json").write_text(remote_targets, encoding="utf-8")
        (data_root / "local" / "api-routes.tsv").write_text(remote_routes, encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENTS_DATA_ROOT": str(data_root)}):
            os.environ.pop("AGENTS_LOCAL_ROOT", None)
            code, out, err = self.run_cli("resolve", "carbon", "--json", "--source", "local")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["source"], str(data_root / "local" / "targets.json"))

    def test_resolve_unavailable_not_found_and_ambiguous_exit_1(self):
        code, out, err = self.run_cli("resolve", "old-carbon", "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["state"], "unverified")
        self.assertEqual(data["replacement"], "gemini4-carbon")
        self.assertIn("replacement=gemini4-carbon", err)

        code, out, err = self.run_cli("resolve", "does-not-exist", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {"status": "not_found", "source": str(self.local / "targets.json")})
        self.assertTrue(err.strip())

        code, out, err = self.run_cli("resolve", "shared-alias", "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["status"], "ambiguous")
        self.assertEqual(data["matches"], ["ambig-a", "ambig-b"])
        self.assertIn("ambig-a", err)

    def test_resolve_missing_local_exits_2(self):
        (self.local / "targets.json").unlink()
        code, _, err = self.run_cli("resolve", "carbon", "--source", "local")
        self.assertEqual(code, 2)
        self.assertIn("missing", err)

        # When AGENTS_LOCAL_ROOT is set, default also reads local strictly with no remote fallback
        code_def, _, err_def = self.run_cli("resolve", "carbon")
        self.assertEqual(code_def, 2)
        self.assertIn("missing", err_def)

    def test_resolve_local_missing_routes_is_strict(self):
        (self.local / "api-routes.tsv").unlink()
        code, _, err = self.run_cli("resolve", "carbon")
        self.assertEqual(code, 2)
        self.assertIn("missing", err)

    def test_resolve_live_match_mismatch_and_redaction(self):
        code, out, err = self.run_cli("resolve", "carbon", "--json", "--live")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["live"]["verified"])
        self.assertEqual(data["live"]["model"], "gemini4-carbon")

        # Mismatch on live modes & timeout
        self.mock.tool_models_override = [
            {
                "id": "gemini4-carbon",
                "modes": ["ask", "task"],
                "efforts": ["default", "high"],
                "default_effort": "high",
                "timeout_s": 120,
            }
        ]
        code, out, _ = self.run_cli("resolve", "carbon", "--json", "--live")
        self.assertEqual(code, 0)
        live = json.loads(out)["live"]
        self.assertFalse(live["verified"])
        self.assertTrue(any("allowed_modes" in m for m in live["mismatches"]))
        self.assertTrue(any("timeout_s" in m for m in live["mismatches"]))

        # Auth error redacts token
        with mock.patch.dict(os.environ, {"TEST_GATEWAY_TOKEN": "wrong-key"}):
            self.mock.tool_models_override = None
            res = agents_query.resolve_target("carbon", source="local", live=True)
        self.assertFalse(res["live"]["verified"])
        self.assertNotIn("wrong-key", res["live"]["error"])
        self.assertIn("[REDACTED]", res["live"]["error"])


class CheckDriftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="drift-test-")
        self.local = Path(self.tmp.name) / "local"
        self.local.mkdir()
        self.server, self.thread, self.mock = start_mock_gateway()
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        (self.local / "api-routes.tsv").write_text(make_routes_tsv(self.origin), encoding="utf-8")
        clean_targets = make_targets_json()
        clean_targets["targets"] = [t for t in clean_targets["targets"] if t["id"] != "ambig-b"]
        (self.local / "targets.json").write_text(json.dumps(clean_targets), encoding="utf-8")
        routes_mod = _load("routes_for_drift_setup", HERE / "routes.py")
        rendered_entries = agents_query.render_entries_markdown(
            clean_targets, routes_mod.parse(make_routes_tsv(self.origin))
        )
        (self.local / "entries.md").write_text(rendered_entries, encoding="utf-8")
        (self.local / "harnesses.md").write_text("# Harnesses\nNote: migrated from 19999 in Dec.\n", encoding="utf-8")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TEST_GATEWAY_TOKEN": TEST_KEY,
                "HTTP_PROXY": "http://127.0.0.1:9",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def run_drift(self, *extra):
        return subprocess.run(
            [sys.executable, "-B", str(CHECK_DRIFT), "--local-dir", str(self.local), "--json", *extra],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_offline_clean_pass_allows_prose_port_number(self):
        proc = self.run_drift()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["checks_run"], [
            "targets_schema",
            "families_integrity",
            "entries_sync",
            "codex_explicit_model",
            "route_state_consistency",
            "ua_checks_sync",
            "retired_ports",
            "relative_links",
        ])

    def test_offline_catches_schema_retired_port_url_and_dead_link(self):
        data = make_targets_json()
        # Duplicate normalized alias across targets, unknown api_id, invalid mode/effort
        data["targets"][1]["aliases"].append("CARBON")
        data["targets"][1]["api_id"] = "missing-api"
        data["targets"][0]["mode"] = "task"
        data["targets"][0]["effort"] = "xhigh"
        data["targets"][0]["default_effort"] = "xhigh"
        routes_mod = _load("routes_for_mut1", HERE / "routes.py")
        (self.local / "targets.json").write_text(json.dumps(data), encoding="utf-8")
        (self.local / "entries.md").write_text(
            agents_query.render_entries_markdown(data, routes_mod.parse(make_routes_tsv(self.origin))),
            encoding="utf-8",
        )
        (self.local / "harnesses.md").write_text(
            "Active URL: http://127.0.0.1:19999/tool/gemini\nBroken [link](missing.md#sec)\n",
            encoding="utf-8",
        )
        proc = self.run_drift()
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        checks = {i["check"] for i in report["issues"]}
        self.assertEqual(checks, {"targets_schema", "retired_ports", "relative_links"})
        details = "\n".join(i["detail"] for i in report["issues"])
        self.assertIn("duplicates target", details)
        self.assertIn("missing-api", details)
        self.assertIn("mode 'task'", details)
        self.assertIn("effort 'xhigh'", details)
        self.assertIn("default_effort 'xhigh'", details)
        self.assertIn("19999", details)
        self.assertIn("missing.md", details)

    def test_offline_catches_id_vs_alias_collision(self):
        data = make_targets_json()
        data["targets"] = [t for t in data["targets"] if t["id"] != "ambig-b"]
        # Target 0 has id "gemini4-carbon"; remove it from its own aliases so only id registers it,
        # then collide from target 1's aliases.
        data["targets"][0]["aliases"] = ["carbon"]
        data["targets"][1]["aliases"].append("Gemini4 Carbon")
        routes_mod = _load("routes_for_mut2", HERE / "routes.py")
        (self.local / "targets.json").write_text(json.dumps(data), encoding="utf-8")
        (self.local / "entries.md").write_text(
            agents_query.render_entries_markdown(data, routes_mod.parse(make_routes_tsv(self.origin))),
            encoding="utf-8",
        )
        proc = self.run_drift()
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertTrue(
            any(
                i["check"] == "targets_schema" and "duplicates target 'gemini4-carbon'" in i["detail"]
                for i in report["issues"]
            ),
            report["issues"],
        )

    def test_live_checks_pass_and_catch_drift(self):
        # Remove ambiguous duplicate aliases so offline schema is clean
        data = make_targets_json()
        data["targets"] = [t for t in data["targets"] if t["id"] != "ambig-b"]
        routes_mod = _load("routes_for_live", HERE / "routes.py")
        (self.local / "targets.json").write_text(json.dumps(data), encoding="utf-8")
        (self.local / "entries.md").write_text(
            agents_query.render_entries_markdown(data, routes_mod.parse(make_routes_tsv(self.origin))),
            encoding="utf-8",
        )
        self.mock.ua_models = ["ag/gemini-4-hydrogen-xhigh"]

        proc = self.run_drift("--live")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["issues"], [])

        # Inject drift across all live checks
        self.mock.v1_models = []
        self.mock.ua_models = ["ag/gemini-4-carbon-high", "ag/other-model"]
        self.mock.enabled_tools = ["jev"]
        self.mock.tool_models_override = [
            {
                "id": "gemini4-carbon",
                "modes": ["ask", "task"],
                "efforts": ["default"],
                "default_effort": "default",
                "timeout_s": 300,
            }
        ]
        proc = self.run_drift("--live")
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        checks = {i["check"] for i in report["issues"]}
        self.assertEqual(checks, {"live_v1_models", "live_ua_checks", "live_tools", "live_tool_models"})

        # 404 on tool /models gives warning only (exit 0 when other checks pass)
        self.mock.v1_models = ["provider/chat-ok"]
        self.mock.ua_models = ["ag/gemini-4-hydrogen-xhigh"]
        self.mock.enabled_tools = ["jev", "gemini"]
        self.mock.gemini_models_status = 404
        proc = self.run_drift("--live")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual([i["severity"] for i in report["issues"]], ["warning"])


class ToolCallGeminiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gemini-tool-test-")
        self.root = Path(self.tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        self.server, self.thread, self.mock = start_mock_gateway()
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.key_file = self.root / "cred.txt"
        self.key_file.write_text(TEST_KEY + "\n", encoding="utf-8")
        (self.local / "api-routes.tsv").write_text(
            "api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n"
            f"tool\t{self.origin}/tool\tcpa-tool\tfile:{self.key_file}\t/\tbearer\tavailable\tmock\n",
            encoding="utf-8",
        )
        self.stub_log = self.root / "stub_calls.jsonl"
        self.stub_bin = self.root / "cpa-gemini"
        self.stub_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "prompt = sys.stdin.read()\n"
            "args = sys.argv[1:]\n"
            "tok_idx = args.index('--token-env')\n"
            "tok_var = args[tok_idx + 1]\n"
            "tok_val = os.environ.get(tok_var, '')\n"
            "log = os.environ['STUB_LOG']\n"
            "with open(log, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'argv': args, 'prompt': prompt, 'token_env': tok_var, 'has_token': bool(tok_val)}) + '\\n')\n"
            "if 'CONFIRM' in prompt:\n"
            "    print(json.dumps({'session_id': 's-conf', 'request_id': 'r-conf', 'status': 'confirmation_required', 'reply': None, 'confirmation': {'prompt': 'Proceed?'}, 'error': {'code': 'confirmation_required', 'detail': 'Proceed?'}}))\n"
            "    sys.exit(2)\n"
            "if 'LEAK' in prompt:\n"
            "    sys.stderr.write('boom token=' + tok_val + '\\n')\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'session_id': 's-1', 'request_id': 'r-1', 'status': 'complete', 'reply': 'echo:' + prompt.strip(), 'external_url': 'https://gemini.google.com/app/abc'}))\n",
            encoding="utf-8",
        )
        self.stub_bin.chmod(self.stub_bin.stat().st_mode | stat.S_IXUSR)
        self.env = dict(os.environ)
        self.env["AGENTS_LOCAL_ROOT"] = str(self.local)
        self.env["STUB_LOG"] = str(self.stub_log)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.env.pop(k, None)
        self.out = self.root / "out.jsonl"
        self.inp = self.root / "in.jsonl"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def run_tool(self, *args, stdin=None, env=None):
        return subprocess.run(
            [sys.executable, "-B", str(TOOL_CALL), *args],
            env=env or self.env,
            text=True,
            capture_output=True,
            input=stdin,
            timeout=30,
        )

    def test_health_list_models_and_schema(self):
        health = self.run_tool("gemini", "--health")
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertEqual(json.loads(health.stdout)["status"], "ok")
        self.assertIn("/tool/gemini/healthz", [c["path"] for c in self.mock.calls])

        jev_health = self.run_tool("jev", "--health")
        self.assertEqual(jev_health.returncode, 0, jev_health.stderr)
        self.assertIn("/tool/jev/health", [c["path"] for c in self.mock.calls])

        models = self.run_tool("gemini", "--list-models")
        self.assertEqual(models.returncode, 0, models.stderr)
        self.assertIn("gemini4-carbon", models.stdout)

        schema = self.run_tool("gemini", "--schema")
        self.assertEqual(schema.returncode, 0, schema.stderr)
        self.assertEqual(json.loads(schema.stdout)["tool"], "gemini")

    def test_single_shot_prompt_and_stdin_delegates_without_token_in_argv(self):
        attach_file = self.root / "note.txt"
        attach_file.write_text("hello", encoding="utf-8")

        res = self.run_tool(
            "gemini",
            "--cpa-gemini-bin", str(self.stub_bin),
            "--prompt", "hi carbon",
            "--model", "gemini4-carbon",
            "--effort", "high",
            "--attach", str(attach_file),
            "--out", str(self.out),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = [json.loads(line) for line in self.out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["ok"])
        self.assertEqual(rows[0]["reply"], "echo:hi carbon")
        self.assertEqual(rows[0]["tool_status"], "complete")
        self.assertEqual(rows[0]["session_id"], "s-1")

        stub_call = json.loads(self.stub_log.read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(stub_call["has_token"])
        self.assertEqual(stub_call["prompt"], "hi carbon")
        self.assertNotIn(TEST_KEY, " ".join(stub_call["argv"]))
        self.assertIn(f"{self.origin}/tool/gemini", stub_call["argv"])
        self.assertIn("--attach", stub_call["argv"])

        # stdin prompt with '-'
        out2 = self.root / "out2.jsonl"
        res2 = self.run_tool(
            "gemini",
            "--cpa-gemini-bin", str(self.stub_bin),
            "--prompt", "-",
            "--out", str(out2),
            stdin="from stdin\n",
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(json.loads(out2.read_text(encoding="utf-8").strip())["reply"], "echo:from stdin")

    def test_jsonl_batch_confirmation_required_and_redaction(self):
        self.inp.write_text(
            "\n".join([
                json.dumps({"id": "ok1", "prompt": "normal", "model": "gemini4-carbon"}),
                json.dumps({"id": "conf1", "prompt": "CONFIRM me"}),
                json.dumps({"id": "leak1", "prompt": "LEAK"}),
            ]) + "\n",
            encoding="utf-8",
        )
        res = self.run_tool(
            "gemini",
            "--cpa-gemini-bin", str(self.stub_bin),
            "--in", str(self.inp),
            "--out", str(self.out),
        )
        self.assertEqual(res.returncode, 1)
        rows = {json.loads(l)["id"]: json.loads(l) for l in self.out.read_text(encoding="utf-8").splitlines()}
        self.assertTrue(rows["ok1"]["ok"])
        self.assertFalse(rows["conf1"]["ok"])
        self.assertEqual(rows["conf1"]["status"], 2)
        self.assertEqual(rows["conf1"]["tool_status"], "confirmation_required")
        self.assertEqual(rows["conf1"]["confirmation"], {"prompt": "Proceed?"})
        self.assertFalse(rows["leak1"]["ok"])
        self.assertIn("[REDACTED]", rows["leak1"]["error"])
        self.assertNotIn(TEST_KEY, self.out.read_text(encoding="utf-8") + res.stderr)

    def test_missing_binary_and_conflicting_prompt_in_exit_2(self):
        clean_env = dict(self.env)
        clean_env["PATH"] = str(self.root / "empty_bin")
        clean_env.pop("CPA_GEMINI_BIN", None)
        res = self.run_tool("gemini", "--prompt", "hi", "--out", str(self.out), env=clean_env)
        self.assertEqual(res.returncode, 2)
        self.assertIn("cpa-gemini binary not found", res.stderr)

        self.inp.write_text('{"id": "1", "prompt": "a"}\n', encoding="utf-8")
        res_both = self.run_tool(
            "gemini",
            "--cpa-gemini-bin", str(self.stub_bin),
            "--prompt", "hi",
            "--in", str(self.inp),
            "--out", str(self.out),
        )
        self.assertEqual(res_both.returncode, 2)
        self.assertIn("not both", res_both.stderr)



class SingleSourceAskAndDriftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="al3-test-")
        self.local = Path(self.tmp.name) / "local"
        self.local.mkdir()
        self.routes_tsv = (
            "api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n"
            "tool\thttp://127.0.0.1:8317/tool\tcpa-tool\tTEST_KEY\t/\tbearer\tavailable\ttools\n"
            "cpa-yf\thttp://127.0.0.1:8317/v1\tresponses\tTEST_KEY\t/models\tbearer\tavailable\tyf\n"
            "cpa-ag\thttp://127.0.0.1:8317/v1\tresponses\tTEST_KEY\t/models\tbearer\tavailable\tag\n"
            "cpa-down\thttp://127.0.0.1:8317/v1\tresponses\tTEST_KEY\t/models\tbearer\tunavailable\tdown\n"
            "host-managed\t-\thost-managed\thost-managed\t-\t-\tunavailable\thost\n"
        )
        self.targets_data = {
            "schema_version": 1,
            "updated_at": "2026-12-22",
            "policy": {
                "retired_ports": [18930],
                "ua_checks": [
                    {
                        "api_id": "cpa-ag",
                        "user_agent": "antigravity/cli/1.4.7",
                        "allowed_prefixes": ["ag/gemini-helium"],
                        "forbidden_models": ["ag/gemini-4-hydrogen-xhigh"],
                    }
                ],
            },
            "families": {
                "gemini": {
                    "aliases": ["gemini"],
                    "candidates": ["gemini4-carbon", "ag/gemini-helium"],
                    "note": "Choose web vs native agy.",
                }
            },
            "targets": [
                {
                    "id": "gemini4-carbon",
                    "aliases": ["carbon", "gemini4-carbon"],
                    "kind": "cpa-tool",
                    "api_id": "tool",
                    "tool": "gemini",
                    "model": "gemini4-carbon",
                    "machines": "WSL",
                    "invoke": "cpa-gemini --model gemini4-carbon --mode ask -p \"hi\"",
                    "ask_first": False,
                    "state": "available",
                    "verified_at": "2026-12-22",
                    "notes": "Carbon web ask-only.",
                },
                {
                    "id": "ag/gemini-helium",
                    "aliases": ["ag/gemini-helium", "helium", "hel"],
                    "kind": "cpa-v1",
                    "api_id": "cpa-ag",
                    "model": "ag/gemini-helium",
                    "requires_user_agent": "antigravity/cli/",
                    "client": "agy-min",
                    "ask_first": False,
                    "state": "available",
                    "notes": "Native agy only.",
                },
                {
                    "id": "ag/gemini-4-hydrogen-xhigh",
                    "aliases": ["ag/gemini-4-hydrogen-xhigh"],
                    "kind": "cpa-v1",
                    "api_id": "cpa-ag",
                    "model": "ag/gemini-4-hydrogen-xhigh",
                    "requires_user_agent": "antigravity/cli/",
                    "client": "agy-min",
                    "ask_first": False,
                    "state": "unavailable",
                    "reason": "Retired in favor of helium.",
                    "replacement": "ag/gemini-helium",
                },
                {
                    "id": "vela",
                    "aliases": ["vela"],
                    "kind": "cpa-tool",
                    "api_id": "tool",
                    "tool": "vela",
                    "ask_first": False,
                    "state": "unavailable",
                    "reason": "Decommissioned 2026-12-22.",
                    "replacement": "jev",
                    "notes": "Span extraction has no replacement.",
                },
                {
                    "id": "jev",
                    "aliases": ["jev", "d3-ultra"],
                    "kind": "cpa-tool",
                    "api_id": "tool",
                    "tool": "jev",
                    "model": "d3-ultra",
                    "ask_first": False,
                    "state": "available",
                    "notes": "Free decision model.",
                },
                {
                    "id": "yf/deepseek-flash",
                    "aliases": ["yf/deepseek-flash"],
                    "kind": "cpa-v1",
                    "api_id": "cpa-yf",
                    "model": "yf/deepseek-flash",
                    "ask_first": False,
                    "state": "available",
                    "notes": "Direct use approved.",
                },
                {
                    "id": "yf/glm-flash",
                    "aliases": ["yf/glm-flash"],
                    "kind": "cpa-v1",
                    "api_id": "cpa-yf",
                    "model": "yf/glm-flash",
                    "ask_first": True,
                    "ask_first_reason": "Paid yf/* requires approval.",
                    "state": "available",
                    "pending_note": "Check price.",
                },
                {
                    "id": "codex",
                    "aliases": ["codex"],
                    "kind": "harness",
                    "api_id": "host-managed",
                    "client": "codex",
                    "invoke": "codex -m <model>；codex-off exec resume <id> -",
                    "ask_first": False,
                    "state": "available",
                },
            ],
        }
        (self.local / "api-routes.tsv").write_text(self.routes_tsv, encoding="utf-8")
        (self.local / "targets.json").write_text(json.dumps(self.targets_data, ensure_ascii=False), encoding="utf-8")
        routes_mod = _load("routes_al3", HERE / "routes.py")
        rendered = agents_query.render_entries_markdown(self.targets_data, routes_mod.parse(self.routes_tsv))
        (self.local / "entries.md").write_text(rendered, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        env = dict(os.environ)
        env["AGENTS_LOCAL_ROOT"] = str(self.local)
        proc = subprocess.run(
            [sys.executable, "-B", str(AGENTS_QUERY), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def run_drift(self):
        return subprocess.run(
            [sys.executable, "-B", str(CHECK_DRIFT), "--local-dir", str(self.local), "--json"],
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_ask_honors_local_root_normalizes_quotes_and_shows_rich_fields(self):
        code, out, err = self.run_cli("ask", "「carbon」")
        self.assertEqual(code, 0, err)
        self.assertIn("gemini4-carbon", out)
        self.assertIn("可用 (available)", out)
        self.assertIn("先问文浩？  否", out)
        self.assertIn(str(self.local / "targets.json"), out)

        code2, out2, err2 = self.run_cli("ask", "yf/glm-flash")
        self.assertEqual(code2, 0, err2)
        self.assertIn("先问文浩？  是（Paid yf/* requires approval.）", out2)
        self.assertIn("待核  Check price.", out2)

    def test_ask_unavailable_reports_reason_and_replacement_never_available(self):
        expected = "已下线，禁止静默替换：先告诉用户它已下线，问要不要换成 jev，不要自己换。"
        code, out, _ = self.run_cli("ask", "vela")
        self.assertEqual(code, 0)
        self.assertIn("已下线/不可用", out)
        self.assertIn(expected, out)
        self.assertIn("Decommissioned 2026-12-22.", out)
        self.assertIn("jev", out)
        self.assertNotIn("可用 (available)", out)

        code_r, out_r, err_r = self.run_cli("resolve", "vela", "--json")
        self.assertEqual(code_r, 1)
        data_r = json.loads(out_r)
        self.assertEqual(data_r["notice"], expected)
        self.assertIn(expected, err_r)

        code_t, out_t, err_t = self.run_cli("resolve", "vela")
        self.assertEqual(code_t, 1)
        self.assertIn(expected, out_t)
        self.assertIn(expected, err_t)

        entries_text = (self.local / "entries.md").read_text(encoding="utf-8")
        self.assertIn(expected, entries_text)

    def test_unavailable_without_replacement_notice_everywhere(self):
        bad_free = json.loads((self.local / "targets.json").read_text(encoding="utf-8"))
        bad_free["targets"].append({
            "id": "legacy-tool",
            "aliases": ["legacy-tool"],
            "kind": "cpa-tool",
            "api_id": "tool",
            "tool": "legacy-tool",
            "ask_first": False,
            "state": "unavailable",
            "verified_at": "2026-12-22",
            "reason": "Removed with no successor.",
        })
        (self.local / "targets.json").write_text(json.dumps(bad_free, ensure_ascii=False), encoding="utf-8")
        rc_w, _, err_w = self.run_cli("render-entries", "--write")
        self.assertEqual(rc_w, 0, err_w)

        expected = "已下线，禁止静默替换：无替代项，先告诉用户它已下线，不要自己换。"
        code_a, out_a, _ = self.run_cli("ask", "legacy-tool")
        self.assertEqual(code_a, 0)
        self.assertIn(expected, out_a)

        code_r, out_r, err_r = self.run_cli("resolve", "legacy-tool", "--json")
        self.assertEqual(code_r, 1)
        self.assertEqual(json.loads(out_r)["notice"], expected)
        self.assertIn(expected, err_r)

        entries_text = (self.local / "entries.md").read_text(encoding="utf-8")
        self.assertIn(expected, entries_text)

    def test_codex_default_model_in_ask_resolve_and_drift(self):
        data = json.loads((self.local / "targets.json").read_text(encoding="utf-8"))
        for target in data["targets"]:
            if target["id"] == "codex":
                target["invoke"] = "codex -m gpt-6-luna -c model_reasoning_effort='\"max\"'；codex exec -m gpt-6-luna -c model_reasoning_effort='\"max\"' -；codex-off exec resume <id> -"
                target["notes"] = "用户未点名时默认用 -m gpt-6-luna、effort max，切勿编造模型名。"
        (self.local / "targets.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        rc_w, _, err_w = self.run_cli("render-entries", "--write")
        self.assertEqual(rc_w, 0, err_w)
        proc = self.run_drift()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        code_a, out_a, _ = self.run_cli("ask", "codex")
        self.assertEqual(code_a, 0)
        self.assertIn("-m gpt-6-luna", out_a)
        self.assertIn("max", out_a)

    def test_families_disambiguation_in_ask_and_resolve(self):
        code_a, out_a, _ = self.run_cli("ask", "gemini")
        self.assertEqual(code_a, 0)
        self.assertIn("有多个候选，请按场景选择", out_a)
        self.assertIn("gemini4-carbon", out_a)
        self.assertIn("ag/gemini-helium", out_a)

        code_r, out_r, err_r = self.run_cli("resolve", "gemini", "--json")
        self.assertEqual(code_r, 1)
        data = json.loads(out_r)
        self.assertEqual(data["status"], "ambiguous")
        self.assertEqual(data["family"], "gemini")
        self.assertEqual(data["matches"], ["gemini4-carbon", "ag/gemini-helium"])
        self.assertEqual(len(data["candidates"]), 2)
        self.assertIn("gemini", err_r)

    def test_fuzzy_suggestions_glob_and_punctuation_on_miss(self):
        code, _, err = self.run_cli("ask", "yf/*")
        self.assertEqual(code, 1)
        self.assertIn("未精确登记", err)
        self.assertIn("yf/deepseek-flash", err)
        self.assertIn("yf/glm-flash", err)

        code_r, out_r, _ = self.run_cli("resolve", "carbn", "--json")
        self.assertEqual(code_r, 1)
        data = json.loads(out_r)
        self.assertEqual(data["status"], "not_found")
        self.assertTrue(any(s["id"] == "gemini4-carbon" for s in data["suggestions"]))

        code_p, _, err_p = self.run_cli("ask", "a，b")
        self.assertEqual(code_p, 1)
        self.assertIn("未精确登记：a，b", err_p)

    def test_render_entries_cli_and_offline_drift_checks(self):
        proc = self.run_drift()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])

        # Hand-editing entries.md fails entries_sync
        entries_file = self.local / "entries.md"
        entries_file.write_text(entries_file.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
        proc_sync = self.run_drift()
        self.assertEqual(proc_sync.returncode, 1)
        self.assertIn("entries_sync", {i["check"] for i in json.loads(proc_sync.stdout)["issues"]})

        # render-entries --write restores byte-equality
        rc, _, err = self.run_cli("render-entries", "--write")
        self.assertEqual(rc, 0, err)
        self.assertTrue(entries_file.read_text(encoding="utf-8").startswith("<!-- GENERATED FROM local/targets.json"))
        self.assertEqual(self.run_drift().returncode, 0)

        # Inject failures across families_integrity, codex_explicit_model, route_state_consistency, ua_checks_sync
        bad = json.loads((self.local / "targets.json").read_text(encoding="utf-8"))
        bad["families"]["badfam"] = {"aliases": ["carbon"], "candidates": ["missing-target"]}
        bad["targets"].append({
            "id": "bad-codex",
            "aliases": ["bad-codex"],
            "kind": "harness",
            "api_id": "host-managed",
            "client": "codex",
            "invoke": "codex exec --skip-git-repo-check -",
            "ask_first": False,
            "state": "available",
        })
        bad["targets"].append({
            "id": "bad-route",
            "aliases": ["bad-route"],
            "kind": "cpa-v1",
            "api_id": "cpa-down",
            "model": "x/y",
            "ask_first": False,
            "state": "available",
        })
        bad["policy"]["ua_checks"][0]["allowed_prefixes"] = ["ag/gemini-4-hydrogen", "ag/does-not-exist"]
        (self.local / "targets.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        rc_w, _, err_w = self.run_cli("render-entries", "--write")
        self.assertEqual(rc_w, 0, err_w)
        proc_bad = self.run_drift()
        self.assertEqual(proc_bad.returncode, 1)
        checks = {i["check"] for i in json.loads(proc_bad.stdout)["issues"]}
        self.assertTrue(
            {"families_integrity", "codex_explicit_model", "route_state_consistency", "ua_checks_sync"}.issubset(checks),
            checks,
        )


    def test_rendered_entries_compat_with_legacy_030_matching_entries(self):
        entries_text = (self.local / "entries.md").read_text(encoding="utf-8")
        headers = [line for line in entries_text.splitlines() if line.startswith("| ") and ("| ID |" in line or "| 候选列表 |" in line)]
        self.assertEqual(len(headers), 3, headers)
        for header in headers:
            self.assertTrue(header.startswith("| 说法 |"), header)
        # Every target id/alias and family key/alias resolves cleanly via legacy matching_entries()
        for target in self.targets_data["targets"]:
            for key in [target["id"], *target["aliases"]]:
                hits = list(agents_query.matching_entries(entries_text, agents_query.normalize(key)))
                self.assertEqual(len(hits), 1, f"{key}: {hits}")
        for fkey, fobj in self.targets_data["families"].items():
            for key in [fkey, *fobj["aliases"]]:
                hits = list(agents_query.matching_entries(entries_text, agents_query.normalize(key)))
                self.assertEqual(len(hits), 1, f"{key}: {hits}")
        vela_hits = list(agents_query.matching_entries(entries_text, "vela"))
        self.assertIn("【已下线/不可用】", vela_hits[0][2]["状态"])

    def test_mcp_agents_ask_uses_local_targets(self):
        mcp_mod = _load("agents_mcp_al3", HERE / "agents-mcp.py")
        with mock.patch.dict(os.environ, {"AGENTS_LOCAL_ROOT": str(self.local)}, clear=False):
            res_ok = mcp_mod.call_tool({"name": "agents_ask", "arguments": {"name": "gemini"}})
            self.assertFalse(res_ok["result"].get("isError", False))
            self.assertIn("有多个候选", res_ok["result"]["content"][0]["text"])
            res_miss = mcp_mod.call_tool({"name": "agents_ask", "arguments": {"name": "carbn"}})
            self.assertTrue(res_miss["result"]["isError"])
            self.assertIn("gemini4-carbon", res_miss["result"]["content"][0]["text"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
