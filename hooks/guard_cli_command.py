#!/usr/bin/env python3
"""PreToolUse gate for Claude Code & AGY: intercept unapproved ask_first CLI/API invocations.

Covers:
- Claude Code: Bash, mcp__plugin_wsl-bridge_wsl-bridge__bash, mcp__wsl-bridge__bash
- AGY: run_command, call_mcp_tool (wsl-bridge bash only; NEVER touches invoke_subagent)

Design invariants:
- Fast-path ordinary commands (ls, git status, etc.) before importing heavy modules.
- Zero false positives on non-executing mentions (grep, git commit -m, cat, --help, write-only heredocs).
- Unwraps wsl-shell, ssh, wsl-bridge MCP bash, env/nohup/timeout/exec, bash -c,
  single-command write-script-then-execute, base64-decode-and-execute, and local regular scripts
  (skipping /data/ and /shared/ FUSE paths, capped at 256 KiB).
- Fail-closed once an ask_first invocation is confirmed and transcript is missing/unreadable/unapproved.
- Zero environment bypass switches; sanitized audit logging on allow.
"""

import json
import os
import re
import sys

# Ultra-light fast-path trigger: avoid importing shlex/base64/pathlib/sqlite3/urllib for ordinary commands.
_FAST_TRIGGER_RE = re.compile(
    r"(?:codex|agy|claude|grok|dsh|llm-call|wsl-shell|\bssh\b|\bbase64\b|\bsource\b|"
    r"(?:^|[\s;|&(])(?:sh|bash|zsh|dash|python3?|env)\b|"
    r"(?:^|[\s;|&(])\.(?:\s|/)|\./)",
    re.I,
)


def _detect_harness(argv, data):
    for i, tok in enumerate(argv):
        if tok == "--harness" and i + 1 < len(argv):
            return argv[i + 1].strip().casefold()
        if tok.startswith("--harness="):
            return tok.split("=", 1)[1].strip().casefold()
    if isinstance(data, dict) and ("toolCall" in data or "conversationId" in data):
        return "agy"
    return "claude"


def _emit_allow(harness):
    if harness == "agy":
        sys.stdout.write("{}\n")
    return 0


def _emit_deny(harness, reason):
    if harness == "agy":
        sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False) + "\n")
    else:
        payload = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0


def _extract_command_and_host(data, harness):
    """Return (command_str_or_None, default_host_or_None, is_supported_tool)."""
    if harness == "agy":
        tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else None
        if tc is not None:
            tool = str(tc.get("name") or "")
            args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        else:
            tool = str(data.get("tool_name") or "")
            args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}

        if tool == "run_command":
            cmd = args.get("CommandLine")
            if not isinstance(cmd, str):
                cmd = args.get("command")
            return (cmd if isinstance(cmd, str) else None), None, True

        if tool == "call_mcp_tool":
            srv = str(args.get("ServerName") or "").strip().strip('"').casefold()
            mtool = str(args.get("ToolName") or "").strip().strip('"').casefold()
            if "wsl-bridge" not in srv or mtool != "bash":
                return None, None, False
            raw_margs = args.get("Arguments")
            margs = {}
            if isinstance(raw_margs, dict):
                margs = raw_margs
            elif isinstance(raw_margs, str) and raw_margs.strip():
                try:
                    parsed = json.loads(raw_margs)
                    if isinstance(parsed, dict):
                        margs = parsed
                except ValueError:
                    return None, None, False
            cmd = margs.get("CommandLine")
            if not isinstance(cmd, str):
                cmd = margs.get("command")
            return (cmd if isinstance(cmd, str) else None), "wsl", True

        return None, None, False

    # Claude Code
    tool = str(data.get("tool_name") or "")
    tinput = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    if tool == "Bash":
        cmd = tinput.get("command")
        return (cmd if isinstance(cmd, str) else None), None, True
    if tool in ("mcp__plugin_wsl-bridge_wsl-bridge__bash", "mcp__wsl-bridge__bash"):
        cmd = tinput.get("CommandLine")
        if not isinstance(cmd, str):
            cmd = tinput.get("command")
        return (cmd if isinstance(cmd, str) else None), "wsl", True
    return None, None, False


def _fast_main():
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            harness = _detect_harness(sys.argv[1:], None)
            return _emit_allow(harness)
        data = json.loads(raw)
        if not isinstance(data, dict):
            harness = _detect_harness(sys.argv[1:], None)
            return _emit_allow(harness)
        harness = _detect_harness(sys.argv[1:], data)
        cmd, default_host, supported = _extract_command_and_host(data, harness)
        if not supported or not cmd or not cmd.strip():
            return _emit_allow(harness)
        if not _FAST_TRIGGER_RE.search(cmd):
            return _emit_allow(harness)
        return _slow_main(data, harness, cmd, default_host)
    except Exception:
        harness = _detect_harness(sys.argv[1:], None)
        return _emit_allow(harness)


# ---------------------------------------------------------------------------
# Heavy inspection path (loaded lazily ONLY after fast-path trigger matches)
# ---------------------------------------------------------------------------

