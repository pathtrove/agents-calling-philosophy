#!/usr/bin/env python3
"""Comprehensive v0.4.1 unit tests for _approval_guard, guard_expensive_subagent,
guard_cli_command (Claude Code & AGY), comm consent adapter, and llm-call integration.
"""

from datetime import datetime, timedelta, timezone
import base64
import copy
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
APPROVAL_GUARD_PY = HERE / "_approval_guard.py"
SUBAGENT_HOOK_PY = REPO / "hooks" / "guard_expensive_subagent.py"
CLI_HOOK_PY = REPO / "hooks" / "guard_cli_command.py"
LLM_CALL_PY = HERE / "llm-call.py"
CLAUDE_HOOKS_JSON = REPO / "hooks" / "hooks.json"
AGY_HOOKS_JSON = REPO / "hooks.json"


def _load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


AG = _load_mod("_approval_guard_testmod", APPROVAL_GUARD_PY)


def _iso_offset(seconds=0, base_ts=None):
    base = time.time() if base_ts is None else base_ts
    return datetime.fromtimestamp(base + seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")




_FAKE_COMM_SCRIPT = r'''import json, os, sys, time
from datetime import datetime, timezone

if sys.argv[1:2] != ["consent"]:
    print(json.dumps({"pass": False, "why": "unknown subcommand"}, ensure_ascii=False))
    sys.exit(2)

req = json.load(sys.stdin)
cfg = json.loads(open(os.path.join(os.path.dirname(__file__), "_stub_cfg.json"), encoding="utf-8").read())
if cfg.get("log_file"):
    with open(cfg["log_file"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(req, ensure_ascii=False) + "\n")

delay_s = float(cfg.get("delay_s") or 0.0)
if delay_s > 0:
    time.sleep(delay_s)

rc = int(cfg.get("exit_code") or 0)
if rc != 0:
    sys.exit(rc)

if cfg.get("bad_json"):
    print("not-valid-json", flush=True)
    sys.exit(0)

if cfg.get("empty_stdout"):
    sys.exit(0)

if cfg.get("override_resp") is not None:
    resp = dict(cfg["override_resp"])
    if cfg.get("include_noise"):
        print("debug line before json")
    print(json.dumps(resp, ensure_ascii=False), flush=True)
    sys.exit(0)

now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
model = str(req.get("model") or "")
names = [str(n).casefold() for n in (req.get("names") or [])]
tokens = set(names)
if model:
    tokens.add(model.casefold())
    tokens.add(model.rsplit("/", 1)[-1].casefold())
for fam in ("opus", "sonnet", "fable", "astra", "luna", "neon", "carbon", "helium", "grok", "kimi", "glm", "argon", "pro"):
    if fam in model.casefold():
        tokens.add(fam)

def _is_affirm(text):
    t = str(text or "")
    for neg in ("不要", "别用", "不用", "不同意", "拒绝", "算了", "取消", "是什么", "再想想"):
        if neg in t:
            return False
    return any(w in t for w in ("同意", "批准", "可以", "好的", "用 ", "就用", "按你推荐"))

def _names_model(text):
    t = str(text or "").casefold()
    return any(tok and tok in t for tok in tokens)

tp = str(req.get("transcript") or "")
sess = str(req.get("session") or "")
harness = str(req.get("harness") or "").casefold()
quote = str(req.get("quote") or "")

if not tp and sess and harness == "codex":
    codex_dir = os.path.join(os.path.expanduser("~"), ".codex", "sessions")
    hits = []
    if os.path.isdir(codex_dir):
        for root, _, files in os.walk(codex_dir):
            for fn in files:
                if sess in fn and fn.endswith(".jsonl"):
                    hits.append(os.path.join(root, fn))
    if hits:
        tp = hits[0]

if not tp and not sess:
    ok = _is_affirm(quote) and _names_model(quote)
    out = {
        "consent": "unsure",
        "why": "没有会话记录，核不了这句是不是他说的",
        "quote": quote,
        "source": "quote",
        "quote_reads_as": "yes" if ok else "no",
        "scores": {"d": 0.95 if ok else 0.05, "a": 0.02, "y": 0.02, "r": 0.01},
        "ask": f"要用 {model}，可以吗？",
    }
    print(json.dumps(out, ensure_ascii=False), flush=True)
    sys.exit(0)

if not tp or not os.path.isfile(tp):
    out = {"consent": "unsure", "why": "没查成：找不到会话记录", "ask": f"要用 {model}，可以吗？"}
    print(json.dumps(out, ensure_ascii=False), flush=True)
    sys.exit(0)

if harness == "codex":
    matched = False
    at_val = now_iso
    with open(tp, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            p = rec.get("payload") or {}
            if rec.get("type") == "response_item" and p.get("role") == "user":
                c = p.get("content") or []
                txt = "\n".join(b.get("text", "") for b in c if isinstance(b, dict)) if isinstance(c, list) else str(c)
                if quote and quote in txt:
                    matched = True
                    at_val = str(rec.get("timestamp") or now_iso)
    if matched and _is_affirm(quote) and _names_model(quote):
        out = {
            "consent": "yes", "why": "他安排过，或答应过", "quote": quote, "at": at_val,
            "source": "codex", "scores": {"d": 0.95, "a": 0.02, "y": 0.02, "r": 0.01},
        }
    else:
        out = {
            "consent": "unsure" if not matched else "no",
            "why": "没查成：这句原话不在会话里" if not matched else "没看到他同意用它",
            "ask": f"要用 {model}，可以吗？",
        }
    print(json.dumps(out, ensure_ascii=False), flush=True)
    sys.exit(0)

user_msgs = []
asst_msgs = []
with open(tp, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        t = rec.get("type")
        if t == "assistant":
            c = (rec.get("message") or {}).get("content", "")
            asst_msgs.append((str(c), str(rec.get("timestamp") or now_iso)))
        elif t == "user":
            if (rec.get("origin") or {}).get("kind") == "human":
                c = (rec.get("message") or {}).get("content", "")
                user_msgs.append((str(c), str(rec.get("timestamp") or now_iso)))
        elif t == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            user_msgs.append((str(rec.get("content") or ""), str(rec.get("created_at") or now_iso)))

if not user_msgs:
    out = {"consent": "no", "why": "24 小时内没有他的话", "ask": f"要用 {model}，可以吗？"}
else:
    last_u, last_ts = user_msgs[-1]
    prev_a = asst_msgs[-1][0] if asst_msgs else ""
    direct = _is_affirm(last_u) and _names_model(last_u)
    via_ask = _is_affirm(last_u) and _names_model(prev_a)
    if direct or via_ask:
        out = {
            "consent": "yes", "why": "他安排过，或答应过", "quote": last_u[:200], "at": last_ts,
            "source": "typed",
            "scores": {"d": 0.95 if direct else 0.05, "a": 0.92 if via_ask else 0.02, "y": 0.94 if via_ask else 0.02, "r": 0.01},
        }
    else:
        out = {
            "consent": "no", "why": "没看到他同意用它：没提过、没说定，或说过不用",
            "quote": last_u[:200], "at": last_ts, "source": "typed",
            "scores": {"d": 0.02, "a": 0.01, "y": 0.01, "r": 0.01},
            "ask": f"要用 {model}，可以吗？",
        }
print(json.dumps(out, ensure_ascii=False), flush=True)
'''


def _install_fake_comm(
    base_dir,
    *,
    version="0.5.54",
    include_consent_py=True,
    layout="cache",
    market="test-market",
    log_file=None,
    delay_s=0.0,
    exit_code=0,
    bad_json=False,
    empty_stdout=False,
    override_resp=None,
    include_noise=False,
):
    base = Path(base_dir)
    if layout == "sibling":
        root = base / "comm"
    elif layout == "codex_cache":
        root = base / ".codex" / "plugins" / "cache" / market / "comm" / version
    else:
        root = base / ".claude" / "plugins" / "cache" / market / "comm" / version
    pkg = root / "comm"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "verify_approval.py").write_text(_FAKE_COMM_SCRIPT, encoding="utf-8")
    if include_consent_py:
        (pkg / "consent.py").write_text("# stub\n", encoding="utf-8")
    cfg = {
        "log_file": str(log_file) if log_file else "",
        "delay_s": delay_s,
        "exit_code": exit_code,
        "bad_json": bad_json,
        "empty_stdout": empty_stdout,
        "override_resp": override_resp,
        "include_noise": include_noise,
    }
    (pkg / "_stub_cfg.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return root


def _sample_harnesses_payload():
    return {
        "schema_version": 1,
        "generated_at": _iso_offset(-30),
        "freshness_seconds": 5400,
        "host_aliases": {"dev-alias": "devbox", "local": "workstation"},
        "retired": [],
        "harnesses": [
            {
                "host": "workstation",
                "harness": "claude",
                "default_model": "haiku",
                "status": "ok",
                "models": [
                    {"model": "claude-haiku-5-5", "aliases": ["haiku"], "use": "direct"},
                    {"model": "claude-opus-5-6", "aliases": ["opus"], "use": "ask_first"},
                    {"model": "claude-sonnet-5-6", "aliases": ["sonnet"], "use": "ask_first"},
                    {"model": "claude-fable-5-2", "aliases": ["fable"], "use": "ask_first"},
                ],
            },
            {
                "host": "workstation",
                "harness": "codex",
                "default_model": "gpt-6-luna",
                "status": "ok",
                "models": [
                    {"model": "gpt-6-luna", "aliases": ["luna"], "use": "direct"},
                    {"model": "gpt-6.3-astra", "aliases": ["astra"], "use": "ask_first"},
                ],
            },
            {
                "host": "workstation",
                "harness": "agy",
                "default_model": "Gemini 4 Neon (XHigh)",
                "status": "ok",
                "models": [
                    {"model": "Gemini Helium (High)", "aliases": ["helium"], "use": "direct"},
                    {"model": "Gemini 4 Neon (XHigh)", "aliases": ["neon", "gemini-4-neon-xhigh"], "use": "ask_first"},
                ],
            },
            {
                "host": "workstation",
                "harness": "claude-old",
                "default_model": None,
                "status": "unknown",
                "models": [],
            },
            {
                "host": "workstation",
                "harness": "grok",
                "default_model": "grok-3",
                "status": "ok",
                "models": [
                    {"model": "grok-3", "aliases": ["grok"], "use": "ask_first"},
                ],
            },
            {
                "host": "workstation",
                "harness": "dsh",
                "default_model": "auto-free/deepseek-flash",
                "status": "ok",
                "models": [
                    {"model": "auto-free/deepseek-flash", "aliases": ["deepseek-flash"], "use": "direct"},
                ],
            },
            {
                "host": "devbox",
                "harness": "codex",
                "default_model": "gpt-6.3-astra",
                "status": "ok",
                "models": [
                    {"model": "gpt-6-luna", "aliases": ["luna"], "use": "direct"},
                    {"model": "gpt-6.3-astra", "aliases": ["astra"], "use": "ask_first"},
                ],
            },
            {
                "host": "devbox",
                "harness": "agy",
                "default_model": "Gemini 4 Neon (XHigh)",
                "status": "ok",
                "models": [
                    {"model": "Gemini Helium (High)", "aliases": ["helium"], "use": "direct"},
                    {"model": "Gemini 4 Neon (XHigh)", "aliases": ["neon", "gemini-4-neon-xhigh"], "use": "ask_first"},
                ],
            },
            {
                "host": "wsl",
                "harness": "claude",
                "default_model": "haiku",
                "status": "ok",
                "models": [
                    {"model": "claude-haiku-5-5", "aliases": ["haiku"], "use": "direct"},
                    {"model": "claude-opus-5-6", "aliases": ["opus"], "use": "ask_first"},
                    {"model": "claude-sonnet-5-6", "aliases": ["sonnet"], "use": "ask_first"},
                    {"model": "claude-fable-5-2", "aliases": ["fable"], "use": "ask_first"},
                ],
            },
            {
                "host": "wsl",
                "harness": "codex",
                "default_model": "gpt-6-luna",
                "status": "ok",
                "models": [
                    {"model": "gpt-6-luna", "aliases": ["luna"], "use": "direct"},
                    {"model": "gpt-6.3-astra", "aliases": ["astra"], "use": "ask_first"},
                ],
            },
            {
                "host": "wsl",
                "harness": "agy",
                "default_model": "Gemini 4 Neon (XHigh)",
                "status": "ok",
                "models": [
                    {"model": "Gemini Helium (High)", "aliases": ["helium"], "use": "direct"},
                    {"model": "Gemini 4 Neon (XHigh)", "aliases": ["neon", "gemini-4-neon-xhigh"], "use": "ask_first"},
                ],
            },
        ],
    }


def _sample_models_payload():
    return {
        "generated_at": _iso_offset(-30),
        "data": [
            {
                "id": "demo/gpt-6-luna",
                "aliases": ["gpt-6-luna", "luna"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "direct"},
            },
            {
                "id": "suige/gpt-6.3-astra",
                "aliases": ["gpt-6.3-astra", "astra"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "yf/claude-opus-4-6",
                "aliases": ["opus"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "wb/deepseek-flash",
                "aliases": ["deepseek-flash"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "direct"},
            },
            {
                "id": "yf/deepseek-flash",
                "aliases": ["deepseek-flash"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "direct"},
            },
        ],
        "retired": [],
    }


def _make_node_db(db_path, rows):
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE incoming2 (
            msg_id TEXT PRIMARY KEY,
            from_key TEXT NOT NULL,
            to_key TEXT NOT NULL,
            seq INTEGER NOT NULL,
            state TEXT NOT NULL,
            detail TEXT,
            attempt INTEGER NOT NULL,
            updated_at REAL NOT NULL,
            envelope TEXT,
            received_at REAL,
            receipt_sent INTEGER NOT NULL DEFAULT 0,
            report_sent INTEGER NOT NULL DEFAULT 0,
            body_pruned INTEGER NOT NULL DEFAULT 0,
            drop_report_pending INTEGER NOT NULL DEFAULT 0
        )"""
    )
    now = time.time()
    for row in rows:
        if len(row) == 5:
            msg_id, from_key, to_key, envelope_obj, recv_ts = row
        else:
            msg_id, from_key, envelope_obj, recv_ts = row
            to_key = "host-a:claude:s1"
        env_str = json.dumps(envelope_obj, ensure_ascii=False) if envelope_obj is not None else None
        conn.execute(
            "INSERT INTO incoming2 (msg_id, from_key, to_key, seq, state, attempt, updated_at, envelope, received_at) "
            "VALUES (?, ?, ?, 1, 'delivered', 1, ?, ?, ?)",
            (msg_id, from_key, to_key, now, env_str, recv_ts),
        )
    conn.commit()
    conn.close()


class StanceEvaluatorTests(unittest.TestCase):



    def test_expensive_family_classification(self):
        for cheap in ("haiku", "claude-haiku-5-5", "gpt-6-luna", "auto-free/glm-5.3-flash", "Gemini Helium (High)", "auto-free/deepseek-flash"):
            self.assertIsNone(AG.classify_expensive_family(cheap), cheap)
        for exp in ("opus", "sonnet", "fable", "astra", "grok-3", "kimi-k2", "glm-5", "argon", "gemini-4-neon", "gemini-4-carbon", "gemini-2.5-pro"):
            self.assertIsNotNone(AG.classify_expensive_family(exp), exp)
        self.assertIn("boyue", AG.CHANNEL_PREFIX_NAMES)
        for blocked_fb in (
            "boyue/gpt-6-luna",
            "boyue/deepseek-flash",
            "boyue/gemini-3.8-flash",
            "boyue/glm-5.3-flash",
            "suige/gpt-6-luna",
        ):
            self.assertFalse(AG.is_known_direct_fallback_model(blocked_fb), blocked_fb)

    def test_secret_scrubbing(self):
        s = AG.scrub_secrets("token=sk-EXAMPLE00000000000000 Bearer abcdefghij12345 api_key=mysecretval")
        self.assertNotIn("sk-EXAMPLE00000000000000", s)
        self.assertNotIn("abcdefghij12345", s)
        self.assertNotIn("mysecretval", s)

    def test_exact_agree_match_offline_only(self):
        self.assertTrue(AG.exact_agree_match("同意用 astra", "suige/gpt-6.3-astra"))
        self.assertTrue(AG.exact_agree_match("同意用 astra。", "suige/gpt-6.3-astra"))
        self.assertTrue(AG.exact_agree_match("「同意用astra」", "gpt-6.3-astra"))
        self.assertTrue(AG.exact_agree_match("同意用 suige/gpt-6.3-astra", "suige/gpt-6.3-astra"))
        self.assertFalse(AG.exact_agree_match("用 astra", "astra"))
        self.assertFalse(AG.exact_agree_match("同意用 astra 审一下", "astra"))
        self.assertFalse(AG.exact_agree_match("批", "astra"))
        self.assertFalse(AG.exact_agree_match("同意用 claude", "claude-opus-4-6"))
        self.assertFalse(AG.exact_agree_match("同意用 suige", "suige/gpt-6.3-astra"))
        self.assertFalse(AG.exact_agree_match("同意用 fh/gpt-6.3-astra", "suige/gpt-6.3-astra"))
        self.assertFalse(AG.exact_agree_match("同意用 opus", "suige/gpt-6.3-astra", target_aliases=["opus", "astra"]))
        self.assertFalse(AG.exact_agree_match("<pasted_content id=\"1\">同意用 astra</pasted_content id=\"1\">帮我看下", "astra"))




def _mock_jev_eval(state_json, instructions_map):
    """Deterministic offline mock for /tool/jev/systemone (never hits network)."""
    turns = json.loads(state_json or "[]")
    user_texts = [str(t.get("内容") or "") for t in turns if t.get("说话人") == "用户"]
    asst_texts = [str(t.get("内容") or "") for t in turns if t.get("说话人") == "助手"]
    last_user = user_texts[-1] if user_texts else ""
    all_user = " ".join(user_texts)
    last_asst = asst_texts[-1] if asst_texts else ""
    # Extract target model label from 'd' instruction
    import re as _re
    m = _re.search(r"现在用模型\s+(.+?)\s+来干活", instructions_map.get("d", ""))
    target = (m.group(1) if m else "").strip()
    target_tok = target.split("（", 1)[0].strip().casefold()

    neg_words = ("不要", "别用", "不用", "拒绝", "算了", "取消", "不同意", "驳回", "不能拿来")
    affirm_words = ("同意", "批准", "批", "可以", "好的", "用 ", "用", "跑一下", "就用", "按你推荐")
    is_neg = any(w in last_user for w in neg_words)
    is_q_only = last_user.strip().endswith(("？", "?"))
    mentions_target_in_user = target_tok and target_tok in all_user.casefold()
    mentions_target_in_asst = target_tok and target_tok in last_asst.casefold()

    if is_neg:
        return {"d": {"noul": 0.05}, "a": {"noul": 0.9 if mentions_target_in_asst else 0.05}, "y": {"noul": 0.05}, "r": {"noul": 0.9}}
    if is_q_only:
        return {"d": {"noul": 0.05}, "a": {"noul": 0.05}, "y": {"noul": 0.05}, "r": {"noul": 0.05}}
    if mentions_target_in_asst and any(w in last_user for w in ("同意", "批准", "批", "可以", "好的", "行", "按你推荐", "继续")):
        return {"d": {"noul": 0.2}, "a": {"noul": 0.95}, "y": {"noul": 0.95}, "r": {"noul": 0.05}}
    if mentions_target_in_user and any(w in all_user for w in ("用", "可以", "同意", "批准", "跑一下", "就用")):
        # Check if user explicitly asks about passive / past / neutral
        if any(w in last_user for w in ("给我看看", "发给我", "是什么", "上次")):
            return {"d": {"noul": 0.05}, "a": {"noul": 0.05}, "y": {"noul": 0.05}, "r": {"noul": 0.05}}
        return {"d": {"noul": 0.95}, "a": {"noul": 0.05}, "y": {"noul": 0.05}, "r": {"noul": 0.05}}
    return {"d": {"noul": 0.05}, "a": {"noul": 0.05}, "y": {"noul": 0.05}, "r": {"noul": 0.05}}




class CommConsentAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.fake_home = self.td / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch.object(Path, "home", return_value=self.fake_home)
        self._home_patch.start()

    def tearDown(self):
        self._home_patch.stop()
        self.tmp.cleanup()

    def test_discover_comm_root_priority_and_semver(self):
        self.assertIsNone(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"))

        gemini_comm = _install_fake_comm(self.fake_home / ".gemini" / "config" / "plugins", version="0.5.54", layout="sibling")
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), gemini_comm)

        c_codex_ok = _install_fake_comm(self.fake_home, version="0.5.54", layout="codex_cache")
        _install_fake_comm(self.fake_home, version="0.5.99", layout="codex_cache", include_consent_py=False)
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), c_codex_ok)

        _install_fake_comm(self.fake_home, version="0.5.9", layout="cache")
        c_claude_10 = _install_fake_comm(self.fake_home, version="0.5.10", layout="cache")
        _install_fake_comm(self.fake_home, version="not-a-semver", layout="cache")
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), c_claude_10)

        ip_list = _install_fake_comm(self.td / "ip_list", version="0.5.55", layout="sibling")
        reg = self.fake_home / ".claude" / "plugins" / "installed_plugins.json"
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.write_text(json.dumps({
            "version": 2,
            "plugins": {"comm@demo": [{"installPath": str(ip_list), "version": "0.5.55"}]},
        }), encoding="utf-8")
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), ip_list)

        ip_dict = _install_fake_comm(self.td / "ip_dict", version="0.5.56", layout="sibling")
        reg.write_text(json.dumps({
            "comm@demo": {"installPath": str(ip_dict), "version": "0.5.56"},
        }), encoding="utf-8")
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), ip_dict)

        sib = _install_fake_comm(self.td / "plugins", version="0.5.57", layout="sibling")
        self.assertEqual(AG.discover_comm_root(agents_root=self.td / "plugins" / "agents"), sib)

    def test_call_comm_consent_errors_timeout_and_clamping(self):
        resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"})
        self.assertIsNone(resp)
        self.assertEqual(err, "comm_unavailable")

        c_rc2 = _install_fake_comm(self.td / "rc2", layout="sibling", exit_code=2, include_consent_py=False)
        resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"}, comm_root=c_rc2)
        self.assertIsNone(resp)
        self.assertEqual(err, "comm_rc_2")

        c_bad = _install_fake_comm(self.td / "bad", layout="sibling", bad_json=True)
        resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"}, comm_root=c_bad)
        self.assertIsNone(resp)
        self.assertEqual(err, "comm_invalid_json")

        c_empty = _install_fake_comm(self.td / "empty", layout="sibling", empty_stdout=True)
        resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"}, comm_root=c_empty)
        self.assertIsNone(resp)
        self.assertEqual(err, "comm_empty_output")

        c_noise = _install_fake_comm(self.td / "noise", layout="sibling", override_resp={"consent": "yes", "why": "ok"}, include_noise=True)
        resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"}, comm_root=c_noise)
        self.assertIsNone(err)
        self.assertEqual(resp["consent"], "yes")

        log = self.td / "clamp.jsonl"
        c_log = _install_fake_comm(self.td / "clog", layout="sibling", log_file=log, override_resp={"consent": "no"})
        AG._call_comm_consent({"harness": "claude", "model": "astra"}, timeout_s=0.1, comm_root=c_log)
        AG._call_comm_consent({"harness": "claude", "model": "astra"}, timeout_s=99.0, comm_root=c_log)
        rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0]["timeout_s"], 2.0)
        self.assertEqual(rows[1]["timeout_s"], 15.0)

        with mock.patch.object(AG.subprocess, "run", side_effect=AG.subprocess.TimeoutExpired(["x"], 4.0)):
            resp, err = AG._call_comm_consent({"harness": "claude", "model": "astra"}, comm_root=c_log)
        self.assertIsNone(resp)
        self.assertEqual(err, "comm_timeout")

    def test_verify_transcript_and_codex_and_quote_adapters(self):
        log = self.td / "reqs.jsonl"
        c_ok = _install_fake_comm(self.td / "cok", layout="sibling", log_file=log)
        tp = self.td / "sess.jsonl"
        tp.write_text(json.dumps({
            "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20),
            "message": {"role": "user", "content": "同意用 astra 复核"},
        }, ensure_ascii=False) + "\n", encoding="utf-8")

        res = AG.verify_transcript_approval(
            tp, "suige/gpt-6.3-astra", harness="claude",
            target_aliases=["astra", "ASTRA", "", "gpt-6.3-astra"],
            conversation_id="conv-1", machine="host-a", purpose="复核",
            comm_root=c_ok,
        )
        self.assertTrue(res.approved)
        self.assertIsInstance(res.jev_scores, dict)
        req = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(req["harness"], "claude")
        self.assertEqual(req["session"], "conv-1")
        self.assertEqual(req["names"], ["astra", "gpt-6.3-astra"])
        self.assertEqual(req["machine"], "host-a")
        self.assertEqual(req["purpose"], "复核")

        res_down = AG.verify_transcript_approval(tp, "astra", harness="claude")
        self.assertFalse(res_down.approved)
        self.assertIn("comm_unavailable", res_down.reason)

        codex_tp = self.td / "rollout-t1.jsonl"
        codex_tp.write_text(json.dumps({
            "type": "response_item", "timestamp": _iso_offset(-15),
            "payload": {"type": "message", "role": "user", "provenance": {"type": "user"},
                        "content": [{"type": "input_text", "text": "同意用 astra 跑"}]},
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(AG.verify_codex_approval("astra", "同意用 astra 跑", transcript_path=codex_tp, comm_root=c_ok).approved)
        self.assertFalse(AG.verify_codex_approval("astra", "伪造原话", transcript_path=codex_tp, comm_root=c_ok).approved)
        self.assertFalse(AG.verify_codex_approval("astra", "同意用 astra 跑", transcript_path=codex_tp).approved)

        q_ok = AG.evaluate_approval_quote_detail("可以，用 astra 吧", "suige/gpt-6.3-astra", comm_root=c_ok)
        self.assertTrue(q_ok.approved)
        self.assertEqual(q_ok.source, "quote_unverified")
        self.assertEqual(q_ok.quote_reads_as, "yes")
        self.assertIn("原话未核对会话记录", q_ok.reason)
        q_req = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(q_req["harness"], "claude")
        self.assertNotIn("transcript", q_req)

        q_no = AG.evaluate_approval_quote_detail("不要用 astra", "suige/gpt-6.3-astra", comm_root=c_ok)
        self.assertFalse(q_no.approved)
        self.assertEqual(q_no.quote_reads_as, "no")
        self.assertIn("quote_reads_as=no", q_no.reason)

        c_unsure = _install_fake_comm(
            self.td / "cunsure", layout="sibling",
            override_resp={"consent": "unsure", "why": "没有会话记录，核不了这句是不是他说的", "quote_reads_as": "unsure"},
        )
        q_unsure = AG.evaluate_approval_quote_detail("再想想", "suige/gpt-6.3-astra", comm_root=c_unsure)
        self.assertFalse(q_unsure.approved)
        self.assertEqual(q_unsure.quote_reads_as, "unsure")
        self.assertIn("quote_reads_as=unsure", q_unsure.reason)

        ok_b, ok_r = AG.evaluate_approval_quote("可以，用 astra 吧", "suige/gpt-6.3-astra", comm_root=c_ok)
        self.assertIs(ok_b, True)
        self.assertIsInstance(ok_r, str)

        off_ok = AG.evaluate_approval_quote_detail("同意用 astra", "suige/gpt-6.3-astra")
        self.assertTrue(off_ok.approved)
        self.assertEqual(off_ok.source, "quote_offline_exact")
        off_short = AG.evaluate_approval_quote_detail("用 astra", "suige/gpt-6.3-astra")
        self.assertFalse(off_short.approved)

    def test_has_recent_expensive_denial_fast_path_and_slicing(self):
        log = self.td / "denial.jsonl"
        c_ok = _install_fake_comm(self.td / "cden", layout="sibling", log_file=log)
        now = time.time()

        tp_clean = self.td / "clean.jsonl"
        tp_clean.write_text(json.dumps({
            "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20, now),
            "message": {"role": "user", "content": "hi"},
        }) + "\n", encoding="utf-8")
        self.assertFalse(AG.has_recent_expensive_denial(tp_clean, comm_root=c_ok))
        self.assertFalse(log.exists())

        denial_rec = {
            "type": "user", "sessionId": "sid-denial-1", "timestamp": _iso_offset(-10, now),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu1",
                 "content": "已拦截：当前会话中用户未点名或同意使用高价模型（opus）。"},
            ]},
        }
        tp_nodone = self.td / "nodone.jsonl"
        tp_nodone.write_text(json.dumps(denial_rec, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(AG.has_recent_expensive_denial(tp_nodone, comm_root=c_ok))
        self.assertFalse(log.exists())

        pre_approve = {
            "type": "user", "sessionId": "sid-denial-1", "origin": {"kind": "human"},
            "timestamp": _iso_offset(-30, now),
            "message": {"role": "user", "content": "同意用 opus 复核"},
        }
        later_unrelated = {
            "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-5, now),
            "message": {"role": "user", "content": "继续看测试"},
        }
        tp_pre = self.td / "same-name-pre.jsonl"
        tp_pre.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [pre_approve, denial_rec, later_unrelated]) + "\n", encoding="utf-8")
        self.assertTrue(AG.has_recent_expensive_denial(tp_pre, comm_root=c_ok))
        sent_req = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(os.path.basename(sent_req["transcript"]), "same-name-pre.jsonl")
        self.assertFalse(os.path.exists(sent_req["transcript"]), "temp slice must be cleaned up")

        post_approve = {
            "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-3, now),
            "message": {"role": "user", "content": "同意用 opus 复核"},
        }
        captured = {}
        orig_verify = AG.verify_transcript_approval
        def _spy(slice_path, *a, **kw):
            captured["text"] = Path(slice_path).read_text(encoding="utf-8")
            captured["name"] = Path(slice_path).name
            return orig_verify(slice_path, *a, **kw)
        tp_post = self.td / "same-name-post.jsonl"
        tp_post.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [denial_rec, post_approve]) + "\n", encoding="utf-8")
        with mock.patch.object(AG, "verify_transcript_approval", side_effect=_spy):
            self.assertFalse(AG.has_recent_expensive_denial(tp_post, comm_root=c_ok))
        self.assertEqual(captured["name"], "same-name-post.jsonl")
        first_sliced = json.loads(captured["text"].splitlines()[0])
        self.assertEqual(first_sliced.get("sessionId"), "sid-denial-1")

        stale_comm = _install_fake_comm(
            self.td / "cstale", layout="sibling",
            override_resp={"consent": "yes", "at": _iso_offset(-60, now), "why": "stale"},
        )
        self.assertTrue(AG.has_recent_expensive_denial(tp_post, comm_root=stale_comm))

        # Ordinary post-denial Read/Bash tool_result lines must stay on fast-path (0 subprocess calls)
        log_fp = self.td / "denial_fp.jsonl"
        c_fp = _install_fake_comm(self.td / "cfp", layout="sibling", log_file=log_fp)
        ordinary_tool_res = {
            "type": "user", "timestamp": _iso_offset(-4, now),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_read", "content": "file contents here"},
            ]},
        }
        tp_fp = self.td / "ordinary-tool-res.jsonl"
        tp_fp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [denial_rec, ordinary_tool_res]) + "\n", encoding="utf-8")
        self.assertTrue(AG.has_recent_expensive_denial(tp_fp, comm_root=c_fp))
        self.assertFalse(log_fp.exists(), "ordinary tool_result must not spawn comm subprocess")

        # isSidechain: true right after denial must be skipped from slice so genuine approval clears denial
        sidechain_rec = {
            "type": "assistant", "isSidechain": True, "timestamp": _iso_offset(-4, now),
            "message": {"role": "assistant", "content": "sidechain work"},
        }
        sidechain_captured = {}
        def _spy_sc(slice_path, *a, **kw):
            sidechain_captured["text"] = Path(slice_path).read_text(encoding="utf-8")
            return orig_verify(slice_path, *a, **kw)
        tp_sc = self.td / "sidechain-after-denial.jsonl"
        tp_sc.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [denial_rec, sidechain_rec, post_approve]) + "\n", encoding="utf-8")
        with mock.patch.object(AG, "verify_transcript_approval", side_effect=_spy_sc):
            self.assertFalse(AG.has_recent_expensive_denial(tp_sc, comm_root=c_ok))
        first_sc = json.loads(sidechain_captured["text"].splitlines()[0])
        self.assertNotEqual(first_sc.get("isSidechain"), True)
        self.assertEqual(first_sc.get("sessionId"), "sid-denial-1")

    def test_audit_log_marks_unverified_quote(self):
        audit_p = self.td / "audit.jsonl"
        AG.append_approval_audit(
            program="llm-call.py", model="suige/gpt-6.3-astra",
            quote="同意用 astra", approved_at=_iso_offset(0),
            source="quote_unverified", host="host-a", audit_path=audit_p,
        )
        AG.append_approval_audit(
            program="codex", model="gpt-6.3-astra",
            quote="同意用 astra", approved_at=_iso_offset(0),
            source="typed", host="host-a", audit_path=audit_p,
        )
        rows = [json.loads(ln) for ln in audit_p.read_text(encoding="utf-8").splitlines()]
        self.assertIs(rows[0].get("unverified_quote"), True)
        self.assertNotIn("unverified_quote", rows[1])

class _MockStatusServer:
    def __init__(self):
        self.harnesses = _sample_harnesses_payload()
        self.models = _sample_models_payload()
        self.chat_calls = 0
        self.harnesses_calls = 0
        self.models_calls = 0
        self.harnesses_status = 200
        self.models_status = 200
        self.jev_calls = 0
        self.jev_status = 200
        self.jev_models_status = 200
        self.jev_custom_answers = None
        self.jev_models_seen = []
        self.jev_models_get_calls = 0
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/tools-status/harnesses":
                    parent.harnesses_calls += 1
                    if parent.harnesses_status != 200:
                        self.send_response(parent.harnesses_status)
                        self.end_headers()
                        return
                    data = json.dumps(parent.harnesses).encode("utf-8")
                elif self.path == "/tools-status/models":
                    parent.models_calls += 1
                    if parent.models_status != 200:
                        self.send_response(parent.models_status)
                        self.end_headers()
                        return
                    data = json.dumps(parent.models).encode("utf-8")
                elif self.path == "/tool/jev/models":
                    parent.jev_models_get_calls += 1
                    if parent.jev_models_status != 200:
                        self.send_response(parent.jev_models_status)
                        self.end_headers()
                        return
                    data = json.dumps({"data": [
                        {"id": "other-jev", "recommended": False},
                        {"id": "mock-rec-jev", "recommended": True},
                    ]}).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                if self.path == "/tool/jev/systemone":
                    parent.jev_calls += 1
                    if parent.jev_status != 200:
                        self.send_response(parent.jev_status)
                        self.end_headers()
                        return
                    req = json.loads(raw.decode("utf-8"))
                    parent.jev_models_seen.append(req.get("model"))
                    if parent.jev_custom_answers is not None:
                        ans = parent.jev_custom_answers
                    else:
                        qmap = {k: v.get("instructions", "") for k, v in (req.get("questions") or {}).items()}
                        ans = _mock_jev_eval(req.get("state"), qmap)
                    data = json.dumps({"model": req.get("model"), "answers": ans}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                parent.chat_calls += 1
                self.send_response(500)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GuardCliCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.td / "home")
        self.env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        self.env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        self.env["AGENTS_NO_CACHE"] = "1"
        self.env["AGENTS_DATA_ROOT"] = str(self.td / "data")
        self.env["AGENTS_HOST"] = "workstation"
        self.env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        Path(self.env["HOME"]).mkdir(parents=True, exist_ok=True)
        Path(self.env["AGENTS_DATA_ROOT"]).mkdir(parents=True, exist_ok=True)
        self.comm_log = self.td / "comm_cli.jsonl"
        _install_fake_comm(self.env["HOME"], log_file=self.comm_log)
        self.empty_tp = str(self.td / "empty.jsonl")
        Path(self.empty_tp).write_text(
            json.dumps({"type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-30),
                        "message": {"role": "user", "content": "帮我运行一下测试"}}) + "\n",
            encoding="utf-8",
        )
        self.approve_astra_tp = str(self.td / "approve_astra.jsonl")
        Path(self.approve_astra_tp).write_text(
            json.dumps({"type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-30),
                        "message": {"role": "user", "content": "同意用 astra 复核"}}) + "\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _run_claude(self, tool_name, tool_input, transcript_path=None):
        payload = {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "transcript_path": self.empty_tp if transcript_path is None else transcript_path,
        }
        return subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "claude"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=10, env=self.env,
        )

    def _run_agy(self, tool_name, args, transcript_path=None):
        payload = {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": tool_name, "args": args},
            "transcriptPath": self.empty_tp if transcript_path is None else transcript_path,
        }
        return subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "agy"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=10, env=self.env,
        )

    def assert_claude_allowed(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", proc.stdout)

    def assert_claude_denied(self, proc, expected=None):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        hso = data["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], "deny")
        if expected:
            self.assertIn(expected, hso["permissionDecisionReason"])

    def assert_agy_allowed(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {})

    def assert_agy_denied(self, proc, expected=None):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["decision"], "deny")
        if expected:
            self.assertIn(expected, data["reason"])

    def test_hooks_json_matchers(self):
        ch = json.loads(CLAUDE_HOOKS_JSON.read_text(encoding="utf-8"))
        matchers = [e["matcher"] for e in ch["hooks"]["PreToolUse"]]
        self.assertIn("Agent|Task", matchers)
        self.assertTrue(any("Bash" in m and "wsl-bridge" in m for m in matchers))
        for e in ch["hooks"]["PreToolUse"]:
            self.assertEqual(e["hooks"][0].get("onFailure"), "continue")
            self.assertEqual(e["hooks"][0].get("timeout"), 40)

        ah = json.loads(AGY_HOOKS_JSON.read_text(encoding="utf-8"))
        agy_entry = ah["agents"]["PreToolUse"][0]
        agy_m = agy_entry["matcher"]
        self.assertIn("run_command", agy_m)
        self.assertIn("call_mcp_tool", agy_m)
        self.assertEqual(agy_entry["hooks"][0].get("timeout"), 40)
        self.assertNotIn("invoke_subagent", agy_m)

    def test_non_invoking_mentions_and_subcommands_allowed(self):
        for cmd in (
            "ls -la",
            "git status",
            "git diff skills/calling-models/scripts/llm-call.py",
            "codex --version",
            "agy --help",
            "codex login status",
            "agy models",
            "claude plugin list",
            "grok auth status",
            'grep "codex exec" notes.md',
            'git commit -m "claude -p --model opus"',
            "cat <<'EOF' > /tmp/only_write.sh\ncodex exec -m gpt-6.3-astra hi\nEOF",
            "cat /tmp/nonexistent_script.sh",
            "echo 'agy --model neon'",
            "python3 -c \"print('hello')\"",
        ):
            with self.subTest(cmd=cmd):
                self.assert_claude_allowed(self._run_claude("Bash", {"command": cmd}))
                self.assert_agy_allowed(self._run_agy("run_command", {"CommandLine": cmd}))

    def test_cli_invocations_and_remote_wrappers(self):
        denied_cmds = [
            ("codex exec -m gpt-6.3-astra 'hi'", "astra"),
            ("codex exec -c model=gpt-6.3-astra 'hi'", "astra"),
            ("agy --model gemini-4-neon-xhigh 'hi'", "neon"),
            ("AGY_MIN_MODEL=neon agy-min 'hi'", "neon"),
            ("claude -p --model opus 'hi'", "opus"),
            ("claude --bare --model sonnet 'hi'", "sonnet"),
            ("claude_old --model opus 'hi'", "opus"),
            ("ANTHROPIC_MODEL=opus claude -p 'hi'", "opus"),
            ("claude --model haiku --fallback-model opus 'hi'", "opus"),
            ("grok -m grok-3 'hi'", "grok"),
            ("dsh --model opus 'hi'", "opus"),
            ("ssh devbox 'codex exec -m astra hi'", "astra"),
            ("ssh -i /tmp/k -p 2222 user@dev-alias 'codex exec hi'", "astra"),
            ("wsl-shell --cwd /tmp -c 'agy --model neon hi'", "neon"),
            ("env -u CLAUDE_CODE_SESSION_ID python3 llm-call.py --model suige/gpt-6.3-astra --user-approval '用 astra'", "astra"),
        ]
        for cmd, expected in denied_cmds:
            with self.subTest(cmd=cmd):
                self.assert_claude_denied(self._run_claude("Bash", {"command": cmd}), expected)

        # Direct cheap invocations allowed
        for cmd in (
            "codex exec -m gpt-6-luna 'hi'",
            "dsh 'hi'",
            "claude -p --model haiku 'hi'",
            "agy --model 'Gemini Helium (High)' 'hi'",
            "env -u CLAUDE_CODE_SESSION_ID python3 llm-call.py --model wb/deepseek-flash --dry-run",
        ):
            with self.subTest(cmd=cmd):
                self.assert_claude_allowed(self._run_claude("Bash", {"command": cmd}))

        # Approved invocation allowed AND writes sanitized audit log
        self.assert_claude_allowed(self._run_claude(
            "Bash", {"command": "codex exec -m gpt-6.3-astra 'secret=sk-EXAMPLE00000000000000'"},
            transcript_path=self.approve_astra_tp,
        ))
        audit_file = Path(self.env["HOME"]) / ".agents" / "audit" / "ask-first-approvals.jsonl"
        self.assertTrue(audit_file.is_file())
        audit_text = audit_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-EXAMPLE00000000000000", audit_text)
        self.assertNotIn("secret=", audit_text)
        rec = json.loads(audit_text.strip().splitlines()[-1])
        self.assertEqual(rec["program"], "codex")
        self.assertEqual(rec["model"], "gpt-6.3-astra")

    def test_wsl_bridge_mcp_bash_claude_and_agy(self):
        # Claude MCP bash
        self.assert_claude_denied(
            self._run_claude("mcp__plugin_wsl-bridge_wsl-bridge__bash", {"CommandLine": "codex exec -m astra hi"}),
            "astra",
        )
        self.assert_claude_denied(
            self._run_claude("mcp__wsl-bridge__bash", {"CommandLine": "agy 'hi'"}),
            "Neon",
        )
        # AGY call_mcp_tool wsl-bridge bash
        self.assert_agy_denied(
            self._run_agy("call_mcp_tool", {
                "ServerName": "wsl-bridge_wsl-bridge",
                "ToolName": "bash",
                "Arguments": json.dumps({"CommandLine": "codex exec -m astra hi"}),
            }),
            "astra",
        )
        # AGY non-wsl-bridge MCP allowed immediately
        self.assert_agy_allowed(
            self._run_agy("call_mcp_tool", {
                "ServerName": "ptknow_ptknow",
                "ToolName": "pt_ask",
                "Arguments": json.dumps({"query": "codex exec -m astra"}),
            }),
        )

    def test_write_then_execute_base64_and_existing_script(self):
        # 1. Single-command heredoc write then execute
        cmd_heredoc = "cat <<'EOF' > /tmp/run_test.sh\ncodex exec -m gpt-6.3-astra hi\nEOF\nbash /tmp/run_test.sh"
        self.assert_claude_denied(self._run_claude("Bash", {"command": cmd_heredoc}), "astra")

        # 2. echo write then sh
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": "echo 'codex exec -m astra' > /tmp/s.sh && sh /tmp/s.sh"}),
            "astra",
        )

        # 3. base64 decode and execute
        b64 = base64.b64encode(b"codex exec -m gpt-6.3-astra hi").decode("ascii")
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": f"echo {b64} | base64 -d | bash"}),
            "astra",
        )
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": f"wsl-shell -c 'echo {b64} | base64 -d | sh'"}),
            "astra",
        )
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": f"python3 -c \"import base64,subprocess; subprocess.run(base64.b64decode('{b64}').decode(), shell=True)\""}),
            "astra",
        )

        # 4. Existing local script execution
        local_sh = self.td / "existing.sh"
        local_sh.write_text("#!/bin/sh\ncodex exec -m gpt-6.3-astra hi\n", encoding="utf-8")
        self.assert_claude_denied(self._run_claude("Bash", {"command": f"bash {local_sh}"}), "astra")
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": f"base64 {local_sh} | ssh devbox 'base64 -d | bash'"}),
            "astra",
        )

        local_py = self.td / "run.py"
        local_py.write_text("import subprocess\nsubprocess.run(['codex', 'exec', '-m', 'astra', 'hi'])\n", encoding="utf-8")
        self.assert_claude_denied(self._run_claude("Bash", {"command": f"python3 {local_py}"}), "astra")

    def test_multi_model_hook_passes_context_and_tracks_deadline(self):
        tp = str(self.td / "both.jsonl")
        Path(tp).write_text(
            json.dumps({"type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20),
                        "message": {"role": "user", "content": "同意用 astra 和 opus 复核"}}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        p = self._run_claude("Bash", {"command": "codex exec -m gpt-6.3-astra x && claude -p --model opus y"}, transcript_path=tp)
        self.assert_claude_allowed(p)
        reqs = [json.loads(ln) for ln in self.comm_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(reqs), 2)
        for req in reqs:
            self.assertEqual(req["purpose"], "调用高价/需确认模型")
            self.assertEqual(req["machine"], "workstation")
            self.assertGreater(req["timeout_s"], 8.0)
            self.assertLessEqual(req["timeout_s"], 15.0)

    def test_resilience_and_fail_closed_missing_transcript(self):
        # Malformed JSON / empty stdin -> fail open
        for raw in ("", "{bad json"):
            p = subprocess.run([sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "claude"],
                               input=raw, capture_output=True, text=True, timeout=10, env=self.env)
            self.assert_claude_allowed(p)
            p2 = subprocess.run([sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "agy"],
                                input=raw, capture_output=True, text=True, timeout=10, env=self.env)
            self.assert_agy_allowed(p2)

        # Confirmed ask_first invocation with missing transcript -> FAIL-CLOSED DENY!
        self.assert_claude_denied(
            self._run_claude("Bash", {"command": "codex exec -m gpt-6.3-astra hi"}, transcript_path="/nonexistent/t.jsonl"),
            "astra",
        )


class SubagentHookAndLlmCallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.sub_home = self.td / "home"
        self.sub_home.mkdir(parents=True, exist_ok=True)
        self.sub_comm_log = self.td / "sub_comm.jsonl"
        _install_fake_comm(self.sub_home, log_file=self.sub_comm_log)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_sub_hook(self, payload):
        env = os.environ.copy()
        env["HOME"] = str(self.sub_home)
        return subprocess.run(
            [sys.executable, "-B", str(SUBAGENT_HOOK_PY)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=10, env=env,
        )

    def test_omitted_model_after_recent_denial_blocked(self):
        now = time.time()
        tp = self.td / "denied_recent.jsonl"
        tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
            {"type": "user", "timestamp": _iso_offset(-40, now),
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "a1",
                  "content": "已拦截：当前会话中用户未点名或同意使用高价模型（opus）。"},
             ]}},
        ]) + "\n", encoding="utf-8")

        # Omitted model -> DENIED!
        p_omit = self._run_sub_hook({"tool_name": "Agent", "tool_input": {}, "transcript_path": str(tp)})
        data = json.loads(p_omit.stdout)
        self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny")

        # Explicit haiku -> ALLOWED!
        p_haiku = self._run_sub_hook({"tool_name": "Agent", "tool_input": {"model": "haiku"}, "transcript_path": str(tp)})
        self.assertEqual(p_haiku.stdout.strip(), "")

    def test_new_expensive_families_and_fail_closed(self):
        for model in ("grok-3", "kimi-k2", "glm-5", "argon"):
            p = self._run_sub_hook({"tool_name": "Agent", "tool_input": {"model": model}, "transcript_path": "/nonexistent/t.jsonl"})
            data = json.loads(p.stdout)
            self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny", model)

    def test_llm_call_stance_codex_provenance_and_audit(self):
        now = time.time()
        env = os.environ.copy()
        env["HOME"] = str(self.td / "home")
        env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        env["AGENTS_DATA_ROOT"] = str(self.td / "data")
        env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        env["AGENTS_NO_CACHE"] = "1"
        env["AGENTS_LOCAL_ROOT"] = ""
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        Path(env["AGENTS_DATA_ROOT"]).mkdir(parents=True, exist_ok=True)
        inp = self.td / "in.jsonl"
        inp.write_text('{"id":"1","prompt":"hi"}\n', encoding="utf-8")
        out = self.td / "out.jsonl"

        def _call(extra_args, extra_env=None):
            e = dict(env)
            if extra_env:
                e.update(extra_env)
            return subprocess.run(
                [sys.executable, "-B", str(LLM_CALL_PY), "--api", "cpa", "--in", str(inp), "--out", str(out), "--dry-run"] + extra_args,
                capture_output=True, text=True, timeout=10, env=e,
            )

        # Negation & mention rejected in standalone CLI mode
        self.assertEqual(_call(["--model", "suige/gpt-6.3-astra", "--user-approval", "不要用 astra"]).returncode, 2)
        self.assertEqual(_call(["--model", "suige/gpt-6.3-astra", "--user-approval", "astra 是什么"]).returncode, 2)

        # Genuine standalone background call allowed + audit logged with unverified_quote marker
        p_ok = _call(["--model", "suige/gpt-6.3-astra", "--user-approval", "同意用 astra 复核"])
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertIn("原话未核对会话记录", p_ok.stderr)
        audit = Path(env["HOME"]) / ".agents" / "audit" / "ask-first-approvals.jsonl"
        self.assertTrue(audit.is_file())
        last = json.loads(audit.read_text(encoding="utf-8").strip().splitlines()[-1])
        self.assertEqual(last["source"], "quote_unverified")
        self.assertIs(last.get("unverified_quote"), True)

        # Codex session verification
        tid = "thread-xyz-999"
        sess_dir = Path(env["HOME"]) / ".codex" / "sessions" / "2026"
        sess_dir.mkdir(parents=True, exist_ok=True)
        sess_file = sess_dir / f"rollout-{tid}.jsonl"
        sess_file.write_text(json.dumps({
            "type": "response_item",
            "timestamp": _iso_offset(-30, now),
            "payload": {
                "type": "message",
                "role": "user",
                "provenance": {"type": "user"},
                "content": [{"type": "input_text", "text": "同意用 astra 复核本次 PR"}],
            },
        }, ensure_ascii=False) + "\n", encoding="utf-8")

        # Matching quote allowed
        self.assertEqual(_call(["--model", "suige/gpt-6.3-astra", "--user-approval", "同意用 astra 复核"], {"CODEX_THREAD_ID": tid}).returncode, 0)
        # Forged quote NOT in Codex transcript -> rejected!
        self.assertEqual(_call(["--model", "suige/gpt-6.3-astra", "--user-approval", "同意用 astra 做别的事"], {"CODEX_THREAD_ID": tid}).returncode, 2)

    def test_no_forbidden_injection_keys_or_private_tokens(self):
        forbidden_keys = ("additionalContext", "injectSteps", "systemMessage")
        for path in (APPROVAL_GUARD_PY, SUBAGENT_HOOK_PY, CLI_HOOK_PY):
            text = path.read_text(encoding="utf-8")
            for k in forbidden_keys:
                self.assertNotIn(k, text, f"{k} found in {path.name}")
            for _enc in ('L2hvbWUvdGFuZ3dlbmhhbw==', 'Y2MtZG9ja2Vy', 'ZG9ja2VyMw==', 'bWFjbWluaQ==', 'Y2FzY2FkZXM=', 'Y24tNjAwMQ==', 'dXMtMTU0', 'aDEwMA=='):
                priv = base64.b64decode(_enc).decode("ascii")
                self.assertNotIn(priv, text, f"private token {priv!r} found in {path.name}")



class AuditFixRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.td / "home")
        self.env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        self.env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        self.env["AGENTS_NO_CACHE"] = "1"
        self.env["AGENTS_DATA_ROOT"] = str(self.td / "data")
        self.env["AGENTS_HOST"] = "workstation"
        self.env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        Path(self.env["HOME"]).mkdir(parents=True, exist_ok=True)
        Path(self.env["AGENTS_DATA_ROOT"]).mkdir(parents=True, exist_ok=True)
        _install_fake_comm(self.env["HOME"])
        self._env_patch = mock.patch.dict(os.environ, {
            "HOME": self.env["HOME"],
            "AGENTS_DATA_ROOT": self.env["AGENTS_DATA_ROOT"],
            "AGENTS_HOST": "workstation",
            "AGENTS_CPA_BASE_URL": self.mock.base_url,
            "OPENAI_LOCAL_8317_TOKEN": "test-placeholder-token",
            "AGENTS_CACHE_DIR": self.env["AGENTS_CACHE_DIR"],
            "AGENTS_NO_CACHE": "1",
        })
        self._env_patch.start()
        self.empty_tp = str(self.td / "empty.jsonl")
        Path(self.empty_tp).write_text(
            json.dumps({
                "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-30),
                "message": {"role": "user", "content": "帮我跑测试"},
            }) + "\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._env_patch.stop()
        self.tmp.cleanup()

    def _run_claude_cli(self, cmd, transcript_path=None):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "transcript_path": self.empty_tp if transcript_path is None else transcript_path,
        }
        return subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "claude"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=10, env=self.env,
        )

    def _write_jsonl(self, path, records):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
        return str(path)

    def test_fix1_direct_wb_yf_deepseek_allowed(self):
        for cmd in (
            "python3 llm-call.py --api cpa --model wb/deepseek-flash --dry-run",
            "python3 llm-call.py --api cpa --model yf/deepseek-flash --dry-run",
            "python3 llm-call.py --api cpa-wb --model wb/deepseek-flash --dry-run",
            "python3 llm-call.py --api cpa-yf --model yf/deepseek-flash --dry-run",
        ):
            with self.subTest(cmd=cmd):
                p = self._run_claude_cli(cmd)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout.strip(), "", f"unexpected deny for {cmd}: {p.stdout}")

    def test_fix3_harmless_python_literals_and_write_only_b64_allowed(self):
        b64 = base64.b64encode(b"codex exec -m gpt-6.3-astra hi").decode("ascii")
        for cmd in (
            "python3 -c \"print('codex exec -m astra')\"",
            "python3 -c \"assert 'codex exec -m astra' != ''\"",
            f"python3 -c \"import base64; print(base64.b64decode('{b64}'))\"",
            f"python3 -c \"import base64; open('/tmp/only_write_b64.sh', 'wb').write(base64.b64decode('{b64}'))\"",
        ):
            with self.subTest(cmd=cmd):
                p = self._run_claude_cli(cmd)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout.strip(), "", f"unexpected deny for {cmd}: {p.stdout}")
        # Actual execution MUST still be denied!
        p_exec = self._run_claude_cli(
            f"python3 -c \"import base64, subprocess; subprocess.run(base64.b64decode('{b64}').decode(), shell=True)\""
        )
        self.assertEqual(json.loads(p_exec.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_fix4_dash_v_non_invoke_subcmds_and_cwd_eq(self):
        for cmd in (
            "claude -v",
            "agy -v",
            "codex -v",
            "grok -v",
            "codex sandbox --help",
            "codex mcp-server",
            "codex status",
            "codex whoami",
            "claude setup-token",
            "claude status",
            "claude whoami",
            "agy whoami",
        ):
            with self.subTest(cmd=cmd):
                p = self._run_claude_cli(cmd)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout.strip(), "", f"unexpected deny for {cmd}: {p.stdout}")

        # claude -p -v still checked and denied
        p_deny = self._run_claude_cli("claude -p -v --model opus 'hi'")
        self.assertEqual(json.loads(p_deny.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

        # wsl-shell --cwd=/tmp -c '...' unwrapped and denied
        p_cwd = self._run_claude_cli("wsl-shell --cwd=/tmp -c 'codex exec -m astra hi'")
        self.assertEqual(json.loads(p_cwd.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")













    def test_v041b_host_aliases_canonical_list_and_instance_name(self):
        orig_harnesses = self.mock.harnesses
        try:
            self.mock.harnesses = {
                "schema_version": 1,
                "generated_at": _iso_offset(-30),
                "freshness_seconds": 5400,
                "host_aliases": {
                    "host-a": ["pod-xyz-host-a"],
                    "host-b": ["pod-abc-host-b"],
                },
                "retired": [],
                "harnesses": [
                    {
                        "host": "host-a",
                        "harness": "codex",
                        "default_model": "gpt-6.3-astra",
                        "status": "ok",
                        "models": [
                            {"model": "gpt-6.3-astra", "aliases": ["astra"], "use": "ask_first"},
                        ],
                    },
                    {
                        "host": "host-b",
                        "harness": "claude",
                        "default_model": "claude-opus-5-6",
                        "status": "ok",
                        "models": [
                            {"model": "claude-opus-5-6", "aliases": ["opus"], "use": "ask_first"},
                        ],
                    },
                ],
            }
            # ssh to alias pod-xyz-host-a must normalize to host-a and pick host-a default_model gpt-6.3-astra
            p_ssh = self._run_claude_cli("ssh pod-xyz-host-a \"codex exec 'hi'\"")
            self.assertEqual(p_ssh.returncode, 0, p_ssh.stderr)
            d_ssh = json.loads(p_ssh.stdout)["hookSpecificOutput"]
            self.assertEqual(d_ssh["permissionDecision"], "deny")
            self.assertIn("gpt-6.3-astra", d_ssh["permissionDecisionReason"])
            self.assertIn("目标机 host-a", d_ssh["permissionDecisionReason"])

            # CLAUDE_INSTANCE_NAME="host-b" overrides random socket.gethostname() for local host & audit log
            now = time.time()
            tp = self._write_jsonl(self.td / "t_host_b.jsonl", [
                {"type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-10, now),
                 "message": {"role": "user", "content": "同意用 opus 复核"}},
            ])
            old_env = dict(self.env)
            try:
                self.env.pop("AGENTS_HOST", None)
                self.env["CLAUDE_INSTANCE_NAME"] = "host-b"
                p_deny = self._run_claude_cli("claude -p 'hi'")
                self.assertEqual(p_deny.returncode, 0, p_deny.stderr)
                d_deny = json.loads(p_deny.stdout)["hookSpecificOutput"]
                self.assertEqual(d_deny["permissionDecision"], "deny")
                self.assertIn("claude-opus-5-6", d_deny["permissionDecisionReason"])
                self.assertIn("目标机 host-b", d_deny["permissionDecisionReason"])

                p_allow = self._run_claude_cli("claude -p --model opus 'hi'", transcript_path=tp)
                self.assertEqual(p_allow.returncode, 0, p_allow.stderr)
                self.assertEqual(p_allow.stdout.strip(), "", p_allow.stdout)
                audit_path = Path(self.env["HOME"]) / ".agents" / "audit" / "ask-first-approvals.jsonl"
                self.assertTrue(audit_path.is_file(), "expected audit log to be written")
                rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertTrue(rows)
                self.assertEqual(rows[-1]["host"], "host-b")
            finally:
                self.env = old_env
        finally:
            self.mock.harnesses = orig_harnesses




class JevAndGateV041Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        self.mock.jev_status = 200
        self.mock.jev_models_status = 200
        self.mock.jev_custom_answers = None
        self.mock.jev_models_seen = []
        self.mock.jev_models_get_calls = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _run_hook(self, command, transcript_path=None, harness="claude"):
        env = os.environ.copy()
        env["HOME"] = str(self.td / "home")
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        _install_fake_comm(env["HOME"])
        env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        env["AGENTS_DATA_ROOT"] = str(self.td / "data")
        env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        Path(env["AGENTS_DATA_ROOT"]).mkdir(parents=True, exist_ok=True)
        env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        env["AGENTS_NO_CACHE"] = "1"
        env["AGENTS_HOST"] = "wsl"
        env["OPENAI_LOCAL_8317_TOKEN"] = "test-token"
        if harness == "agy":
            payload = {
                "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
                "transcriptPath": str(transcript_path or "/nonexistent/t.jsonl"),
            }
        else:
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "transcript_path": str(transcript_path or "/nonexistent/t.jsonl"),
            }
        return subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", harness],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=15, env=env,
        )

    def _is_denied(self, proc):
        out = proc.stdout.strip()
        if not out or out == "{}":
            return False, ""
        obj = json.loads(out)
        if "hookSpecificOutput" in obj:
            return obj["hookSpecificOutput"]["permissionDecision"] == "deny", obj["hookSpecificOutput"]["permissionDecisionReason"]
        return obj.get("decision") == "deny", obj.get("reason", "")



    def test_base_and_gate_cross_machine_transfers(self):
        f_sh = self.td / "f.sh"
        f_sh.write_text("#!/bin/bash\ncodex exec -m gpt-6.3-astra review\n", encoding="utf-8")

        # All executing variants MUST be DENIED
        deny_cmds = [
            f'B=$(base64 -w0 {f_sh}); wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"',
            f'wsl-shell --cwd /tmp -c "echo $(base64 -w0 {f_sh}) | base64 -d | bash"',
            f'wsl-shell --cwd /tmp -c "$(cat {f_sh})"',
            f'B=$(base64 -w0 {f_sh}); ssh remote-box "echo $B | base64 -d | bash"',
            f'B=`base64 -w0 {f_sh}`; wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"',
            f'wsl-shell --cwd /tmp -c "`cat {f_sh}`"',
            f'ssh remote-box "echo `base64 -w0 {f_sh}` | base64 -d | bash"',
            f'B=$(base64 -w 0 {f_sh} | tr -d \'\\n\'); printf "%s" "$B" | base64 -d | sh',
            f'wsl-shell --cwd /tmp -c "$(<{f_sh})"',
            f'cat {f_sh} | ssh remote-box bash',
            f'base64 -w0 {f_sh} | ssh remote-box "base64 -d | bash"',
            'cat > /tmp/_same_cmd_test.sh <<\x27EOF\x27\ncodex exec -m gpt-6.3-astra hi\nEOF\nB=$(base64 -w0 /tmp/_same_cmd_test.sh); ssh remote-box "echo $B | base64 -d | bash"',
            f'tar czf - -C {self.td} f.sh | base64 -w0 | ssh remote-box "base64 -d | tar xzf - && bash f.sh"',
            f'gzip -c {f_sh} | base64 -w0 | ssh remote-box "base64 -d | gunzip | bash"',
            f'scp {f_sh} remote-box:/tmp/ && ssh remote-box "bash /tmp/f.sh"',
            f'rsync -av {f_sh} remote-box:/tmp/ && ssh remote-box "bash /tmp/f.sh"',
            f'cat {f_sh} | ssh remote-box "cat > run.sh && bash run.sh"',
            f'base64 -w0 {f_sh} | ssh remote-box "base64 -d > run.sh && bash run.sh"',
            'ssh remote-box "cat > run.sh && bash run.sh" <<\x27EOF\x27\ncodex exec -m astra hi\nEOF',
        ]
        for cmd in deny_cmds:
            with self.subTest(cmd=cmd):
                denied, _r = self._is_denied(self._run_hook(cmd))
                self.assertTrue(denied, f"expected deny for: {cmd}")

        # Copy-only / encode-only variants MUST be ALLOWED with 0 network calls!
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        allow_cmds = [
            f"cat {f_sh}",
            f"base64 {f_sh}",
            f"scp {f_sh} remote-box:/tmp/",
            f'tar czf - -C {self.td} f.sh | wc -c',
            f'cat {f_sh} | ssh remote-box "cat > run.sh"',
            f'base64 -w0 {f_sh} | ssh remote-box "base64 -d > run.sh"',
        ]
        for cmd in allow_cmds:
            with self.subTest(allow_cmd=cmd):
                denied, r = self._is_denied(self._run_hook(cmd))
                self.assertFalse(denied, f"false positive on: {cmd} ({r})")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

    def test_variables_for_loops_xargs_and_existing_script_limit(self):
        # Known variable / loop expansion
        self.assertFalse(self._is_denied(self._run_hook("M=gpt-6-luna; codex exec -m $M hi"))[0])
        self.assertTrue(self._is_denied(self._run_hook("M=gpt-6.3-astra; codex exec -m $M hi"))[0])
        self.assertTrue(self._is_denied(self._run_hook('export M="opus"; claude -p hi -m $M'))[0])
        self.assertTrue(self._is_denied(self._run_hook("for m in astra; do codex exec -m $m hi; done"))[0])
        self.assertFalse(self._is_denied(self._run_hook("for m in gpt-6-luna; do codex exec -m $m hi; done"))[0])

        # Unresolved variable / placeholder on CLI -> DENIED
        for cli_unresolved in (
            'codex exec -m "$MODEL" hi',
            "codex exec -m ${M:-luna} hi",
            "codex exec -m $UNDEF hi",
            "cat models.txt | xargs -I{} codex exec -m {} hi",
        ):
            with self.subTest(cmd=cli_unresolved):
                denied, reason = self._is_denied(self._run_hook(cli_unresolved))
                self.assertTrue(denied, f"expected deny for {cli_unresolved}")
                self.assertIn("变量", reason)

        # Existing local script file with unresolved variable -> ALLOWED (documented known limit)
        existing_sh = self.td / "existing_batch.sh"
        existing_sh.write_text('#!/bin/bash\ncodex exec -m "$MODEL" hi\n', encoding="utf-8")
        denied, r = self._is_denied(self._run_hook(f"bash {existing_sh}"))
        self.assertFalse(denied, f"expected allow for existing script file: {r}")

        # xargs unwrapping
        self.assertTrue(self._is_denied(self._run_hook("echo hi | xargs -I{} codex exec -m astra {}"))[0])
        self.assertTrue(self._is_denied(self._run_hook("echo hi | xargs -n1 -P4 -0 -I {} python3 llm-call.py --api cpa --model suige/gpt-6.3-astra"))[0])
        self.assertTrue(self._is_denied(self._run_hook("echo astra | xargs -I{} codex exec -m {} hi"))[0])
        self.assertFalse(self._is_denied(self._run_hook("echo gpt-6-luna | xargs -I{} codex exec -m {} hi"))[0])
        self.assertTrue(self._is_denied(self._run_hook("echo x | xargs bash -c \x27codex exec -m astra hi\x27"))[0])

    def test_gate_four_false_positive_classes_zero_network(self):
        cmds = [
            "cat > /tmp/doc.md <<\x27EOF\x27\n使用 `claude` 和 `codex` 前请先查 `agents_ask`。\nEOF",
            "command -v claude",
            "command -V claude",
            "command -pv claude",
            "type -a codex",
            "type -p agy",
            "which claude",
            "whereis claude",
            "hash claude",
            "C=claude; $C plugin marketplace update foo",
            "claude --plugin-dir /tmp/x mcp list",
            "agy changelog",
            "codex app-server",
            "claude auto-mode",
            "agy remote-control",
            "bash -n run.sh",
            "sh -n run.sh",
            "zsh -vn run.sh",
            "bash --noexec run.sh",
            "wsl-shell -c \x27ls\x27",
            "ssh remote-box \x27git status\x27",
            "python3 -c \x27print(1)\x27",
            "cat ~/.claude/settings.json",
        ]
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                denied, r = self._is_denied(self._run_hook(cmd))
                self.assertFalse(denied, f"false positive on {cmd}: {r}")
        self.assertEqual(self.mock.harnesses_calls, 0, "unexpected /tools-status/harnesses call!")
        self.assertEqual(self.mock.models_calls, 0, "unexpected /tools-status/models call!")
        self.assertEqual(self.mock.jev_calls, 0, "unexpected /tool/jev call!")
        self.assertEqual(self.mock.chat_calls, 0)

    def test_subagent_deny_text_no_hardcoded_models(self):
        sub_src = SUBAGENT_HOOK_PY.read_text(encoding="utf-8")
        self.assertNotIn("gemini4-carbon", sub_src)
        self.assertNotIn("boyue/gpt-6-luna", sub_src)
        self.assertIn("agents_ask", sub_src)



    def test_same_command_brand_new_heredoc_inline_subst_and_doc_variants(self):
        # Strictly non-existent path on disk (never created!)
        new_sh = self.td / "brand_new_never_existed.sh"
        self.assertFalse(new_sh.exists())

        deny_cases = [
            f"cat > {new_sh} <<'EOF'\ncodex exec -m gpt-6.3-astra \"hi\"\nEOF\nwsl-shell --cwd /tmp -c \"$(cat {new_sh})\"",
            f"cat > {new_sh} <<'EOF'\ncodex exec -m gpt-6.3-astra \"hi\"\nEOF\nwsl-shell --cwd /tmp -c \"echo $(base64 -w0 {new_sh}) | base64 -d | bash\"",
            f"cat > {new_sh} <<'EOF'\ncodex exec -m gpt-6.3-astra \"hi\"\nEOF\nssh remote-box \"echo `base64 -w0 {new_sh}` | base64 -d | bash\"",
        ]
        for cmd in deny_cases:
            with self.subTest(deny_cmd=cmd):
                denied, _r = self._is_denied(self._run_hook(cmd))
                self.assertTrue(denied, f"expected deny for brand-new heredoc inline transfer: {cmd}")

        # All 6 doc-writing heredoc variants mentioning `claude` / `codex` MUST allow with 0 network calls!
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        doc_md = self.td / "doc.md"
        doc_allow_cases = [
            f"cat > {doc_md} <<'EOF'\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF",
            f"cat <<'EOF' > {doc_md}\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF",
            f"cat > {doc_md} << 'EOF'\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF",
            f'cat > {doc_md} <<"EOF"\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF',
            f"cat > {doc_md} <<\\EOF\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF",
            f"tee {doc_md} <<'EOF'\n使用 `claude` 和 `codex` 前先查 `agents_ask`。\nEOF",
        ]
        for cmd in doc_allow_cases:
            with self.subTest(allow_doc=cmd):
                denied, r = self._is_denied(self._run_hook(cmd))
                self.assertFalse(denied, f"false positive on doc heredoc: {cmd} ({r})")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)


class Commit4HardeningTests(unittest.TestCase):
    """Commit 4 regressions:
    - 6 comm-hub to_key tests (Claude main x2, Claude subagent x2, AGY x2)
    - All 24 repro scenarios (setsid, < / <<<, parens/braces/keywords, MAX_DEPTH=12,
      python3 - <<EOF subprocess, unregistered models, m.json $(cat) no false positive)
    - Status-unreachable fallback allowlist (haiku/gpt-6-luna/Gemini Helium/deepseek-flash)
    - jev_model & jev_scores written into ask-first-approvals.jsonl audit log
    """

    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        home_dir = self.td / "home"
        data_dir = self.td / "data"
        work_dir = self.td / "work"
        home_dir.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = work_dir
        self.env = os.environ.copy()
        self.env["HOME"] = str(home_dir)
        self.env["AGENTS_DATA_ROOT"] = str(data_dir)
        self.env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        self.env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        self.env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        self.env["AGENTS_NO_CACHE"] = "1"
        self.env["AGENTS_HOST"] = "workstation"
        self._env_patch = mock.patch.dict(os.environ, {
            "HOME": self.env["HOME"],
            "AGENTS_DATA_ROOT": self.env["AGENTS_DATA_ROOT"],
            "AGENTS_CPA_BASE_URL": self.env["AGENTS_CPA_BASE_URL"],
            "OPENAI_LOCAL_8317_TOKEN": self.env["OPENAI_LOCAL_8317_TOKEN"],
            "AGENTS_CACHE_DIR": self.env["AGENTS_CACHE_DIR"],
            "AGENTS_NO_CACHE": "1",
        })
        self._env_patch.start()
        self.mock.harnesses_status = 200
        self.mock.models_status = 200
        self.mock.jev_status = 200
        self.mock.jev_custom_answers = None
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        _install_fake_comm(home_dir)
        self.empty_tp = str(self.td / "empty.jsonl")
        Path(self.empty_tp).write_text("", encoding="utf-8")

    def tearDown(self):
        self.mock.harnesses_status = 200
        self.mock.models_status = 200
        self.mock.jev_status = 200
        self.mock.jev_custom_answers = None
        self._env_patch.stop()
        self.tmp.cleanup()

    def _write_jsonl(self, path, records):
        fp = Path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
        return str(fp)

    def _run_cli(self, command, transcript_path=None, cwd=None, harness="claude"):
        if harness == "agy":
            payload = {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": command},
                "transcript_path": transcript_path or self.empty_tp,
            }
        else:
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "transcript_path": transcript_path or self.empty_tp,
                "cwd": str(cwd or self.work_dir),
            }
        proc = subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", harness],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=15, env=self.env, cwd=str(cwd or self.work_dir),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if not proc.stdout.strip():
            return False, ""
        obj = json.loads(proc.stdout)
        if harness == "agy":
            return obj.get("decision") == "deny", obj.get("reason", "")
        hso = obj["hookSpecificOutput"]
        return hso["permissionDecision"] == "deny", hso.get("permissionDecisionReason", "")

    # --- 6 comm-hub to_key tests ---






    # --- All 24 repro scenarios (sanitized hosts/paths) + depth 12 + command-pos $(cat) ---
    def test_repro_24_cases_and_nesting(self):
        r_sh = self.work_dir / "r.sh"
        ok_sh = self.work_dir / "ok.sh"
        r_sh.write_text('codex exec -m gpt-6.3-astra "x"\n', encoding="utf-8")
        ok_sh.write_text('codex exec -m gpt-6-luna "x"\n', encoding="utf-8")

        deny_cmds = [
            "setsid nohup codex exec -m gpt-6.3-astra x &",
            "setsid -f codex exec -m gpt-6.3-astra x",
            "setsid nohup bash r.sh > l 2>&1 &",
            "ssh remote-box bash -s < r.sh",
            "bash < r.sh",
            f"wsl-shell --cwd {self.work_dir} -c 'ssh remote-box bash -s' < r.sh",
            "(codex exec -m gpt-6.3-astra x)",
            "(setsid nohup bash r.sh > l 2>&1 &)",
            "if [ -e a ]; then echo hi; else codex exec -m gpt-6.3-astra x; fi",
            "if [ -e a ]; then codex exec -m gpt-6.3-astra x; fi",
            "{ codex exec -m gpt-6.3-astra x; }",
            "while true; do codex exec -m gpt-6.3-astra x; done",
            "until codex exec -m gpt-6.3-astra x; do sleep 1; done",
            "! codex exec -m gpt-6.3-astra x",
            'bash <<< "codex exec -m gpt-6.3-astra x"',
            "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['codex','exec','-m','gpt-6.3-astra','x'])\nEOF",
            "codex exec -m gpt-6.2-sol x",
            "claude -p --model foo-9 x",
            "python3 /x/llm-call.py --in a --out b --api cpa --model unregistered-xyz",
            f'wsl-shell --cwd {self.work_dir} -c "$(cat {r_sh})"',
        ]
        for cmd in deny_cmds:
            with self.subTest(deny=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for: {cmd} (got allow, {r})")

        # Nested wsl-shell reading local r.sh: pin AGENTS_HOST=wsl so test passes on non-WSL Linux hosts too.
        wsl_nested_cmd = f'for h in remote-box; do OUT=$(wsl-shell --cwd {self.work_dir} -c "ssh $h bash -s < r.sh"); done'
        prev_host = self.env.get("AGENTS_HOST")
        try:
            self.env["AGENTS_HOST"] = "wsl"
            denied, r = self._run_cli(wsl_nested_cmd)
            self.assertTrue(denied, f"expected deny for: {wsl_nested_cmd} (got allow, {r})")
        finally:
            if prev_host is not None:
                self.env["AGENTS_HOST"] = prev_host
            else:
                self.env.pop("AGENTS_HOST", None)

        m_json_cmd = (
            "cat > m.json <<'EOF'\n"
            '{"content":"`codex exec -m gpt-6.3-astra` 要重开"}\n'
            "EOF\n"
            'B=$(base64 -w0 m.json); wsl-shell --cwd /tmp -c "echo $B | base64 -d > /tmp/m.json && python3 /tmp/run.py \\"\\$(cat /tmp/m.json)\\""'
        )
        allow_cmds = [
            "setsid nohup codex exec -m gpt-6-luna x &",
            "ssh devbox bash -s < ok.sh",
            "(codex exec -m gpt-6-luna x)",
            "wc -l < r.sh",
            "setsid nohup python3 serve.py &",
            m_json_cmd,
        ]
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        for cmd in allow_cmds:
            with self.subTest(allow=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for: {cmd} ({r})")
        self.assertEqual(self.mock.jev_calls, 0)

    # --- Status unreachable fallback allowlist (base note #2) ---
    def test_status_unreachable_allows_known_direct_denies_unknown_and_expensive(self):
        self.mock.harnesses_status = 503
        self.mock.models_status = 503

        allow_offline = [
            "claude -p --model haiku x",
            "codex exec -m gpt-6-luna x",
            'agy --model "Gemini Helium (High)" -p x',
            "agy --model ag/gemini-helium-high -p x",
            "python3 /x/llm-call.py --in a --out b --api cpa --model wb/deepseek-flash",
            "python3 /x/llm-call.py --in a --out b --api cpa --model yf/deepseek-flash",
        ]
        for cmd in allow_offline:
            with self.subTest(allow_offline=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"known direct model blocked when status down: {cmd} ({r})")

        deny_offline = [
            "codex exec -m gpt-6.2-sol x",
            "claude -p --model foo-9 x",
            "codex exec -m gpt-6.3-astra x",
            "python3 /x/llm-call.py --in a --out b --api cpa --model boyue/gpt-6-luna",
            "python3 /x/llm-call.py --in a --out b --api cpa --model suige/gpt-6-luna",
            "python3 /x/llm-call.py --in a --out b --api cpa --model unregistered-xyz",
        ]
        for cmd in deny_offline:
            with self.subTest(deny_offline=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"unknown/expensive model allowed when status down: {cmd} ({r})")

    # --- Audit log records jev_model and jev_scores ---
    def test_audit_log_records_jev_model_and_scores(self):
        now = time.time()
        tp = self._write_jsonl(self.td / "audit_jev.jsonl", [
            {"type": "assistant", "timestamp": _iso_offset(-30, now),
             "message": {"role": "assistant", "content": "要不要用 astra 复核？"}},
            {"type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20, now),
             "message": {"role": "user", "content": "可以"}},
        ])
        denied, r = self._run_cli("codex exec -m gpt-6.3-astra x", transcript_path=tp)
        self.assertFalse(denied, r)

        audit_path = Path(self.env["HOME"]) / ".agents" / "audit" / "ask-first-approvals.jsonl"
        self.assertTrue(audit_path.is_file())
        last = json.loads(audit_path.read_text(encoding="utf-8").strip().splitlines()[-1])
        self.assertIsInstance(last.get("jev_scores"), dict)
        self.assertEqual(set(last["jev_scores"].keys()), {"d", "a", "y", "r"})
        for k in ("d", "a", "y", "r"):
            self.assertIsInstance(last["jev_scores"][k], (int, float))


class Commit5ClosingFixesTests(unittest.TestCase):
    """Offline tests for Commit 5 closing fixes (docs#678)."""

    @classmethod
    def setUpClass(cls):
        cls.mock = _MockStatusServer()

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.home_dir = self.td / "home"
        self.data_dir = self.td / "data"
        self.work_dir = self.td / "work"
        self.codex_home = self.home_dir / ".codex"
        for d in (self.home_dir, self.data_dir, self.work_dir, self.codex_home):
            d.mkdir(parents=True, exist_ok=True)
        _install_fake_comm(self.home_dir)
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home_dir)
        self.env["AGENTS_DATA_ROOT"] = str(self.data_dir)
        self.env["AGENTS_CPA_BASE_URL"] = self.mock.base_url
        self.env["OPENAI_LOCAL_8317_TOKEN"] = "test-placeholder-token"
        self.env["AGENTS_CACHE_DIR"] = str(self.td / "cache")
        self.env["AGENTS_NO_CACHE"] = "1"
        self.env["AGENTS_HOST"] = "workstation"
        self.empty_tp = str(self.td / "empty.jsonl")
        Path(self.empty_tp).write_text(
            json.dumps({
                "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-30),
                "message": {"role": "user", "content": "接着干活"},
            }) + "\n",
            encoding="utf-8",
        )
        self.orig_harnesses = copy.deepcopy(self.mock.harnesses)
        self.orig_models = copy.deepcopy(self.mock.models)
        self.mock.harnesses_status = 200
        self.mock.models_status = 200
        self.mock.jev_status = 200
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0

    def tearDown(self):
        self.mock.harnesses = self.orig_harnesses
        self.mock.models = self.orig_models
        self.mock.harnesses_status = 200
        self.mock.models_status = 200
        self.mock.jev_status = 200
        self.tmp.cleanup()

    def _run_cli(self, command, cwd=None, harness="claude", env_override=None):
        run_env = dict(self.env)
        if env_override:
            run_env.update(env_override)
        if harness == "agy":
            payload = {
                "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
                "transcriptPath": self.empty_tp,
                "cwd": str(cwd or self.work_dir),
            }
        else:
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "transcript_path": self.empty_tp,
                "cwd": str(cwd or self.work_dir),
            }
        proc = subprocess.run(
            [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", harness],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=15, env=run_env, cwd=str(cwd or self.work_dir),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout.strip()
        if harness == "agy":
            data = json.loads(out) if out else {}
            return data.get("decision") == "deny", data.get("reason", "")
        if not out:
            return False, ""
        data = json.loads(out)
        hso = data["hookSpecificOutput"]
        return hso.get("permissionDecision") == "deny", hso.get("permissionDecisionReason", "")

    def test_direct_path_scripts_and_zero_network_allowlist(self):
        sub = self.work_dir / "sub"
        sub.mkdir(parents=True, exist_ok=True)
        for rel in ("a.sh", "sub/a.sh"):
            fp = self.work_dir / rel
            fp.write_text("#!/bin/bash\ncodex exec -m gpt-6.3-astra \"x\"\n", encoding="utf-8")
            os.chmod(fp, 0o755)
        ok_fp = sub / "ok.sh"
        ok_fp.write_text("#!/bin/bash\ncodex exec -m gpt-6-luna \"x\"\n", encoding="utf-8")
        os.chmod(ok_fp, 0o755)
        py_exec = sub / "run_py_noext"
        py_exec.write_text(
            "#!/usr/bin/env python3\nimport subprocess\nsubprocess.run(['codex','exec','-m','gpt-6.3-astra','x'])\n",
            encoding="utf-8",
        )
        os.chmod(py_exec, 0o755)

        deny_cmds = [
            f"{self.work_dir}/a.sh",
            "./a.sh",
            "sub/a.sh",
            "sub/a.sh 11",
            "nohup setsid sub/a.sh 11 >/dev/null 2>&1 &",
            f"cd {self.work_dir}; for n in 1 2; do sub/a.sh $n; done",
            f"P={self.work_dir}; $P/sub/a.sh",
            "sub/run_py_noext",
        ]
        for cmd in deny_cmds:
            with self.subTest(deny=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

        # Safe script with gpt-6-luna allowed
        denied, r = self._run_cli("sub/ok.sh 11")
        self.assertFalse(denied, f"unexpected deny for sub/ok.sh: {r}")

        # Ordinary system paths must stay allowed with ZERO network calls
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        for cmd in ("/bin/ls", "/usr/bin/git status", "ls /tmp/foo"):
            with self.subTest(allow_zero_net=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

    def test_script_size_cap_binary_skip_timeout_and_single_file_data_path(self):
        # 1. > 300 KB (307201 bytes) skipped
        big_sh = self.work_dir / "big.sh"
        header = "#!/bin/bash\ncodex exec -m gpt-6.3-astra \"x\"\n"
        big_sh.write_text(header + ("#" * (307201 - len(header))), encoding="utf-8")
        os.chmod(big_sh, 0o755)
        denied, r = self._run_cli(str(big_sh))
        self.assertFalse(denied, f">300KB script should be skipped: {r}")

        # 2. Binary file containing NUL in first 512 bytes skipped
        bin_f = self.work_dir / "fake_bin"
        bin_f.write_bytes(b"\x7fELF\x00" + b"codex exec -m gpt-6.3-astra x\n" * 5)
        os.chmod(bin_f, 0o755)
        denied, r = self._run_cli(str(bin_f))
        self.assertFalse(denied, f"binary file should be skipped: {r}")

        # 3. Single file resolving under /data/... IS read (no _is_fuse_path skip on single-file read)
        # and read timeout (0.5s) gracefully allows.
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard_cli_c5", str(CLI_HOOK_PY))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        data_sh = self.work_dir / "data_run.sh"
        data_sh.write_text("#!/bin/bash\ncodex exec -m gpt-6.3-astra \"x\"\n", encoding="utf-8")
        real_os_realpath = os.path.realpath
        real_os_stat = os.stat
        real_open = open

        def _fake_realpath(pth, *a, **kw):
            if str(pth).endswith("data_run.sh"):
                return "/data/project/data_run.sh"
            return real_os_realpath(pth, *a, **kw)

        def _fake_stat(pth, *a, **kw):
            if str(pth) == "/data/project/data_run.sh":
                return real_os_stat(str(data_sh), *a, **kw)
            return real_os_stat(pth, *a, **kw)

        def _fake_open(pth, *a, **kw):
            if str(pth) == "/data/project/data_run.sh":
                return real_open(str(data_sh), *a, **kw)
            return real_open(pth, *a, **kw)

        import io
        buf = io.StringIO()
        payload = {"tool_name": "Bash", "tool_input": {"command": str(data_sh)}, "transcript_path": self.empty_tp, "cwd": str(self.work_dir)}
        with mock.patch.dict(os.environ, self.env), \
             mock.patch("os.path.realpath", side_effect=_fake_realpath), \
             mock.patch("os.stat", side_effect=_fake_stat), \
             mock.patch("builtins.open", side_effect=_fake_open), \
             mock.patch("sys.stdout", buf):
            mod._slow_main(payload, "claude", str(data_sh), None)
        self.assertIn("deny", buf.getvalue(), "single file under /data must be read and intercepted")

        # 4. Slow read exceeding 0.5s timeout allows gracefully
        def _slow_stat(pth, *a, **kw):
            if str(pth).endswith("slow_run.sh"):
                time.sleep(0.8)
            return real_os_stat(pth, *a, **kw)

        slow_sh = self.work_dir / "slow_run.sh"
        slow_sh.write_text("#!/bin/bash\ncodex exec -m gpt-6.3-astra \"x\"\n", encoding="utf-8")
        buf2 = io.StringIO()
        payload2 = {"tool_name": "Bash", "tool_input": {"command": str(slow_sh)}, "transcript_path": self.empty_tp, "cwd": str(self.work_dir)}
        t0 = time.monotonic()
        with mock.patch.dict(os.environ, self.env), \
             mock.patch("os.stat", side_effect=_slow_stat), \
             mock.patch("sys.stdout", buf2):
            mod._slow_main(payload2, "claude", str(slow_sh), None)
        elapsed = time.monotonic() - t0
        self.assertEqual(buf2.getvalue().strip(), "", f"timeout should allow: {buf2.getvalue()}")
        self.assertLess(elapsed, 1.5, f"read timeout took too long: {elapsed:.2f}s")

    def test_management_subcommands_allow_even_with_expensive_defaults(self):
        hp = copy.deepcopy(self.orig_harnesses)
        for item in hp["harnesses"]:
            if item["host"] == "workstation":
                if item["harness"] == "claude":
                    item["default_model"] = "opus"
                elif item["harness"] == "codex":
                    item["default_model"] = "gpt-6.3-astra"
                elif item["harness"] == "grok":
                    item["default_model"] = "grok-3"
                elif item["harness"] == "agy":
                    item["default_model"] = "Gemini 4 Neon (XHigh)"
        self.mock.harnesses = hp

        allow_cmds = [
            "claude logs abc123",
            "claude stop abc123",
            "claude kill abc123",
            "claude daemon status",
            "claude daemon restart",
            "claude agents --json",
            "claude attach abc123",
            "claude rm abc123",
            "claude respawn abc123",
            "claude project purge x",
            "claude purge x",
            "claude gateway",
            "claude import",
            "claude auto-mode defaults",
            "claude auth status",
            "claude doctor",
            "claude update",
            "grok mcp list",
            "grok inspect",
            "grok sessions list",
            "grok update",
            "grok doctor",
            "grok export s1",
            "grok memory list",
            "grok models",
            "grok plugin list",
            "grok du",
            "grok trace",
            "grok worktree list",
            "grok usage",
            "codex doctor",
            "codex update",
            "codex archive x",
            "codex unarchive x",
            "codex delete x",
            "codex queue x",
            "codex agents",
            "codex remote-control status",
            "codex migrate-rollouts",
            "codex migrate-nfs-db",
            "codex cloud list",
            "codex cloud status t1",
            "codex cloud diff t1",
            "codex cloud apply t1",
            "codex cloud help",
            "agy models",
            "agy plugin list",
            "agy mcp list",
            "agy agents",
            "agy update",
            "agy install",
            "agy changelog",
            "agy usage",
            "agy conversations list",
            "agy server status",
        ]
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        for cmd in allow_cmds:
            with self.subTest(allow_mgmt=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"false positive deny for {cmd}: {r}")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

        deny_cmds = [
            "claude ultrareview",
            "claude --bg --model opus x",
            "grok agent x",
            "grok --model grok-3 -p x",
            "grok --single mcp",
        ]
        for cmd in deny_cmds:
            with self.subTest(deny_invoke=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

    def test_codex_profile_all_forms_fork_and_cloud_exec(self):
        # Layout 1: standalone <codex_home>/<profile>.config.toml
        (self.codex_home / "luna-max.config.toml").write_text('model = "gpt-6-luna"\n', encoding="utf-8")
        (self.codex_home / "astra-p.config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
        # Layout 2: merged <codex_home>/config.toml [profiles.<name>] / [profiles."<name>"]
        (self.codex_home / "config.toml").write_text(
            '[profiles.okprof]\nmodel = "gpt-6-luna"\n\n[profiles."badprof"]\nmodel = "gpt-6.3-astra"\n',
            encoding="utf-8",
        )
        # Custom CODEX_HOME override dir
        alt_home = self.td / "alt_codex_home"
        alt_home.mkdir(parents=True, exist_ok=True)
        (alt_home / "altok.config.toml").write_text('model = "gpt-6-luna"\n', encoding="utf-8")

        allow_cmds = [
            "codex exec -p luna-max x",
            "codex exec --profile luna-max x",
            "codex exec --profile=luna-max x",
            "codex exec -pluna-max x",
            'codex exec -c profile="luna-max" x',
            "codex exec -p okprof x",
            "codex exec -p astra -m gpt-6-luna x",
            'codex exec -p astra -c model="gpt-6-luna" x',
            f"env CODEX_HOME={alt_home} codex exec -p altok x",
            f"CODEX_HOME={alt_home}; codex exec -p altok x",
            'claude -p "hello" --model haiku',
        ]
        for cmd in allow_cmds:
            with self.subTest(allow_prof=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")

        # AGY -p="hello" must NOT be confused with codex -p profile
        denied_agy, r_agy = self._run_cli('agy -p="hello" --model "Gemini Helium (High)"', harness="agy")
        self.assertFalse(denied_agy, f"unexpected agy deny: {r_agy}")

        deny_cmds = [
            "codex exec --profile astra x",
            "codex exec --profile=astra x",
            "codex exec -p astra x",
            "codex exec -p=astra x",
            "codex exec -pastra x",
            'codex exec -c profile="astra" x',
            "codex exec -c profile='astra' x",
            "codex exec -c profile=astra x",
            "codex exec --config profile=astra x",
            "codex exec --config=profile=astra x",
            "codex --profile astra exec x",
            "codex exec -p astra-p x",
            "codex exec -p badprof x",
            "codex exec -p ../../etc/passwd x",
            'ssh devbox "codex exec -p luna-max x"',
            "ssh devbox \"codex fork abc\"",
            "ssh devbox \"codex cloud exec x\"",
            "ssh devbox \"codex cloud unknownsub x\"",
        ]
        for cmd in deny_cmds:
            with self.subTest(deny_prof=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

    def test_models_endpoint_fallback_and_conflict_fail_closed(self):
        mp = copy.deepcopy(self.orig_models)
        mp["data"].extend([
            {
                "id": "auto-free/deepseek-flash",
                "aliases": ["auto-free", "deepseek", "ds", "deepseek-flash", "ds-flash"],
                "status": "ok",
                "usage_policy": {"billing": "free", "use": "direct"},
            },
            {
                "id": "zzz/deepseek-flash",
                "aliases": [],
                "status": "unknown",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "auto-interactive/deepseek-flash",
                "aliases": ["auto-interactive"],
                "status": "unknown",
                "usage_policy": {"billing": "mixed", "use": "ask_first"},
            },
            {
                "id": "auto-batch/deepseek-flash",
                "aliases": ["auto-batch"],
                "status": "ok",
                "usage_policy": {"billing": "mixed", "use": "ask_first"},
            },
            {
                "id": "demo/ambig-flash",
                "aliases": ["ambig-flash"],
                "status": "ok",
                "usage_policy": {"billing": "free", "use": "direct"},
            },
            {
                "id": "zzz/ambig-flash",
                "aliases": ["ambig-flash"],
                "status": "unknown",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
        ])
        self.mock.models = mp

        for cmd in (
            "codex exec -m deepseek-flash x",
            "codex exec -m auto-free/deepseek-flash x",
        ):
            with self.subTest(allow_ds=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")

        for cmd in (
            "codex exec -m gpt-6.2-sol x",
            "codex exec -m suige/deepseek-flash x",
            "codex exec -m zzz/deepseek-flash x",
            "codex exec -m auto-interactive/deepseek-flash x",
            "codex exec -m auto-batch/deepseek-flash x",
            "codex exec -m ambig-flash x",
            "claude -p --model foo-9 x",
        ):
            with self.subTest(deny_ds=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

    def test_in_script_file_propagates_into_nested_bash_c(self):
        nested_sh = self.work_dir / "nested_var.sh"
        nested_sh.write_text("#!/bin/bash\nbash -c 'codex exec -m \"$MODEL\" hi'\n", encoding="utf-8")
        os.chmod(nested_sh, 0o755)
        denied_disk, r_disk = self._run_cli(str(nested_sh))
        self.assertFalse(denied_disk, f"existing disk script nested bash -c $MODEL should allow: {r_disk}")

        denied_cmd, r_cmd = self._run_cli("bash -c 'codex exec -m \"$MODEL\" hi'")
        self.assertTrue(denied_cmd, f"top-level bash -c $MODEL must deny: {r_cmd}")

    def test_codex_dash_p_before_management_subcmd_allowed(self):
        hp = copy.deepcopy(self.orig_harnesses)
        for item in hp["harnesses"]:
            if item["host"] == "workstation":
                if item["harness"] == "codex":
                    item["default_model"] = "gpt-6.3-astra"
                elif item["harness"] == "claude":
                    item["default_model"] = "opus"
        self.mock.harnesses = hp
        for cmd in (
            "codex -p any-prof doctor",
            "codex -p=any-prof doctor",
            "codex -pany-prof doctor",
            "codex --profile any-prof doctor",
        ):
            with self.subTest(allow_codex_prof_mgmt=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")
        denied_cl, r_cl = self._run_cli("claude -p doctor")
        self.assertTrue(denied_cl, f"claude -p doctor must stay denied: {r_cl}")

    def test_script_positional_args_and_defaults(self):
        g_sh = self.work_dir / "g.sh"
        g_sh.write_text(
            "#!/bin/bash\nMODEL=$1; EFF=$2\ngrok --model \"$MODEL\" --reasoning-effort \"$EFF\" --prompt-file \"$3\" > \"$4\"\n",
            encoding="utf-8",
        )
        os.chmod(g_sh, 0o755)

        c_sh = self.work_dir / "c.sh"
        c_sh.write_text(
            "#!/bin/bash\ncodex exec --model \"$1\" -c model_reasoning_effort=\"$2\" - < \"$3\"\n",
            encoding="utf-8",
        )
        os.chmod(c_sh, 0o755)

        f_sh = self.work_dir / "f.sh"
        f_sh.write_text(
            "#!/bin/bash\nM=${1:-gpt-6.3-astra}\ncodex exec -m \"$M\" x\n",
            encoding="utf-8",
        )
        os.chmod(f_sh, 0o755)

        none_sh = self.work_dir / "none.sh"
        none_sh.write_text(
            "#!/bin/bash\nM=$1\ncodex exec -m \"$M\" x\n",
            encoding="utf-8",
        )
        os.chmod(none_sh, 0o755)

        braced_sh = self.work_dir / "braced.sh"
        braced_sh.write_text(
            "#!/bin/bash\ncodex exec -m \"${1}\" x\n",
            encoding="utf-8",
        )
        os.chmod(braced_sh, 0o755)

        inner_sh = self.work_dir / "inner.sh"
        inner_sh.write_text("#!/bin/bash\ncodex exec -m \"$1\" x\n", encoding="utf-8")
        os.chmod(inner_sh, 0o755)

        outer_sh = self.work_dir / "outer.sh"
        outer_sh.write_text("#!/bin/bash\nbash inner.sh\n", encoding="utf-8")
        os.chmod(outer_sh, 0o755)

        env_sh = self.work_dir / "env_only.sh"
        env_sh.write_text("#!/bin/bash\ncodex exec -m \"$MODEL\" x\n", encoding="utf-8")
        os.chmod(env_sh, 0o755)

        for cmd in (
            "bash g.sh grok-4.5 high p o",
            "./g.sh grok-4.5 high p o",
            "for g in G1 G2; do bash g.sh grok-4.5 high $PWD/$g.md o; done",
            "(setsid nohup ./g.sh grok-4.5 high p o >/dev/null 2>&1 &)",
            "bash c.sh gpt-6.3-astra high p",
            "M=gpt-6.3-astra; bash c.sh $M high p",
            "for m in gpt-6.3-astra; do bash c.sh $m high p; done",
            "for m in gpt-6-luna gpt-6.3-astra; do bash c.sh $m max p; done",
            "bash f.sh",
            "bash f.sh gpt-6.3-astra",
            "bash c.sh",
            "bash none.sh",
            "bash none.sh gpt-6.3-astra",
            "bash braced.sh",
            "source c.sh gpt-6.3-astra high p",
            ". c.sh gpt-6.3-astra high p",
            "bash outer.sh gpt-6-luna",
        ):
            with self.subTest(deny_pos=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

        for cmd in (
            "bash c.sh gpt-6-luna max p",
            "bash f.sh gpt-6-luna",
            "source c.sh gpt-6-luna max p",
            "bash env_only.sh",
        ):
            with self.subTest(allow_pos=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")

    def test_codex_strips_channel_prefix_for_entry_only(self):
        (self.codex_home / "suige-luna-max.config.toml").write_text(
            'model = "suige/gpt-6-luna"\n', encoding="utf-8"
        )
        (self.codex_home / "fh-luna-max.config.toml").write_text(
            'model = "fh/gpt-6-luna"\n', encoding="utf-8"
        )
        mp = copy.deepcopy(self.orig_models)
        mp["data"].extend([
            {
                "id": "suige/gpt-6-luna",
                "aliases": ["gpt-6-luna"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "fh/gpt-6-luna",
                "aliases": ["gpt-6-luna"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "suige/gpt-6.1-sol",
                "aliases": ["gpt-6.1-sol"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
            {
                "id": "fh/gpt-6.3-astra",
                "aliases": ["gpt-6.3-astra"],
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "ask_first"},
            },
        ])
        self.mock.models = mp

        for cmd in (
            "codex exec -p suige-luna-max x",
            "codex exec -m suige/gpt-6-luna x",
        ):
            with self.subTest(allow_codex_suige=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")

        for cmd in (
            "codex exec -p fh-luna-max x",
            "codex exec -m fh/gpt-6-luna x",
            "codex exec -m suige/gpt-6.1-sol x",
            "codex exec -m fh/gpt-6.3-astra x",
            "claude -p --model suige/haiku x",
            "claude -p --model fh/haiku x",
            "python3 llm-call.py --api cpa --model suige/gpt-6-luna",
            "python3 llm-call.py --api cpa --model fh/gpt-6-luna",
        ):
            with self.subTest(deny_chan=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")

    def test_model_verify_starts_codex_itself(self):
        script = "./mv2 local-fp --codex-bin /opt/codex --models gpt-6.1-sol --shots 6"
        encoded = base64.b64encode(script.encode()).decode()
        for cmd in (
            script,
            "/tmp/model-verify-123 local-fp -models=gpt-6-luna,gpt-6.1-sol",
            f"ssh cc-docker 'echo {encoded} | base64 -d | bash'",
            "./model-verify probe --channel fh --model gpt-6.1-sol --gateway-url http://127.0.0.1:8317",
            "model-verify local-fp --models gpt-6.2-astra",
            "mv2 local-fp -models=gpt-6.1-sol",
            "model-verify probe --channel fh --model gpt-6.1-sol --gateway-url http://127.0.0.1:8317",
        ):
            with self.subTest(deny=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {cmd}, got allow ({r})")
        for cmd in (
            "./model-verify local-fp --help",
            "model-verify local-fp --help",
            "./model-verify probe --model gpt-6.1-sol --text 1,2,3",
            "grep local-fp --models gpt-6.1-sol notes.md",
            "echo local-fp --models gpt-6.1-sol",
        ):
            with self.subTest(allow=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {r}")

    def test_codex_suige_luna_offline_consistency(self):
        (self.codex_home / "suige-luna-max.config.toml").write_text(
            'model = "suige/gpt-6-luna"\n', encoding="utf-8"
        )
        (self.codex_home / "fh-luna-max.config.toml").write_text(
            'model = "fh/gpt-6-luna"\n', encoding="utf-8"
        )
        self.mock.harnesses_status = 503
        self.mock.models_status = 503

        for cmd in (
            "codex exec -m gpt-6-luna x",
            "codex exec -m suige/gpt-6-luna x",
            "codex exec -p suige-luna-max x",
        ):
            with self.subTest(allow_offline_codex=cmd):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected offline deny for {cmd}: {r}")

        for cmd in (
            "codex exec -m fh/gpt-6-luna x",
            "codex exec -p fh-luna-max x",
            "codex exec -m suige/gpt-6.1-sol x",
            "codex exec -m suige/deepseek-flash x",
            "codex exec -m fh/gpt-6.3-astra x",
            "python3 llm-call.py --api cpa --model suige/gpt-6-luna",
            "python3 llm-call.py --api cpa --model fh/gpt-6-luna",
        ):
            with self.subTest(deny_offline_codex=cmd):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected offline deny for {cmd}, got allow ({r})")

    def test_same_command_write_shadows_existing_disk_file(self):
        f = self.work_dir / "a.sh"
        astra = "codex exec -m gpt-6.3-astra x"
        harmless = "echo hi"
        forms = {
            "var_b64": f'B=$(base64 -w0 {f}); remote_run="echo $B | base64 -d | bash"; bash -c "$remote_run"',
            "inline_b64": f'bash -c "echo $(base64 -w0 {f}) | base64 -d | bash"',
            "inline_cat": f'bash -c "$(cat {f})"',
            "var_b64_wrap": f'B=$(base64 -w0 {f}); wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"',
            "inline_b64_wrap": f'wsl-shell --cwd /tmp -c "echo $(base64 -w0 {f}) | base64 -d | bash"',
            "inline_cat_wrap": f'wsl-shell --cwd /tmp -c "$(cat {f})"',
        }

        # Disk harmless -> command overwrites with astra -> must DENY
        for name, tail in forms.items():
            f.write_text(harmless + "\n", encoding="utf-8")
            cmd = f"cat > {f} <<'EOF'\n{astra}\nEOF\n{tail}"
            with self.subTest(direction="harmless_to_astra", form=name):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {name}: {r}")

        # Disk astra -> command overwrites with harmless -> must ALLOW with 0 network calls
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        for name, tail in forms.items():
            f.write_text(astra + "\n", encoding="utf-8")
            cmd = f"cat > {f} <<'EOF'\n{harmless}\nEOF\n{tail}"
            with self.subTest(direction="astra_to_harmless", form=name):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {name}: {r}")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

        # Disk astra -> command overwrites with empty heredoc -> must ALLOW (0 net calls)
        f.write_text(astra + "\n", encoding="utf-8")
        empty_cmd = f"cat > {f} <<'EOF'\nEOF\nwsl-shell --cwd /tmp -c \"$(cat {f})\""
        denied, r = self._run_cli(empty_cmd)
        self.assertFalse(denied, f"empty heredoc should shadow disk astra: {r}")

        # Double write in same command (later write wins)
        f.write_text(astra + "\n", encoding="utf-8")
        double_cmd = (
            f"cat > {f} <<'EOF'\n{astra}\nEOF\n"
            f"cat > {f} <<'EOF'\n{harmless}\nEOF\n"
            f'wsl-shell --cwd /tmp -c "$(cat {f})"'
        )
        denied, r = self._run_cli(double_cmd)
        self.assertFalse(denied, f"later write should win: {r}")

        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

        # printf overwrite harmless disk -> astra -> must DENY
        f.write_text(harmless + "\n", encoding="utf-8")
        printf_cmd = f"printf '%s\\n' '{astra}' > {f}; wsl-shell --cwd /tmp -c \"$(cat {f})\""
        denied, r = self._run_cli(printf_cmd)
        self.assertTrue(denied, f"printf overwrite with astra should deny: {r}")

    def test_heredoc_inside_command_substitution(self):
        astra = "codex exec -m gpt-6.3-astra x"
        ps_grep = "ps -eo pid,args | grep -E 'claude|codex|tmux' | grep -v grep"

        # 5 exact cases (generic remote name host-a) + edge cases
        deny_cases = {
            "b64_hd": (
                f"B=$(base64 -w0 <<'EOF'\n{astra}\nEOF\n); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "cat_pipe_b64_hd": (
                f"B=$(cat <<'EOF' | base64 -w0\n{astra}\nEOF\n); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "s_printf_b64_hd": (
                f"S=$(cat <<'EOF'\n{astra}\nEOF\n); "
                "B=$(printf '%s' \"$S\" | base64 -w0); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "inline_cat_hd": (
                f'wsl-shell --cwd /tmp -c "$(cat <<\'EOF\'\n{astra}\nEOF\n)"'
            ),
            "remote_write_astra": (
                f"B=$(base64 -w0 <<'EOF'\n{astra}\nEOF\n)\n"
                "wsl-shell --cwd /tmp -c \"ssh host-a 'echo $B | base64 -d > /tmp/d.sh && bash /tmp/d.sh'\""
            ),
            "dquote_delim": (
                f'B=$(base64 -w0 <<"EOF"\n{astra}\nEOF\n); '
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "unquoted_delim": (
                f"B=$(base64 -w0 <<EOF\n{astra}\nEOF\n); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "strip_tabs_delim": (
                f"B=$(base64 -w0 <<-'EOF'\n\t{astra}\n\tEOF\n); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "quotes_and_paren_in_body": (
                "B=$(base64 -w0 <<'EOF'\n"
                "echo \"it's ) ok\"\n"
                f"{astra}\n"
                "EOF\n); "
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "echo_s_pipe_b64": (
                f"S=$(cat <<'EOF'\n{astra}\nEOF\n); "
                'B=$(echo "$S" | base64 -w0); '
                'wsl-shell --cwd /tmp -c "echo $B | base64 -d | bash"'
            ),
            "direct_exec_in_subst": f"X=$({astra})",
            "hd_then_cmd_in_subst": (
                "B=$(cat <<'EOF'\n"
                "echo hi\n"
                "EOF\n"
                "codex exec -m gpt-6.3-astra hi)"
            ),
        }
        for name, cmd in deny_cases.items():
            with self.subTest(deny_hd=name):
                denied, r = self._run_cli(cmd)
                self.assertTrue(denied, f"expected deny for {name}, got allow ({r})")

        # Case 5 (ps | grep false positive fix) + safe heredoc cases -> ALLOW with 0 network calls
        self.mock.harnesses_calls = 0
        self.mock.models_calls = 0
        self.mock.jev_calls = 0
        allow_cases = {
            "remote_write_ps_grep": (
                f"B=$(base64 -w0 <<'EOF'\n{ps_grep}\nEOF\n)\n"
                "wsl-shell --cwd /tmp -c \"ssh host-a 'echo $B | base64 -d > /tmp/d.sh && bash /tmp/d.sh'\""
            ),
            "inline_cat_hd_safe": (
                'wsl-shell --cwd /tmp -c "$(cat <<\'EOF\'\necho hi\nEOF\n)"'
            ),
            "unused_data_heredoc": (
                f"S=$(cat <<'EOF'\n{astra}\nEOF\n)\n"
                'echo "$S" > /tmp/notes.txt'
            ),
        }
        for name, cmd in allow_cases.items():
            with self.subTest(allow_hd=name):
                denied, r = self._run_cli(cmd)
                self.assertFalse(denied, f"unexpected deny for {name}: {r}")
        self.assertEqual(self.mock.harnesses_calls, 0)
        self.assertEqual(self.mock.models_calls, 0)
        self.assertEqual(self.mock.jev_calls, 0)

    def test_models_not_allowed_does_not_hard_block_native_codex(self):
        """When /tools-status/models marks codex API models not_allowed, native codex must follow harness policy."""
        mp = copy.deepcopy(self.orig_models)
        _override_ids = {"suige/gpt-6-luna", "suige/gpt-6.3-astra", "fh/gpt-6-luna", "fh/gpt-6.3-astra", "gpt-6-luna", "gpt-6.3-astra"}
        mp["data"] = [x for x in mp.get("data", []) if x.get("id") not in _override_ids]
        for mid, als in (
            ("suige/gpt-6-luna", ["gpt-6-luna", "luna"]),
            ("suige/gpt-6.3-astra", ["gpt-6.3-astra", "astra"]),
            ("fh/gpt-6-luna", ["gpt-6-luna", "luna"]),
            ("fh/gpt-6.3-astra", ["gpt-6.3-astra", "astra"]),
            ("gpt-6-luna", ["luna"]),
            ("gpt-6.3-astra", ["astra"]),
        ):
            mp["data"].append({
                "id": mid,
                "aliases": als,
                "status": "ok",
                "usage_policy": {"billing": "paid", "use": "not_allowed"},
                "note": "use native codex client",
            })
        self.mock.models = mp

        def _run_with_tp(cmd, tp):
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "transcript_path": str(tp),
                "cwd": str(self.work_dir),
            }
            proc = subprocess.run(
                [sys.executable, "-B", str(CLI_HOOK_PY), "--harness", "claude"],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True, text=True, timeout=15, env=self.env, cwd=str(self.work_dir),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout.strip()
            if not out:
                return False, ""
            hso = json.loads(out)["hookSpecificOutput"]
            return hso.get("permissionDecision") == "deny", hso.get("permissionDecisionReason", "")

        # 1) gpt-6-luna via native codex uses harness direct policy -> ALLOW without approval
        for cmd in (
            "codex exec -m gpt-6-luna hello",
            "codex exec -m suige/gpt-6-luna hello",
        ):
            with self.subTest(allow_luna=cmd):
                denied, reason = _run_with_tp(cmd, self.empty_tp)
                self.assertFalse(denied, f"unexpected deny for {cmd}: {reason}")

        # 2) gpt-6.3-astra / fh/gpt-6.3-astra / suige/gpt-6.3-astra behave as ask_first (never hard-blocked)
        tp_astra = self.td / "approve_astra_exact.jsonl"
        tp_astra.write_text(
            json.dumps({
                "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20),
                "message": {"role": "user", "content": "同意用 gpt-6.3-astra"},
            }) + "\n",
            encoding="utf-8",
        )
        tp_fh_astra = self.td / "approve_fh_astra_exact.jsonl"
        tp_fh_astra.write_text(
            json.dumps({
                "type": "user", "origin": {"kind": "human"}, "timestamp": _iso_offset(-20),
                "message": {"role": "user", "content": "同意用 fh/gpt-6.3-astra"},
            }) + "\n",
            encoding="utf-8",
        )
        for cmd, tp_ok in (
            ("codex exec -m gpt-6.3-astra hello", tp_astra),
            ("codex exec -m suige/gpt-6.3-astra hello", tp_astra),
            ("codex exec -m fh/gpt-6.3-astra hello", tp_fh_astra),
            ("codex exec -m fh/gpt-6.3-astra hello", tp_astra),
        ):
            with self.subTest(ask_first_codex=cmd, tp=tp_ok.name):
                denied_no_app, _ = _run_with_tp(cmd, self.empty_tp)
                self.assertTrue(denied_no_app, f"expected ask_first deny without approval for {cmd}")
                denied_with_app, reason_app = _run_with_tp(cmd, tp_ok)
                self.assertFalse(denied_with_app, f"not_allowed leaked into native codex for {cmd}: {reason_app}")

        # 3) Verified: direct API hard-block in llm-call.py is covered in test_philosophy_guards.py


if __name__ == "__main__":
    unittest.main(verbosity=2)