def _slow_main(data, harness, cmd, default_host):
    import base64
    from pathlib import Path
    import socket

    scripts_dir = Path(__file__).resolve().parent.parent / "skills" / "calling-models" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    from _approval_guard import (
        append_approval_audit,
        classify_expensive_family,
        normalize_for_match,
        normalize_key,
        verify_transcript_approval,
    )

    MAX_SCRIPT_BYTES = 262144
    MAX_DEPTH = 4
    STATUS_TIMEOUT = 1.5

    NON_EXEC_CMDS = {
        "grep", "rg", "egrep", "fgrep", "git", "cat", "head", "tail", "less", "more",
        "sed", "awk", "wc", "ls", "find", "stat", "file", "which", "type", "man",
        "echo", "printf", "tee", "mkdir", "rm", "mv", "cp", "chmod", "chown", "touch",
        "diff", "jq", "sort", "uniq", "gh", "cut", "tr", "dirname", "basename", "realpath",
        "readlink", "date", "pwd", "true", "false", "test", "[", "[[", "sleep", "kill",
        "pkill", "ps", "du", "df", "tar", "gzip", "gunzip", "zip", "unzip", "curl", "wget",
        "scp", "rsync", "cd", "export", "unset", "alias", "unalias", "history", "exit",
    }
    SHELL_CMDS = {"bash", "sh", "zsh", "dash"}
    PYTHON_CMDS = {"python", "python3"}
    WRAPPER_SKIP_WITH_ARG = {
        "timeout": {"-k", "--kill-after", "-s", "--signal"},
        "nice": {"-n", "--adjustment"},
        "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    }
    SSH_OPTS_WITH_ARG = {
        "-i", "-p", "-o", "-F", "-l", "-J", "-W", "-L", "-R", "-D",
        "-c", "-E", "-S", "-b", "-B", "-e", "-I", "-m", "-O", "-Q", "-w",
    }
    NON_INVOKE_SUBCMDS = {
        "codex": {"login", "logout", "mcp", "mcp-server", "features", "completion", "plugin", "help", "version", "app-server", "debug", "cloud", "sandbox", "execpolicy", "apply", "status", "whoami"},
        "codex-api": {"login", "logout", "mcp", "mcp-server", "features", "completion", "plugin", "help", "version", "sandbox", "execpolicy", "apply", "status", "whoami"},
        "agy": {"models", "plugin", "auth", "login", "logout", "version", "help", "status", "config", "mcp", "list", "conversations", "update", "whoami"},
        "agy-min": {"models", "plugin", "auth", "login", "logout", "version", "help", "status", "config", "mcp", "list", "conversations", "update", "whoami"},
        "claude": {"plugin", "mcp", "config", "doctor", "update", "login", "logout", "models", "versions", "rollback", "help", "auth", "setup-token", "install", "migrate-installer", "status", "whoami"},
        "claude_old": {"plugin", "mcp", "config", "doctor", "update", "login", "logout", "models", "versions", "rollback", "help", "auth", "setup-token", "install", "migrate-installer", "status", "whoami"},
        "claude-old": {"plugin", "mcp", "config", "doctor", "update", "login", "logout", "models", "versions", "rollback", "help", "auth", "setup-token", "install", "migrate-installer", "status", "whoami"},
        "grok": {"plugin", "auth", "login", "logout", "help", "version", "config", "models"},
    }
    GATED_MODEL_PREFIXES = (
        "yf/", "wb/", "suige/", "fh/", "zzz/",
        "auto-interactive/", "auto-batch/",
    )
    ASK_FIRST_APIS = {"cpa-suige", "cpa-fh", "cpa-zzz", "cpa-auto-interactive", "cpa-auto-batch"}

    _status_cache = {
        "harnesses": None,
        "models": None,
        "harnesses_loaded": False,
        "models_loaded": False,
        "alias_map": None,
        "alias_map_loaded": False,
        "local_host": None,
    }

    def _get_harnesses_payload():
        if _status_cache["harnesses_loaded"]:
            return _status_cache["harnesses"]
        _status_cache["harnesses_loaded"] = True
        try:
            import routes
            payload, _meta = routes.fetch_status_endpoint("harnesses", timeout=STATUS_TIMEOUT)
            _status_cache["harnesses"] = payload
        except Exception:
            _status_cache["harnesses"] = None
        return _status_cache["harnesses"]

    def _get_models_payload():
        if _status_cache["models_loaded"]:
            return _status_cache["models"]
        _status_cache["models_loaded"] = True
        try:
            import routes
            payload, _meta = routes.fetch_status_endpoint("models", timeout=STATUS_TIMEOUT)
            _status_cache["models"] = payload
        except Exception:
            _status_cache["models"] = None
        return _status_cache["models"]

    def _get_host_alias_map():
        if _status_cache["alias_map_loaded"]:
            return _status_cache["alias_map"]
        _status_cache["alias_map_loaded"] = True
        mapping = {}
        hp = _get_harnesses_payload()
        if isinstance(hp, dict) and isinstance(hp.get("host_aliases"), dict):
            for k, v in hp["host_aliases"].items():
                if not isinstance(k, str) or not k.strip():
                    continue
                k_low = k.strip().casefold()
                if isinstance(v, list):
                    # Primary /tools-status/harnesses format: {canonical: [alias1, alias2, ...]}
                    mapping[k_low] = k_low
                    for alias in v:
                        if isinstance(alias, str) and alias.strip():
                            mapping[alias.strip().casefold()] = k_low
                elif isinstance(v, str) and v.strip():
                    # Alternate format: {alias: canonical}
                    c_low = v.strip().casefold()
                    mapping[k_low] = c_low
                    mapping.setdefault(c_low, c_low)
        _status_cache["alias_map"] = mapping
        return mapping

    def _alias_lookup(raw_val, amap):
        h = str(raw_val or "").strip()
        if not h:
            return ""
        if "@" in h:
            h = h.rsplit("@", 1)[1].strip()
        h_low = h.casefold()
        if h_low in amap:
            return amap[h_low]
        short = h_low.split(".", 1)[0]
        if short in amap:
            return amap[short]
        return h_low

    def _known_harnesses_hosts(amap):
        known = set(amap.values())
        hp = _get_harnesses_payload()
        if isinstance(hp, dict) and isinstance(hp.get("harnesses"), list):
            for item in hp["harnesses"]:
                if isinstance(item, dict) and isinstance(item.get("host"), str) and item["host"].strip():
                    h_low = item["host"].strip().casefold()
                    known.add(amap.get(h_low, h_low))
        return known

    def _detect_local_host():
        if _status_cache["local_host"] is not None:
            return _status_cache["local_host"]
        amap = _get_host_alias_map()
        resolved = ""
        # 1. Explicit AGENTS_HOST
        env_host = os.environ.get("AGENTS_HOST", "").strip()
        if env_host:
            resolved = _alias_lookup(env_host, amap)
        # 2. CLAUDE_INSTANCE_NAME
        if not resolved:
            inst_host = os.environ.get("CLAUDE_INSTANCE_NAME", "").strip()
            if inst_host:
                resolved = _alias_lookup(inst_host, amap)
        # 3. socket.gethostname() full & short name against host_aliases
        try:
            raw_host = socket.gethostname().strip()
        except OSError:
            raw_host = ""
        if not resolved and raw_host:
            raw_low = raw_host.casefold()
            if raw_low in amap:
                resolved = amap[raw_low]
            else:
                short = raw_low.split(".", 1)[0]
                if short in amap:
                    resolved = amap[short]
        # 4. Platform heuristics (dynamic, zero hardcoded private machine names)
        known = _known_harnesses_hosts(amap) if not resolved else set()
        if not resolved and sys.platform == "darwin":
            for cand in ("darwin", "mac", "macos"):
                if cand in amap:
                    resolved = amap[cand]
                    break
            if not resolved:
                for kh in sorted(known):
                    if re.match(r"^(?:darwin|mac(?:os|mini|book|studio|pro)?)(?:$|[-_0-9])", kh):
                        resolved = kh
                        break
        if not resolved:
            try:
                proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
                if "microsoft" in proc_ver.casefold():
                    resolved = amap.get("wsl", "wsl")
            except OSError:
                pass
        # 5. Home directory basename matched dynamically against host_aliases / harnesses[].host
        if not resolved:
            try:
                home_name = Path.home().name.strip().casefold()
            except Exception:
                home_name = ""
            if home_name:
                if home_name in amap:
                    resolved = amap[home_name]
                elif home_name in known:
                    resolved = home_name
        # 6. Fallback to short hostname
        if not resolved:
            resolved = raw_host.split(".", 1)[0].casefold() if raw_host else "unknown"
        _status_cache["local_host"] = resolved
        return resolved

    def _normalize_host(raw_host):
        if not raw_host or not str(raw_host).strip():
            return _detect_local_host()
        return _alias_lookup(raw_host, _get_host_alias_map())

    def _is_fuse_path(path_str):
        norm = os.path.normpath(str(path_str or ""))
        return norm == "/data" or norm.startswith("/data/") or norm == "/shared" or norm.startswith("/shared/")

    def _safe_read_local_script(path_str, cwd):
        if not path_str or path_str.startswith("-"):
            return None
        p = os.path.expanduser(path_str)
        if not os.path.isabs(p) and cwd:
            p = os.path.join(cwd, p)
        if _is_fuse_path(p):
            return None
        try:
            real = os.path.realpath(p)
            if _is_fuse_path(real):
                return None
            st = os.stat(real)
            if not os.path.isfile(real) or st.st_size > MAX_SCRIPT_BYTES:
                return None
            # Reject FIFOs / sockets / devices
            import stat as _stat
            if not _stat.S_ISREG(st.st_mode):
                return None
            with open(real, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read(MAX_SCRIPT_BYTES)
        except OSError:
            return None

    def _try_decode_base64(text):
        s = re.sub(r"\s+", "", str(text or ""))
        if len(s) < 4:
            return None
        try:
            pad = (-len(s)) % 4
            raw = base64.b64decode(s + ("=" * pad), validate=True)
            decoded = raw.decode("utf-8", errors="replace")
            if decoded and any(ch.isprintable() or ch in "\n\r\t" for ch in decoded):
                return decoded
        except Exception:
            return None
        return None

    def _extract_command_substitutions(text):
        """Extract $(...) and `...` bodies respecting single quotes."""
        subs = []
        n = len(text)
        i = 0
        in_sq = False
        while i < n:
            ch = text[i]
            if ch == "\\" and not in_sq and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq = not in_sq
                i += 1
                continue
            if not in_sq and ch == "$" and i + 1 < n and text[i + 1] == "(":
                # Skip arithmetic $((...))
                if i + 2 < n and text[i + 2] == "(":
                    i += 3
                    continue
                depth = 1
                j = i + 2
                sq2 = False
                dq2 = False
                while j < n and depth > 0:
                    c2 = text[j]
                    if c2 == "\\" and not sq2 and j + 1 < n:
                        j += 2
                        continue
                    if c2 == "'" and not dq2:
                        sq2 = not sq2
                    elif c2 == '"' and not sq2:
                        dq2 = not dq2
                    elif not sq2 and not dq2:
                        if c2 == "(":
                            depth += 1
                        elif c2 == ")":
                            depth -= 1
                    j += 1
                if depth == 0:
                    subs.append(text[i + 2 : j - 1])
                    i = j
                    continue
            if not in_sq and ch == "`":
                j = i + 1
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == "`":
                        break
                    j += 1
                if j < n:
                    subs.append(text[i + 1 : j])
                    i = j + 1
                    continue
            i += 1
        return subs

    def _parse_shell_segments(script_text):
        """Parse script into list of pipelines; each pipeline is list of dicts:
        {tokens: [...], redirects: [(op, target)], heredoc: str|None, sep: str}
        """
        pipelines = []
        cur_pipeline = []
        cur_tokens = []
        cur_redirects = []
        pending_heredocs = []  # list of (delim, strip_tabs, seg_dict)
        cur_tok = []
        has_tok = False
        in_sq = False
        in_dq = False
        i = 0
        n = len(script_text)

        def _flush_tok():
            nonlocal cur_tok, has_tok
            if has_tok:
                cur_tokens.append("".join(cur_tok))
                cur_tok = []
                has_tok = False

        def _flush_seg(sep):
            nonlocal cur_tokens, cur_redirects, cur_pipeline
            _flush_tok()
            # Pull redirections out of tokens (stored as marker pairs)
            seg = {"tokens": cur_tokens, "redirects": cur_redirects, "heredoc": None}
            cur_tokens = []
            cur_redirects = []
            if seg["tokens"] or seg["redirects"]:
                cur_pipeline.append(seg)
            if sep != "|":
                if cur_pipeline:
                    pipelines.append(cur_pipeline)
                    cur_pipeline = []
            return seg

        def _consume_redirect(op, idx):
            # skip spaces
            j = idx
            while j < n and script_text[j] in " \t":
                j += 1
            word = []
            sq = False
            dq = False
            quoted = False
            while j < n:
                c = script_text[j]
                if c == "\\" and not sq and j + 1 < n:
                    word.append(script_text[j + 1])
                    quoted = True
                    j += 2
                    continue
                if c == "'" and not dq:
                    sq = not sq
                    quoted = True
                    j += 1
                    continue
                if c == '"' and not sq:
                    dq = not dq
                    quoted = True
                    j += 1
                    continue
                if not sq and not dq and c in " \t\r\n;|&<>":
                    break
                word.append(c)
                j += 1
            return "".join(word), quoted, j

        while i < n:
            ch = script_text[i]
            if in_sq:
                if ch == "'":
                    in_sq = False
                else:
                    cur_tok.append(ch)
                i += 1
                continue
            if in_dq:
                if ch == "\\" and i + 1 < n:
                    nxt = script_text[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in '"\\$`':
                        cur_tok.append(nxt)
                    else:
                        cur_tok.append("\\" + nxt)
                    i += 2
                    continue
                if ch == '"':
                    in_dq = False
                else:
                    cur_tok.append(ch)
                i += 1
                continue

            # Outside quotes
            if ch == "#":
                if not has_tok:
                    while i < n and script_text[i] != "\n":
                        i += 1
                    continue
                cur_tok.append(ch)
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                if script_text[i + 1] == "\n":
                    i += 2
                    continue
                has_tok = True
                cur_tok.append(script_text[i + 1])
                i += 2
                continue
            if ch == "'":
                has_tok = True
                in_sq = True
                i += 1
                continue
            if ch == '"':
                has_tok = True
                in_dq = True
                i += 1
                continue
            if ch in " \t\r":
                _flush_tok()
                i += 1
                continue
            if ch == "\n":
                seg = _flush_seg("\n")
                i += 1
                if pending_heredocs:
                    queue = list(pending_heredocs)
                    pending_heredocs.clear()
                    for delim, strip_tabs, target_seg in queue:
                        body_lines = []
                        while i < n:
                            nl = script_text.find("\n", i)
                            if nl == -1:
                                line = script_text[i:]
                                i = n
                            else:
                                line = script_text[i:nl]
                                i = nl + 1
                            cmp_line = line.lstrip("\t") if strip_tabs else line
                            if cmp_line == delim:
                                break
                            body_lines.append(cmp_line if strip_tabs else line)
                        body = "\n".join(body_lines)
                        if target_seg is not None:
                            target_seg["heredoc"] = body
                continue
            if ch == ";":
                _flush_seg(";")
                i += 1
                continue
            if ch == "|":
                if i + 1 < n and script_text[i + 1] == "|":
                    _flush_seg("||")
                    i += 2
                else:
                    _flush_seg("|")
                    i += 1
                continue
            if ch == "&":
                if i + 1 < n and script_text[i + 1] == "&":
                    _flush_seg("&&")
                    i += 2
                else:
                    _flush_seg("&")
                    i += 1
                continue
            if ch == "<":
                if i + 1 < n and script_text[i + 1] == "<":
                    _flush_tok()
                    strip_tabs = False
                    j = i + 2
                    if j < n and script_text[j] == "-":
                        strip_tabs = True
                        j += 1
                    delim, _quoted, j = _consume_redirect("<<", j)
                    if delim and not (i + 2 < n and script_text[i + 2] == "<"):
                        # Create placeholder seg reference
                        seg_ref = {"tokens": cur_tokens, "redirects": cur_redirects, "heredoc": None}
                        # Link to actual seg when flushed via mutable container
                        holder = {"heredoc": None}
                        cur_redirects.append(("<<", holder))
                        pending_heredocs.append((delim, strip_tabs, holder))
                        i = j
                        continue
                    i = j
                    continue
                _flush_tok()
                target, _quoted, j = _consume_redirect("<", i + 1)
                cur_redirects.append(("<", target))
                i = j
                continue
            if ch == ">":
                # Drop leading numeric fd like 2> or 1>
                if has_tok and "".join(cur_tok).isdigit():
                    cur_tok = []
                    has_tok = False
                else:
                    _flush_tok()
                op = ">"
                j = i + 1
                if j < n and script_text[j] == ">":
                    op = ">>"
                    j += 1
                if j < n and script_text[j] == "&":
                    # 2>&1 redirection
                    while j < n and script_text[j] not in " \t\r\n;|&":
                        j += 1
                    i = j
                    continue
                target, _quoted, j = _consume_redirect(op, j)
                if target:
                    cur_redirects.append((op, target))
                i = j
                continue

            has_tok = True
            cur_tok.append(ch)
            i += 1

        _flush_seg("")
        # Resolve heredoc holders onto segment dict
        for pipe in pipelines:
            for seg in pipe:
                for op, val in seg["redirects"]:
                    if op == "<<" and isinstance(val, dict) and val.get("heredoc") is not None:
                        seg["heredoc"] = val["heredoc"]
        return pipelines

    def _strip_wrappers(tokens):
        """Strip env/nohup/timeout/nice/stdbuf/command/exec prefixes and capture inline env vars."""
        env_vars = {}
        i = 0
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
                k, v = tok.split("=", 1)
                env_vars[k] = v
                i += 1
                continue
            base = os.path.basename(tok)
            if base == "env":
                i += 1
                while i < n:
                    t = tokens[i]
                    if t == "--":
                        i += 1
                        break
                    if t in ("-u", "-C", "-S"):
                        i += 2
                        continue
                    if t.startswith("-"):
                        i += 1
                        continue
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
                        k, v = t.split("=", 1)
                        env_vars[k] = v
                        i += 1
                        continue
                    break
                continue
            if base in ("nohup", "command", "exec", "time", "builtin"):
                i += 1
                while i < n and tokens[i].startswith("-") and tokens[i] != "--":
                    i += 1
                if i < n and tokens[i] == "--":
                    i += 1
                continue
            if base in WRAPPER_SKIP_WITH_ARG:
                opts = WRAPPER_SKIP_WITH_ARG[base]
                i += 1
                while i < n and tokens[i].startswith("-") and tokens[i] != "--":
                    if tokens[i] in opts:
                        i += 2
                    else:
                        i += 1
                if i < n and tokens[i] == "--":
                    i += 1
                if base == "timeout" and i < n:
                    i += 1  # skip duration
                continue
            break
        return tokens[i:], env_vars

    def _norm_script_path(path_str, cwd):
        p = os.path.expanduser(str(path_str or "").strip())
        if not p:
            return ""
        if not os.path.isabs(p) and cwd:
            p = os.path.join(cwd, p)
        return os.path.normpath(p)

    def _read_written_or_local(path_str, written_files, cwd, target_host_is_local):
        np = _norm_script_path(path_str, cwd)
        if np in written_files:
            return written_files[np]
        if path_str in written_files:
            return written_files[path_str]
        if target_host_is_local:
            return _safe_read_local_script(path_str, cwd)
        return None

    def _extract_python_inline_payloads(code):
        """Return list of (kind, content) from python -c inline code or .py script.

        Uses ast.parse first (with regex fallback on SyntaxError) so harmless literals
        in print()/assert/docstrings/comments never cause false positives.
        Only treats b64decode(...) as exec_shell when code also performs execution.
        """
        import ast
        import shlex

        payloads = []
        try:
            tree = ast.parse(code)
        except SyntaxError:
            # Regex fallback for incomplete/malformed snippets
            for m in re.finditer(
                r"""open\(\s*(['"])([^'"]+)\1\s*,\s*['"][wa]b?['"]\s*\)\s*\.write\(\s*(['"])(.*?)\3\s*\)""",
                code,
                re.S,
            ):
                payloads.append(("write_file", (m.group(2), m.group(4))))
            has_exec_call = bool(re.search(r"\b(?:subprocess|os\.system|os\.popen|os\.exec\w*|exec|eval|check_output|Popen)\s*\(", code))
            if has_exec_call:
                for m in re.finditer(r"""b64decode\(\s*b?(['"])([A-Za-z0-9+/=\s]{8,})\1\s*\)""", code):
                    dec = _try_decode_base64(m.group(2))
                    if dec:
                        payloads.append(("exec_shell", dec))
                for m in re.finditer(r"""(?:system|popen|run|call|check_call|check_output|Popen)\(\s*(['"])(.*?)\1""", code, re.S):
                    payloads.append(("exec_shell", m.group(2)))
                for m in re.finditer(r"""(?:run|call|check_call|check_output|Popen)\(\s*\[([^\]]+)\]""", code, re.S):
                    items = re.findall(r"""(['"])((?:\\.|(?!\1).)*)\1""", m.group(1))
                    if items:
                        payloads.append(("exec_shell", " ".join(shlex.quote(val) for _, val in items)))
            return payloads

        exec_attr_names = {
            "system", "popen", "run", "call", "check_call", "check_output", "Popen",
            "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
        }
        exec_bare_names = {"exec", "eval", "run", "call", "check_call", "check_output", "Popen", "system", "popen"}
        has_exec_call = False
        b64_decoded_candidates = []

        def _call_name(func):
            if isinstance(func, ast.Attribute):
                return func.attr
            if isinstance(func, ast.Name):
                return func.id
            return ""

        def _const_str(node):
            if isinstance(node, ast.Constant):
                if isinstance(node.value, str):
                    return node.value
                if isinstance(node.value, bytes):
                    return node.value.decode("utf-8", errors="replace")
            return None

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            cname = _call_name(node.func)
            # 1. open(path, 'w'|'a'...).write(literal)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "write"
                and isinstance(node.func.value, ast.Call)
                and _call_name(node.func.value.func) == "open"
                and len(node.func.value.args) >= 2
                and len(node.args) >= 1
            ):
                p_val = _const_str(node.func.value.args[0])
                mode_val = _const_str(node.func.value.args[1])
                body_val = _const_str(node.args[0])
                if p_val and mode_val and any(ch in mode_val for ch in "wa") and body_val is not None:
                    payloads.append(("write_file", (p_val, body_val)))
            # 2. Track b64decode literals (emitted ONLY if an exec call exists in AST)
            if cname == "b64decode" and node.args:
                b64_val = _const_str(node.args[0])
                if b64_val:
                    dec = _try_decode_base64(b64_val)
                    if dec:
                        b64_decoded_candidates.append(dec)
            # 3. Actual execution calls (subprocess/os.system/os.popen/exec/eval)
            is_exec_node = False
            if isinstance(node.func, ast.Attribute) and cname in exec_attr_names:
                val = node.func.value
                owner = val.id if isinstance(val, ast.Name) else ""
                if owner in ("subprocess", "os", "sp") or cname in ("check_output", "check_call", "Popen"):
                    is_exec_node = True
            elif isinstance(node.func, ast.Name) and cname in exec_bare_names:
                is_exec_node = True
            if is_exec_node:
                has_exec_call = True
                if node.args:
                    arg0 = node.args[0]
                    sval = _const_str(arg0)
                    if sval is not None:
                        payloads.append(("exec_shell", sval))
                    elif isinstance(arg0, (ast.List, ast.Tuple)):
                        items = [_const_str(el) for el in arg0.elts]
                        if items and all(isinstance(x, str) for x in items):
                            payloads.append(("exec_shell", " ".join(shlex.quote(x) for x in items)))

        if has_exec_call:
            for dec in b64_decoded_candidates:
                payloads.append(("exec_shell", dec))
        return payloads

    def _find_resumed_session_model(prog, session_id):
        """Best-effort local lookup of the model used by a resumed codex/agy/claude session."""
        sid = str(session_id or "").strip()
        if not sid:
            return None
        home = os.path.expanduser("~")
        if prog == "codex":
            root = os.path.join(home, ".codex", "sessions")
            if not os.path.isdir(root) or _is_fuse_path(os.path.realpath(root)):
                return None
            for dirpath, _dn, fns in os.walk(root):
                for fn in fns:
                    if fn.endswith(".jsonl") and sid in fn:
                        fp = os.path.join(dirpath, fn)
                        try:
                            with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                                for line in fh:
                                    if "turn_context" not in line:
                                        continue
                                    obj = json.loads(line)
                                    if obj.get("type") == "turn_context":
                                        m = (obj.get("payload") or {}).get("model")
                                        if isinstance(m, str) and m.strip():
                                            return m.strip()
                        except Exception:
                            return None
        elif prog in ("agy", "agy-min"):
            fp = os.path.join(home, ".gemini", "antigravity-cli", "brain", sid, ".system_generated", "logs", "transcript.jsonl")
            if os.path.isfile(fp):
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            if "PLANNER_RESPONSE" not in line:
                                continue
                            obj = json.loads(line)
                            m = obj.get("model")
                            if isinstance(m, str) and m.strip():
                                return m.strip()
                except Exception:
                    return None
        elif prog in ("claude", "claude_old", "claude-old"):
            root = os.path.join(home, ".claude", "projects")
            if not os.path.isdir(root) or _is_fuse_path(os.path.realpath(root)):
                return None
            for dirpath, _dn, fns in os.walk(root):
                if f"{sid}.jsonl" in fns:
                    fp = os.path.join(dirpath, f"{sid}.jsonl")
                    try:
                        with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                if '"assistant"' not in line:
                                    continue
                                obj = json.loads(line)
                                if obj.get("type") == "assistant":
                                    m = (obj.get("message") or {}).get("model")
                                    if isinstance(m, str) and m.strip():
                                        return m.strip()
                    except Exception:
                        return None
        return None

    def _canonical_harness_key(prog):
        if prog in ("codex", "codex-api"):
            return "codex"
        if prog in ("agy", "agy-min"):
            return "agy"
        if prog in ("claude", "claude_old", "claude-old", "claude-launch.sh"):
            return "claude-old" if prog in ("claude_old", "claude-old") else "claude"
        if prog == "grok":
            return "grok"
        if prog == "dsh":
            return "dsh"
        return prog

    def _find_harness_entry(target_host, hkey):
        hp = _get_harnesses_payload()
        if not isinstance(hp, dict):
            return None
        hs = hp.get("harnesses")
        if not isinstance(hs, list):
            return None
        th = _normalize_host(target_host)
        for item in hs:
            if not isinstance(item, dict):
                continue
            ih = _normalize_host(item.get("host"))
            iname = str(item.get("harness") or "").strip().casefold()
            if ih == th and iname == hkey:
                return item
        return None

    def _resolve_model_policy_in_entry(model, entry):
        """Return (status, aliases) where status is 'direct'|'ask_first'|'not_allowed'|'unknown'."""
        m_norm = normalize_for_match(model)
        if isinstance(entry, dict):
            for me in entry.get("models") or []:
                if not isinstance(me, dict):
                    continue
                cand_names = []
                if isinstance(me.get("model"), str):
                    cand_names.append(me["model"])
                for a in (me.get("aliases") or []):
                    if isinstance(a, str):
                        cand_names.append(a)
                if any(normalize_for_match(c) == m_norm for c in cand_names if c):
                    use = str(me.get("use") or "").strip().casefold()
                    return use or "unknown", [c for c in cand_names if c]
        if classify_expensive_family(model) is not None:
            return "ask_first", []
        return "unknown", []

    def _check_llm_call_invocation(args, target_host):
        """Inspect python3 llm-call.py ... args and return list of findings."""
        model = ""
        api = ""
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--model" and i + 1 < len(args):
                model = args[i + 1]
                i += 2
                continue
            if a.startswith("--model="):
                model = a.split("=", 1)[1]
                i += 1
                continue
            if a == "--api" and i + 1 < len(args):
                api = args[i + 1]
                i += 2
                continue
            if a.startswith("--api="):
                api = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--help", "-h", "--version"):
                return []
            i += 1
        if not model:
            return []

        m_low = model.strip().casefold()
        api_low = api.strip().casefold()
        aliases = []
        mp = _get_models_payload()
        use = None
        if isinstance(mp, dict):
            key = normalize_key(model)
            for item in mp.get("data") or []:
                if not isinstance(item, dict):
                    continue
                raw_id = str(item.get("id") or "")
                cand = {normalize_key(raw_id)}
                if "/" in raw_id:
                    cand.add(normalize_key(raw_id.rsplit("/", 1)[-1]))
                for al in item.get("aliases") or []:
                    if isinstance(al, str):
                        cand.add(normalize_key(al))
                if key in cand:
                    use = str((item.get("usage_policy") or {}).get("use") or "").strip().casefold()
                    aliases = list(item.get("aliases") or [])
                    if raw_id:
                        aliases.append(raw_id)
                    break

        if use == "direct" and api_low not in ASK_FIRST_APIS:
            return []
        is_ask = (
            use == "ask_first"
            or api_low in ASK_FIRST_APIS
            or (use != "direct" and m_low.startswith(GATED_MODEL_PREFIXES))
            or (use != "direct" and classify_expensive_family(model) is not None)
        )
        if not is_ask:
            return []
        return [{"program": "llm-call.py", "model": model, "aliases": aliases, "host": target_host}]

    def _check_guarded_cli(prog, args, env_vars, target_host):
        """Return list of {program, model, aliases, host} requiring approval."""
        # Always allow --help / -h / --version / -V
        if any(a in ("--help", "-h", "--version", "-V") for a in args):
            return []
        # Allow -v only when no execution flag or positional prompt is present
        if "-v" in args:
            exec_flags = {"-p", "--print", "--prompt", "-m", "--model", "-c", "--continue", "-r", "--resume", "exec", "review"}
            has_exec = any(
                a in exec_flags or a.startswith(("--model=", "--prompt=", "--resume=", "--conversation="))
                for a in args if a != "-v"
            )
            has_pos = any(not a.startswith("-") for a in args)
            if not has_exec and not has_pos:
                return []
        # Skip known non-invocation subcommands
        subcmds = NON_INVOKE_SUBCMDS.get(prog)
        if subcmds and args and not args[0].startswith("-") and args[0] in subcmds:
            return []

        models = []
        resume_id = None
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-m", "--model") and i + 1 < len(args):
                models.append(args[i + 1])
                i += 2
                continue
            if a.startswith("--model="):
                models.append(a.split("=", 1)[1])
                i += 1
                continue
            if a == "--fallback-model" and i + 1 < len(args):
                models.append(args[i + 1])
                i += 2
                continue
            if a.startswith("--fallback-model="):
                models.append(a.split("=", 1)[1])
                i += 1
                continue
            if a in ("-c", "--config") and i + 1 < len(args) and prog in ("codex", "codex-api"):
                val = args[i + 1]
                m_cfg = re.match(r"^\s*model\s*=\s*['\"]?([^'\"]+)['\"]?\s*$", val)
                if m_cfg:
                    models.append(m_cfg.group(1).strip())
                i += 2
                continue
            if a.startswith("--config=") and prog in ("codex", "codex-api"):
                val = a.split("=", 1)[1]
                m_cfg = re.match(r"^\s*model\s*=\s*['\"]?([^'\"]+)['\"]?\s*$", val)
                if m_cfg:
                    models.append(m_cfg.group(1).strip())
                i += 1
                continue
            if a in ("--conversation", "-r", "--resume") and i + 1 < len(args) and not args[i + 1].startswith("-"):
                resume_id = args[i + 1]
                i += 2
                continue
            if a.startswith("--conversation="):
                resume_id = a.split("=", 1)[1]
                i += 1
                continue
            if a.startswith("--resume="):
                resume_id = a.split("=", 1)[1]
                i += 1
                continue
            if a == "resume" and i + 1 < len(args) and not args[i + 1].startswith("-") and prog == "codex":
                resume_id = args[i + 1]
                i += 2
                continue
            i += 1

        if not models:
            if prog in ("agy", "agy-min") and env_vars.get("AGY_MIN_MODEL"):
                models.append(env_vars["AGY_MIN_MODEL"])
            elif prog in ("claude", "claude_old", "claude-old", "claude-launch.sh") and env_vars.get("ANTHROPIC_MODEL"):
                models.append(env_vars["ANTHROPIC_MODEL"])

        hkey = _canonical_harness_key(prog)
        entry = _find_harness_entry(target_host, hkey)

        if not models and resume_id:
            resumed = _find_resumed_session_model(prog, resume_id)
            if resumed:
                models.append(resumed)

        findings = []
        if models:
            for m in models:
                st, aliases = _resolve_model_policy_in_entry(m, entry)
                if st in ("ask_first", "not_allowed"):
                    findings.append({"program": prog, "model": m, "aliases": aliases, "host": target_host})
                elif st == "unknown" and classify_expensive_family(m) is not None:
                    findings.append({"program": prog, "model": m, "aliases": aliases, "host": target_host})
            return findings

        # Omitted model: check target host's default_model
        if prog == "dsh":
            return []
        if isinstance(entry, dict):
            def_model = entry.get("default_model")
            if isinstance(def_model, str) and def_model.strip():
                st, aliases = _resolve_model_policy_in_entry(def_model, entry)
                if st == "direct":
                    return []
                return [{"program": prog, "model": def_model.strip(), "aliases": aliases, "host": target_host}]
        # Unlisted / unreachable harnesses endpoint -> fail-closed for codex/agy/claude/grok!
        return [{"program": prog, "model": f"{prog} (default)", "aliases": [prog], "host": target_host}]

    findings = []
    visited_scripts = set()
    local_hostname = _detect_local_host()

    def _inspect_script(script_text, target_host, depth, cwd, written_files):
        if depth > MAX_DEPTH or not script_text or not script_text.strip():
            return
        if not _FAST_TRIGGER_RE.search(script_text):
            return
        is_local = (target_host is None) or (_normalize_host(target_host) == local_hostname)
        eff_host = _normalize_host(target_host) if target_host else local_hostname

        # Also inspect command substitutions $(...) / `...`
        for sub in _extract_command_substitutions(script_text):
            _inspect_script(sub, eff_host, depth + 1, cwd, written_files)

        pipelines = _parse_shell_segments(script_text)
        for pipe in pipelines:
            pipe_payloads = []  # text emitted by upstream commands in this pipeline
            for idx, seg in enumerate(pipe):
                raw_tokens = seg["tokens"]
                redirects = seg["redirects"]
                heredoc = seg["heredoc"]
                if not raw_tokens:
                    continue
                tokens, env_vars = _strip_wrappers(raw_tokens)
                if not tokens:
                    continue
                cmd_tok = tokens[0]
                base = os.path.basename(cmd_tok)
                args = tokens[1:]

                # Track cd
                if base == "cd" and args:
                    new_dir = args[0]
                    cwd = _norm_script_path(new_dir, cwd)
                    continue

                # Determine produced text (for write_files or pipe-to-shell)
                produced = None
                if base == "cat":
                    if heredoc is not None:
                        produced = heredoc
                    elif args and not args[0].startswith("-"):
                        parts = []
                        for fp in args:
                            txt = _read_written_or_local(fp, written_files, cwd, is_local)
                            if txt is not None:
                                parts.append(txt)
                        if parts:
                            produced = "\n".join(parts)
                    elif pipe_payloads:
                        produced = "\n".join(pipe_payloads)
                elif base in ("echo", "printf"):
                    a_start = 0
                    while a_start < len(args) and args[a_start] in ("-n", "-e", "-E"):
                        a_start += 1
                    produced = " ".join(args[a_start:])
                elif base == "base64":
                    is_decode = any(a in ("-d", "--decode", "-D") for a in args)
                    file_args = [a for a in args if not a.startswith("-")]
                    if is_decode:
                        src_b64 = "\n".join(pipe_payloads)
                        if file_args:
                            txt = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                            if txt is not None:
                                src_b64 = txt
                        dec = _try_decode_base64(src_b64)
                        if dec is not None:
                            produced = dec
                    elif file_args:
                        # e.g. base64 /tmp/run.sh | ssh host "base64 -d | bash"
                        raw_src = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                        if raw_src is not None:
                            # Encode so downstream "base64 -d | bash" decodes cleanly, OR pass directly via raw marker
                            pipe_payloads.append(base64.b64encode(raw_src.encode("utf-8")).decode("ascii"))
                elif base == "tee":
                    if pipe_payloads:
                        produced = "\n".join(pipe_payloads)
                        for a in args:
                            if not a.startswith("-"):
                                written_files[_norm_script_path(a, cwd)] = produced
                                written_files[a] = produced

                # Track file writes via > or >>
                if produced is not None:
                    for op, target in redirects:
                        if op in (">", ">>") and isinstance(target, str):
                            nt = _norm_script_path(target, cwd)
                            if op == ">>" and nt in written_files:
                                written_files[nt] += "\n" + produced
                            else:
                                written_files[nt] = produced
                                written_files[target] = produced

                # Skip pure non-executing commands (unless piped to downstream shell/ssh)
                if base in NON_EXEC_CMDS:
                    if produced is not None and idx + 1 < len(pipe):
                        pipe_payloads = [produced]
                    elif base == "base64":
                        pass
                    else:
                        pipe_payloads = []
                    continue

                if base == "base64":
                    if produced is not None:
                        pipe_payloads = [produced]
                    continue

                # Remote wrapper: wsl-shell [--cwd DIR] -c '...'
                if base == "wsl-shell":
                    c_idx = None
                    w_cwd = cwd
                    j = 0
                    while j < len(args):
                        if args[j] == "--cwd" and j + 1 < len(args):
                            w_cwd = args[j + 1]
                            j += 2
                            continue
                        if args[j].startswith("--cwd="):
                            w_cwd = args[j].split("=", 1)[1]
                            j += 1
                            continue
                        if args[j] == "-c" and j + 1 < len(args):
                            c_idx = j + 1
                            break
                        j += 1
                    if c_idx is not None:
                        _inspect_script(args[c_idx], "wsl", depth + 1, w_cwd, dict(written_files))
                    pipe_payloads = []
                    continue

                # Remote wrapper: ssh [flags] <host> <cmd...>
                if base == "ssh":
                    j = 0
                    ssh_host = None
                    while j < len(args):
                        t = args[j]
                        if t == "--":
                            j += 1
                            break
                        if t in SSH_OPTS_WITH_ARG:
                            j += 2
                            continue
                        if t.startswith("-"):
                            j += 1
                            continue
                        ssh_host = t
                        j += 1
                        break
                    if ssh_host:
                        remote_norm = _normalize_host(ssh_host)
                        rem_args = args[j:]
                        # If piped from upstream (e.g. base64 /tmp/run.sh | ssh host "base64 -d | bash")
                        if pipe_payloads and rem_args:
                            rem_cmd = " ".join(rem_args)
                            if re.search(r"base64\s+(?:-d|--decode|-D)\s*\|\s*(?:ba|z|da)?sh\b", rem_cmd):
                                dec = _try_decode_base64("\n".join(pipe_payloads))
                                if dec is not None:
                                    _inspect_script(dec, remote_norm, depth + 1, None, {})
                            elif re.fullmatch(r"(?:ba|z|da)?sh(?:\s+-s)?", rem_cmd.strip()):
                                _inspect_script("\n".join(pipe_payloads), remote_norm, depth + 1, None, {})
                            else:
                                _inspect_script(rem_cmd, remote_norm, depth + 1, None, {})
                        elif rem_args:
                            _inspect_script(" ".join(rem_args), remote_norm, depth + 1, None, dict(written_files))
                    pipe_payloads = []
                    continue

                # Shells: bash / sh / zsh / dash
                if base in SHELL_CMDS:
                    if heredoc is not None:
                        _inspect_script(heredoc, eff_host, depth + 1, cwd, written_files)
                    # -c / -lc / -ec '...'
                    c_found = False
                    j = 0
                    while j < len(args):
                        a = args[j]
                        if a == "--":
                            j += 1
                            break
                        if re.fullmatch(r"-[a-zA-Z]*c", a) and j + 1 < len(args):
                            _inspect_script(args[j + 1], eff_host, depth + 1, cwd, written_files)
                            c_found = True
                            break
                        if a.startswith("-") and a != "-":
                            j += 1
                            continue
                        break
                    if not c_found:
                        if j < len(args) and args[j] != "-":
                            spath = args[j]
                            ns = _norm_script_path(spath, cwd)
                            if ns not in visited_scripts:
                                content = _read_written_or_local(spath, written_files, cwd, is_local)
                                if content is not None:
                                    visited_scripts.add(ns)
                                    _inspect_script(content, eff_host, depth + 1, os.path.dirname(ns) or cwd, written_files)
                        elif pipe_payloads:
                            _inspect_script("\n".join(pipe_payloads), eff_host, depth + 1, cwd, written_files)
                    pipe_payloads = []
                    continue

                # source / . <script>
                if base in ("source", ".") and args:
                    spath = args[0]
                    ns = _norm_script_path(spath, cwd)
                    if ns not in visited_scripts:
                        content = _read_written_or_local(spath, written_files, cwd, is_local)
                        if content is not None:
                            visited_scripts.add(ns)
                            _inspect_script(content, eff_host, depth + 1, os.path.dirname(ns) or cwd, written_files)
                    pipe_payloads = []
                    continue

                # Python / llm-call.py
                if base in PYTHON_CMDS:
                    if args and args[0] == "-c" and len(args) >= 2:
                        code = args[1]
                        for kind, val in _extract_python_inline_payloads(code):
                            if kind == "write_file":
                                wf_path, wf_content = val
                                written_files[_norm_script_path(wf_path, cwd)] = wf_content
                                written_files[wf_path] = wf_content
                            elif kind == "exec_shell":
                                _inspect_script(val, eff_host, depth + 1, cwd, written_files)
                    else:
                        # Skip flags like -u, -B, -m
                        j = 0
                        while j < len(args) and args[j].startswith("-") and args[j] != "-":
                            if args[j] == "-m" and j + 1 < len(args):
                                j += 2
                                break
                            j += 1
                        if j < len(args) and args[j] != "-":
                            spath = args[j]
                            if os.path.basename(spath) == "llm-call.py":
                                findings.extend(_check_llm_call_invocation(args[j + 1 :], eff_host))
                            else:
                                ns = _norm_script_path(spath, cwd)
                                if ns not in visited_scripts:
                                    content = _read_written_or_local(spath, written_files, cwd, is_local)
                                    if content is not None:
                                        visited_scripts.add(ns)
                                        for kind, val in _extract_python_inline_payloads(content):
                                            if kind == "exec_shell":
                                                _inspect_script(val, eff_host, depth + 1, os.path.dirname(ns) or cwd, written_files)
                    pipe_payloads = []
                    continue

                # Direct llm-call.py invocation
                if base == "llm-call.py":
                    findings.extend(_check_llm_call_invocation(args, eff_host))
                    pipe_payloads = []
                    continue

                # Guarded CLIs
                if base in ("codex", "codex-api", "agy", "agy-min", "claude", "claude_old", "claude-old", "claude-launch.sh", "grok", "dsh"):
                    findings.extend(_check_guarded_cli(base, args, env_vars, eff_host))
                    pipe_payloads = []
                    continue

                # Direct execution of written or local script (e.g. ./run.sh, /tmp/run.sh)
                if "/" in cmd_tok:
                    ns = _norm_script_path(cmd_tok, cwd)
                    if ns not in visited_scripts:
                        content = _read_written_or_local(cmd_tok, written_files, cwd, is_local)
                        if content is not None and (content.startswith("#!") or ns.endswith((".sh", ".bash", ".zsh"))):
                            visited_scripts.add(ns)
                            _inspect_script(content, eff_host, depth + 1, os.path.dirname(ns) or cwd, written_files)
                        elif content is not None and ns.endswith(".py"):
                            visited_scripts.add(ns)
                            for kind, val in _extract_python_inline_payloads(content):
                                if kind == "exec_shell":
                                    _inspect_script(val, eff_host, depth + 1, os.path.dirname(ns) or cwd, written_files)

                pipe_payloads = []

    _inspect_script(cmd, default_host, 0, None, {})
    if not findings:
        return _emit_allow(harness)

    # Resolve transcript path (fail-closed once an ask_first invocation is confirmed!)
    transcript_path = None
    if harness == "agy":
        for container in (data, data.get("common") if isinstance(data.get("common"), dict) else {}):
            tp = container.get("transcriptPath") or container.get("transcript_path")
            if isinstance(tp, str) and tp.strip():
                transcript_path = tp.strip()
                break
        if not transcript_path:
            cid = None
            for container in (data, data.get("common") if isinstance(data.get("common"), dict) else {}):
                raw_cid = container.get("conversationId") or container.get("conversation_id")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    cid = raw_cid.strip()
                    break
            if cid:
                for base_dir in (
                    os.path.expanduser("~/.gemini/antigravity-cli"),
                    os.path.expanduser("~/.gemini/antigravity"),
                ):
                    cand = os.path.join(base_dir, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
                    if os.path.isfile(cand):
                        transcript_path = cand
                        break
    else:
        tp = data.get("transcript_path")
        if isinstance(tp, str) and tp.strip():
            transcript_path = tp.strip()

    for f in findings:
        try:
            res = verify_transcript_approval(
                transcript_path,
                f["model"],
                harness=harness,
                target_aliases=f["aliases"],
            )
        except Exception:
            reason = (
                f"已拦截：命令将调用须先征得用户同意的 CLI/模型（{f['program']} / {f['model']}，"
                f"目标机 {f['host']}；核验结果：verify_error）。"
                "请立即停下并向用户说明原因、询问是否同意使用该模型；"
                "不要擅自换别的须批准模型，也不要改用其他命令、脚本或通道绕过。"
            )
            return _emit_deny(harness, reason)
        if not res.approved:
            reason = (
                f"已拦截：命令将调用须先征得用户同意的 CLI/模型（{f['program']} / {f['model']}，"
                f"目标机 {f['host']}；核验结果：{res.reason}）。"
                "请立即停下并向用户说明原因、询问是否同意使用该模型；"
                "不要擅自换别的须批准模型，也不要改用其他命令、脚本或通道绕过。"
                "（24 小时仅为过期上限；新任务按规则仍须重新询问。）"
            )
            return _emit_deny(harness, reason)
        append_approval_audit(
            program=f["program"],
            model=f["model"],
            quote=res.quote,
            approved_at=res.approved_at,
            source=res.source,
            host=f["host"],
        )

    return _emit_allow(harness)


if __name__ == "__main__":
    raise SystemExit(_fast_main())
