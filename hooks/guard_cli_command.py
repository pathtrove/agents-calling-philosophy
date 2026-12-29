#!/usr/bin/env python3
"""PreToolUse gate for Claude Code & AGY: intercept unapproved ask_first CLI/API invocations.

Covers:
- Claude Code: Bash, mcp__plugin_wsl-bridge_wsl-bridge__bash, mcp__wsl-bridge__bash
- AGY: run_command, call_mcp_tool (wsl-bridge bash only; NEVER touches invoke_subagent)

Design invariants:
- Fast-path ordinary commands (ls, git status, etc.) before importing heavy modules.
- ZERO network calls during static parsing: /tools-status/{harnesses,models} and host
  normalization are ONLY queried once an actual CLI/API invocation is detected.
- Zero false positives on non-executing mentions (grep, git commit -m, cat, --help,
  write-only heredocs with backticks, command -v/type/which/whereis/hash, bash -n,
  management subcommands even after leading flags like --plugin-dir).
- Unwraps wsl-shell, ssh, wsl-bridge MCP bash, env/nohup/timeout/exec, xargs, bash -c,
  single-command write-script-then-execute, base64-decode-and-execute, cross-machine
  encoded script transfer ($(base64 -w0 ...), backticks, $(cat ...), $(<...), tr -d,
  printf '%s', tar czf - | base64, gzip -c | base64, scp/rsync/wsl-cp + ssh,
  ssh 'cat > run.sh && bash run.sh' / stdin heredoc / base64 -d > run.sh),
  simple shell variable assignments & for-loops, and local regular scripts
  (capped at 300 KiB with 0.5s read timeout; os.walk scans skip /data/ and /shared/).
- Unresolved variable/placeholder model names on the command line are denied;
  unresolved variable model names inside already-existing local script files are allowed.
- Fail-closed once an ask_first invocation is confirmed and transcript is missing/unreadable/unapproved.
- Zero environment bypass switches; sanitized audit logging on allow.
"""

import json
import os
import re
import sys

# Ultra-light fast-path trigger: avoid importing shlex/base64/pathlib/sqlite3/urllib for ordinary commands.
_FAST_TRIGGER_RE = re.compile(
    r"(?:codex|agy|claude|grok|dsh|llm-call|local-fp|gateway-url|wsl-shell|\bssh\b|\bscp\b|\brsync\b|wsl-cp|"
    r"\bbase64\b|\btar\b|\bgzip\b|\bgunzip\b|\bzcat\b|\bsource\b|"
    r"\bsetsid\b|\bnohup\b|\.(?:sh|bash|zsh|py)\b|"
    r"(?:^|[\s;|&(])(?:sh|bash|zsh|dash|python3?|env)\b|"
    r"(?:^|[\s;|&(])\.(?:\s|/)|\./|"
    r"(?:^|[;\n|&({!])[ \t]*(?:(?:do|then|else|elif|setsid|nohup|time|exec)[ \t]+)*[\"']?[A-Za-z0-9_.$~{}%-]*/[A-Za-z0-9_.$~{}%/-]+)",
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
    import shlex
    import signal
    import socket
    import threading
    import time

    # Must end before the 40 s hook timeout: a hook that times out lets the command through.
    hook_deadline = time.monotonic() + 34.0
    MAX_SCRIPT_BYTES = 307200
    SCRIPT_READ_TIMEOUT_SEC = 0.5
    MAX_DEPTH = 12
    STATUS_TIMEOUT = 1.5
    _ESC_DOLLAR = "\x00PT_ESC_D\x00"
    _ESC_BT = "\x00PT_ESC_B\x00"
    SHELL_KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "!", "{", "}"}
    TAR_MANIFEST_PREFIX = "__PT_TAR_MANIFEST__:"
    GZ_MANIFEST_PREFIX = "__PT_GZ_MANIFEST__:"

    NON_EXEC_CMDS = {
        "grep", "rg", "egrep", "fgrep", "git", "cat", "head", "tail", "less", "more",
        "sed", "awk", "wc", "ls", "find", "stat", "file", "which", "whereis", "type",
        "hash", "man", "echo", "printf", "tee", "mkdir", "rm", "mv", "cp", "chmod",
        "chown", "touch", "diff", "jq", "sort", "uniq", "gh", "cut", "tr", "dirname",
        "basename", "realpath", "readlink", "date", "pwd", "true", "false", "test",
        "[", "[[", "sleep", "kill", "pkill", "ps", "du", "df", "zip", "unzip", "curl",
        "wget", "cd", "export", "unset", "alias", "unalias", "history", "exit",
        "local", "readonly", "declare", "typeset",
    }
    SHELL_CMDS = {"bash", "sh", "zsh", "dash"}
    PYTHON_CMDS = {"python", "python3"}
    GUARDED_CLIS = {
        "codex", "codex-api", "agy", "agy-min",
        "claude", "claude_old", "claude-old", "claude-launch.sh",
        "grok", "dsh",
    }
    WRAPPER_SKIP_WITH_ARG = {
        "timeout": {"-k", "--kill-after", "-s", "--signal"},
        "nice": {"-n", "--adjustment"},
        "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    }
    SSH_OPTS_WITH_ARG = {
        "-i", "-p", "-o", "-F", "-l", "-J", "-W", "-L", "-R", "-D",
        "-c", "-E", "-S", "-b", "-B", "-e", "-I", "-m", "-O", "-Q", "-w",
    }
    SCP_OPTS_WITH_ARG = {"-c", "-F", "-i", "-J", "-l", "-o", "-P", "-S", "-D"}
    RSYNC_OPTS_WITH_ARG = {"-e", "--rsh", "--exclude", "--include", "--exclude-from", "--include-from", "--chmod", "--bwlimit", "--timeout", "--log-file"}
    XARGS_SHORT_WITH_ARG = {"I", "L", "n", "P", "s", "d", "E", "a", "J"}
    XARGS_LONG_WITH_ARG = {
        "--replace", "--max-lines", "--max-args", "--max-procs",
        "--max-chars", "--delimiter", "--eof", "--arg-file",
    }
    XARGS_REPLACE_LONG = {"--replace"}

    CODEX_CLOUD_NON_INVOKE_SUBCMDS = {"list", "status", "diff", "apply", "help"}
    DIRECT_EXEC_SKIP_CMDS = (
        NON_EXEC_CMDS
        | GUARDED_CLIS
        | SHELL_CMDS
        | PYTHON_CMDS
        | {"wsl-shell", "ssh", "scp", "rsync", "wsl-cp", "tar", "gzip", "gunzip", "zcat", "xargs", "base64"}
    )

    _CLAUDE_NON_INVOKE = {
        "agents", "attach", "auth", "auto-mode", "config", "daemon", "doctor",
        "gateway", "help", "import", "install", "kill", "login", "logout",
        "logs", "mcp", "mcp-server", "migrate-installer", "models", "plugin",
        "plugins", "project", "purge", "respawn", "rm", "rollback", "sandbox",
        "setup-token", "status", "stop", "update", "upgrade", "version",
        "versions", "whoami",
    }
    _CODEX_NON_INVOKE = {
        "agents", "app-server", "apply", "archive", "completion", "debug",
        "delete", "doctor", "exec-server", "execpolicy", "features", "help",
        "login", "logout", "mcp", "mcp-server", "migrate-nfs-db",
        "migrate-rollouts", "plugin", "plugins", "queue", "remote-control",
        "sandbox", "status", "unarchive", "update", "version", "whoami",
    }
    _AGY_NON_INVOKE = {
        "acp", "agent", "agents", "agentview", "auth", "changelog", "config",
        "conversations", "help", "install", "list", "login", "logout", "mcp",
        "mic-serve", "models", "plugin", "plugins", "remote-control", "server",
        "status", "update", "usage", "version", "whoami",
    }
    _GROK_NON_INVOKE = {
        "auth", "clone", "completions", "config", "cursor-worker", "dashboard",
        "disk-usage", "doctor", "du", "export", "help", "inspect", "leader",
        "login", "logout", "mcp", "memory", "models", "plugin", "sessions",
        "setup", "trace", "update", "usage", "version", "worktree",
    }

    # Complete management / non-invocation subcommands (verified against CLI --help)
    NON_INVOKE_SUBCMDS = {
        "codex": _CODEX_NON_INVOKE,
        "codex-api": _CODEX_NON_INVOKE,
        "agy": _AGY_NON_INVOKE,
        "agy-min": _AGY_NON_INVOKE,
        "claude": _CLAUDE_NON_INVOKE,
        "claude_old": _CLAUDE_NON_INVOKE,
        "claude-old": _CLAUDE_NON_INVOKE,
        "claude-launch.sh": _CLAUDE_NON_INVOKE,
        "grok": _GROK_NON_INVOKE,
    }

    # Leading flags taking an argument before a CLI positional subcommand
    CLI_LEADING_FLAGS_WITH_ARG = {
        "claude": {
            "--plugin-dir", "--settings", "--add-dir", "--mcp-config",
            "--output-format", "--input-format", "--permission-mode",
            "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
            "--system-prompt", "--append-system-prompt", "--model", "-m", "--fallback-model",
            "--max-turns", "--max-budget-usd", "--agents", "--agent", "--betas",
            "--json-schema", "--resume", "-r", "--session-id", "--debug-file",
            "--setting-sources", "--effort",
        },
        "claude_old": {
            "--plugin-dir", "--settings", "--add-dir", "--mcp-config",
            "--output-format", "--input-format", "--permission-mode",
            "--model", "-m", "--fallback-model", "--resume", "-r", "--session-id",
        },
        "claude-old": {
            "--plugin-dir", "--settings", "--add-dir", "--mcp-config",
            "--output-format", "--input-format", "--permission-mode",
            "--model", "-m", "--fallback-model", "--resume", "-r", "--session-id",
        },
        "claude-launch.sh": {
            "--plugin-dir", "--settings", "--add-dir", "--mcp-config",
            "--output-format", "--input-format", "--permission-mode",
            "--model", "-m", "--fallback-model", "--resume", "-r", "--session-id",
        },
        "agy": {
            "--plugin-dir", "--config", "--workspace", "--cwd", "--log",
            "--format", "--output-format", "--model", "-m", "--conversation",
            "--resume", "-r",
        },
        "agy-min": {
            "--plugin-dir", "--config", "--workspace", "--cwd", "--log",
            "--format", "--output-format", "--model", "-m", "--conversation",
            "--resume", "-r",
        },
        "codex": {
            "-c", "--config", "-C", "--cd", "-m", "--model", "-s", "--sandbox",
            "-a", "--ask-for-approval", "-p", "--profile", "-o", "--output-last-message",
            "-i", "--image", "--add-dir", "--color",
        },
        "codex-api": {
            "-c", "--config", "-C", "--cd", "-m", "--model", "-s", "--sandbox",
            "-a", "--ask-for-approval", "-p", "--profile", "-o", "--output-last-message",
            "-i", "--image", "--add-dir", "--color",
        },
        "grok": {"-m", "--model", "--config", "--cwd"},
    }

    GATED_MODEL_PREFIXES = (
        "yf/", "wb/", "suige/", "fh/", "zzz/",
        "auto-interactive/", "auto-batch/",
    )
    ASK_FIRST_APIS = {"cpa-suige", "cpa-fh", "cpa-zzz", "cpa-auto-interactive", "cpa-auto-batch"}

    CODEX_CHANNEL_PREFIXES = frozenset({"suige"})
    _VAR_REF_RE = re.compile(r"\$\{[A-Za-z_][^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\$\(|`")
    _VAR_EXPR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(?:(:?)-([\s\S]*))?$")
    _ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
    _FOR_HEADER_RE = re.compile(
        r"(?:^|[;\n&|])\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([^;\n]+?)\s*(?:;|\n)\s*do(?:\s|;|\n|$)",
    )

    def _model_verify_models(args):
        """Models a model-verify call asks codex for, or None when it is not such a call.

        Told apart by its subcommand, not its file name: the binary is copied under many names.
        """
        if not args or args[0] not in ("local-fp", "probe"):
            return None
        flags = {}
        for i, a in enumerate(args[1:], 1):
            if a.startswith("-"):
                name, eq, val = a.lstrip("-").partition("=")
                flags[name] = val if eq else "".join(args[i + 1 : i + 2])
        if "h" in flags or "help" in flags:
            return None
        if args[0] == "local-fp":
            models = flags.get("models") or "gpt-6.3-astra,gpt-6-luna"  # its own default
            return [m.strip() for m in models.split(",") if m.strip()]
        if not flags.get("gateway-url") or not flags.get("model"):
            return None
        return ["/".join(filter(None, (flags.get("channel"), flags["model"])))]

    # Zero-network offline local host tokens (used ONLY for is_local check during static parsing)
    def _cheap_local_host_tokens():
        toks = set()
        for env_k in ("AGENTS_HOST", "CLAUDE_INSTANCE_NAME"):
            v = os.environ.get(env_k, "").strip().casefold()
            if v:
                toks.add(v)
        try:
            h = socket.gethostname().strip().casefold()
            if h:
                toks.add(h)
                toks.add(h.split(".", 1)[0])
        except OSError:
            pass
        try:
            pv = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
            if "microsoft" in pv.casefold():
                toks.add("wsl")
        except OSError:
            pass
        return toks

    _LOCAL_TOKS = _cheap_local_host_tokens()

    def _raw_host_keys(raw_host):
        if not raw_host or not str(raw_host).strip():
            return set()
        h = str(raw_host).strip()
        if "@" in h:
            h = h.rsplit("@", 1)[1].strip()
        h_low = h.casefold()
        keys = {h_low}
        short = h_low.split(".", 1)[0]
        if short:
            keys.add(short)
        return keys

    def _is_raw_host_local(raw_host):
        if raw_host is None or not str(raw_host).strip():
            return True
        return bool(_raw_host_keys(raw_host) & _LOCAL_TOKS)

    def _is_fuse_path(path_str):
        norm = os.path.normpath(str(path_str or ""))
        return norm == "/data" or norm.startswith("/data/") or norm == "/shared" or norm.startswith("/shared/")

    class _ScriptReadTimeout(Exception):
        pass

    def _safe_read_local_script(path_str, cwd):
        if not path_str or path_str.startswith("-"):
            return None
        p = os.path.expanduser(path_str)
        if not os.path.isabs(p) and cwd:
            p = os.path.join(cwd, p)

        use_timer = (
            threading.current_thread() is threading.main_thread()
            and hasattr(signal, "setitimer")
            and hasattr(signal, "SIGALRM")
        )
        old_handler = None
        old_timer = (0.0, 0.0)
        start_mono = 0.0

        def _on_alarm(_signum, _frame):
            raise _ScriptReadTimeout()

        try:
            if use_timer:
                old_timer = signal.getitimer(signal.ITIMER_REAL)
                old_handler = signal.signal(signal.SIGALRM, _on_alarm)
                start_mono = time.monotonic()
                signal.setitimer(signal.ITIMER_REAL, SCRIPT_READ_TIMEOUT_SEC)

            real = os.path.realpath(p)
            st = os.stat(real)
            import stat as _stat
            if not _stat.S_ISREG(st.st_mode) or st.st_size > MAX_SCRIPT_BYTES:
                return None
            with open(real, "rb") as fh:
                head = fh.read(512)
                if b"\x00" in head:
                    return None
                rest = fh.read(MAX_SCRIPT_BYTES - len(head) + 1)
            raw = head + rest
            if len(raw) > MAX_SCRIPT_BYTES:
                return None
            return raw.decode("utf-8", errors="replace")
        except (_ScriptReadTimeout, TimeoutError, OSError):
            return None
        finally:
            if use_timer:
                signal.setitimer(signal.ITIMER_REAL, 0.0)
                if old_handler is not None:
                    signal.signal(signal.SIGALRM, old_handler)
                prev_delay, prev_interval = old_timer
                if prev_delay > 0.0:
                    elapsed = time.monotonic() - start_mono
                    rem = max(0.001, prev_delay - elapsed)
                    signal.setitimer(signal.ITIMER_REAL, rem, prev_interval)

    def _norm_script_path(path_str, cwd):
        p = os.path.expanduser(str(path_str or "").strip())
        if not p:
            return ""
        if not os.path.isabs(p) and cwd:
            p = os.path.join(cwd, p)
        return os.path.normpath(p)

    def _read_written_or_local_ex(path_str, written_files, cwd, target_host_is_local):
        """Return (content_or_None, is_existing_disk_file)."""
        np = _norm_script_path(path_str, cwd)
        if np in written_files:
            return written_files[np], False
        if path_str in written_files:
            return written_files[path_str], False
        base_name = os.path.basename(np) if np else os.path.basename(str(path_str or ""))
        if base_name and base_name in written_files:
            return written_files[base_name], False
        if target_host_is_local:
            content = _safe_read_local_script(path_str, cwd)
            if content is not None:
                return content, True
        return None, False

    def _read_written_or_local(path_str, written_files, cwd, target_host_is_local):
        content, _is_disk = _read_written_or_local_ex(path_str, written_files, cwd, target_host_is_local)
        return content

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

    def _encode_tar_manifest(files_dict):
        raw = json.dumps(files_dict, ensure_ascii=False).encode("utf-8")
        return TAR_MANIFEST_PREFIX + base64.b64encode(raw).decode("ascii")

    def _decode_tar_manifest(text):
        s = str(text or "").strip()
        if not s.startswith(TAR_MANIFEST_PREFIX):
            return None
        b64 = s[len(TAR_MANIFEST_PREFIX) :]
        dec = _try_decode_base64(b64)
        if not dec:
            return None
        try:
            obj = json.loads(dec)
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None

    def _encode_gz_manifest(text):
        return GZ_MANIFEST_PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii")

    def _decode_gz_manifest(text):
        s = str(text or "").strip()
        if not s.startswith(GZ_MANIFEST_PREFIX):
            return None
        return _try_decode_base64(s[len(GZ_MANIFEST_PREFIX) :])

    def _parse_base64_args(args):
        is_decode = False
        file_args = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                file_args.extend(args[i + 1 :])
                break
            if a in ("-d", "--decode", "-D"):
                is_decode = True
                i += 1
                continue
            if a in ("-w", "--wrap"):
                i += 2
                continue
            if a.startswith(("-w", "--wrap=")):
                i += 1
                continue
            if a in ("-i", "--ignore-garbage"):
                i += 1
                continue
            if a.startswith("-") and a != "-":
                i += 1
                continue
            file_args.append(a)
            i += 1
        return is_decode, file_args

    def _apply_tr_filter(text, args):
        if not args or args[0] not in ("-d", "--delete") or len(args) < 2:
            return text
        charset = args[1]
        out = text
        if "\\n" in charset or "\n" in charset:
            out = out.replace("\n", "")
        if "\\r" in charset or "\r" in charset:
            out = out.replace("\r", "")
        if "[:space:]" in charset:
            out = re.sub(r"\s+", "", out)
        return out

    def _extract_printf_text(args):
        a_start = 0
        while a_start < len(args) and args[a_start] in ("--", "-v"):
            if args[a_start] == "-v":
                a_start += 2
            else:
                a_start += 1
                break
        rest = args[a_start:]
        if not rest:
            return ""
        if len(rest) >= 2 and rest[0] in ("%s", "%s\\n", "%s\n", "%b", "%b\\n"):
            sep = "\n" if rest[0].endswith(("n", "\n")) else ""
            return sep.join(rest[1:])
        return " ".join(rest)

    def _parse_tar_cmd(args, cwd, written_files, is_local, pipe_buf):
        mode_create = False
        mode_extract = False
        archive_target = None
        tar_cwd = cwd
        file_args = []
        i = 0
        if args and not args[0].startswith("-") and re.fullmatch(r"[cxtvzfJjOphkKmU]+", args[0]):
            flags = args[0]
            if "c" in flags:
                mode_create = True
            if "x" in flags:
                mode_extract = True
            i = 1
            if "f" in flags and i < len(args):
                archive_target = args[i]
                i += 1
        while i < len(args):
            a = args[i]
            if a == "--":
                file_args.extend(args[i + 1 :])
                break
            if a in ("-C", "--directory") and i + 1 < len(args):
                tar_cwd = _norm_script_path(args[i + 1], tar_cwd)
                i += 2
                continue
            if a.startswith("--directory="):
                tar_cwd = _norm_script_path(a.split("=", 1)[1], tar_cwd)
                i += 1
                continue
            if a in ("-f", "--file") and i + 1 < len(args):
                archive_target = args[i + 1]
                i += 2
                continue
            if a.startswith("--file="):
                archive_target = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--create",):
                mode_create = True
                i += 1
                continue
            if a in ("--extract", "--get"):
                mode_extract = True
                i += 1
                continue
            if a.startswith("--"):
                i += 1
                continue
            if a.startswith("-") and a != "-":
                fl = a[1:]
                if "c" in fl:
                    mode_create = True
                if "x" in fl:
                    mode_extract = True
                if "f" in fl:
                    fidx = fl.index("f")
                    if fidx + 1 < len(fl):
                        archive_target = fl[fidx + 1 :]
                    elif i + 1 < len(args):
                        archive_target = args[i + 1]
                        i += 1
                elif "C" in fl:
                    cidx = fl.index("C")
                    if cidx + 1 < len(fl):
                        tar_cwd = _norm_script_path(fl[cidx + 1 :], tar_cwd)
                    elif i + 1 < len(args):
                        tar_cwd = _norm_script_path(args[i + 1], tar_cwd)
                        i += 1
                i += 1
                continue
            file_args.append(a)
            i += 1

        if mode_create and (archive_target == "-" or archive_target is None):
            packed = {}
            for fa in file_args:
                if fa.startswith("-"):
                    continue
                content = _read_written_or_local(fa, written_files, tar_cwd, is_local)
                if content is not None:
                    packed[fa] = content
                    packed[os.path.basename(fa)] = content
            if packed:
                return "manifest", _encode_tar_manifest(packed)
        if mode_extract and (archive_target == "-" or archive_target is None) and pipe_buf:
            for item in pipe_buf:
                mf = _decode_tar_manifest(item)
                if mf is not None:
                    out = {}
                    for k, v in mf.items():
                        if isinstance(k, str) and isinstance(v, str):
                            out[k] = v
                            out[os.path.basename(k)] = v
                            if tar_cwd:
                                out[_norm_script_path(k, tar_cwd)] = v
                    return "extract", out
        return None, None

    def _parse_heredoc_delim_at(text, k):
        """Parse heredoc delimiter immediately after '<<' at index k."""
        n = len(text)
        strip_tabs = False
        if k < n and text[k] == "-":
            strip_tabs = True
            k += 1
        while k < n and text[k] in " \t":
            k += 1
        delim_chars = []
        dsq = False
        ddq = False
        while k < n:
            c = text[k]
            if c == "\\" and not dsq and k + 1 < n:
                delim_chars.append(text[k + 1])
                k += 2
                continue
            if c == "'" and not ddq:
                dsq = not dsq
                k += 1
                continue
            if c == '"' and not dsq:
                ddq = not ddq
                k += 1
                continue
            if not dsq and not ddq and c in " \t\r\n;|&<>()":
                break
            delim_chars.append(c)
            k += 1
        return "".join(delim_chars), strip_tabs, k

    def _strip_heredoc_bodies(script_text):
        """Remove heredoc body contents before scanning command substitutions.

        Prevents markdown/doc heredocs (cat > x.md <<'EOF' ... `claude` ... EOF) from
        triggering false-positive backtick/command-substitution scans.
        """
        lines = script_text.splitlines(keepends=True)
        out = []
        pending = []  # list of (delim, strip_tabs)
        i = 0
        while i < len(lines):
            line = lines[i]
            if pending:
                delim, strip_tabs = pending[0]
                raw_no_nl = line.rstrip("\r\n")
                cmp_line = raw_no_nl.lstrip("\t") if strip_tabs else raw_no_nl
                if cmp_line == delim:
                    if "$(" not in line and "`" not in line:
                        out.append(line)
                    pending.pop(0)
                i += 1
                continue
            out.append(line)
            j = 0
            n = len(line)
            sq = False
            dq = False
            while j < n:
                ch = line[j]
                if ch == "\\" and not sq and j + 1 < n:
                    j += 2
                    continue
                if ch == "'" and not dq:
                    sq = not sq
                    j += 1
                    continue
                if ch == '"' and not sq:
                    dq = not dq
                    j += 1
                    continue
                if not sq and not dq and ch == "#":
                    break
                if not sq and not dq and ch == "<" and j + 1 < n and line[j + 1] == "<":
                    if j + 2 < n and line[j + 2] == "<":
                        j += 3
                        continue
                    delim, strip_tabs, k = _parse_heredoc_delim_at(line, j + 2)
                    if delim:
                        pending.append((delim, strip_tabs))
                    j = k
                    continue
                j += 1
            i += 1
        return "".join(out)

    def _extract_command_substitutions(text):
        """Extract $(...) and `...` bodies respecting single quotes AND stripped of heredoc bodies."""
        cleaned = _strip_heredoc_bodies(text)
        subs = []
        n = len(cleaned)
        i = 0
        in_sq = False
        while i < n:
            ch = cleaned[i]
            if ch == "\\" and not in_sq and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq = not in_sq
                i += 1
                continue
            if not in_sq and ch == "$" and i + 1 < n and cleaned[i + 1] == "(":
                if i + 2 < n and cleaned[i + 2] == "(":
                    i += 3
                    continue
                body, end_p = _read_dollar_subst(cleaned, i)
                if body is not None:
                    subs.append(body)
                    i = end_p
                    continue
            if not in_sq and ch == "`":
                j = i + 1
                while j < n:
                    if cleaned[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if cleaned[j] == "`":
                        break
                    j += 1
                if j < n:
                    subs.append(cleaned[i + 1 : j])
                    i = j + 1
                    continue
            i += 1
        return subs

    def _eval_subst_output(expr, written_files, cwd, is_local, shell_vars, subst_depth=0):
        """Evaluate simple command-substitution stdout without executing anything."""
        if subst_depth > 4:
            return None
        s = (expr or "").strip()
        if not s:
            return None
        if s.startswith("<") and "|" not in s and ";" not in s and "\n" not in s:
            fpath = s[1:].strip()
            if fpath:
                if len(fpath) >= 2 and fpath[0] == fpath[-1] and fpath[0] in "'\"":
                    fpath = fpath[1:-1]
                return _read_written_or_local(fpath, written_files, cwd, is_local)
            return None

        sub_pipes = _parse_shell_segments(
            s, shell_vars=shell_vars, written_files=written_files, cwd=cwd,
            is_local=is_local, subst_depth=subst_depth + 1,
        )
        if not sub_pipes:
            return None
        last_out = None
        for pipe in sub_pipes:
            pipe_buf = []
            for seg in pipe:
                raw_tokens = seg["tokens"]
                heredoc = seg["heredoc"]
                if not raw_tokens:
                    continue
                tokens, _env = _strip_wrappers(raw_tokens)
                if not tokens:
                    continue
                if any(("$(" in t or "`" in t) for t in tokens):
                    tokens = [
                        _expand_subst_and_vars(
                            t, written_files, cwd, is_local, shell_vars,
                            expand_named_vars=False, subst_depth=subst_depth + 1,
                        )
                        if ("$(" in t or "`" in t) else t
                        for t in tokens
                    ]
                if any((_ESC_DOLLAR in t or _ESC_BT in t) for t in tokens):
                    tokens = [t.replace(_ESC_DOLLAR, "$").replace(_ESC_BT, "`") for t in tokens]
                base = os.path.basename(tokens[0])
                args = tokens[1:]
                out = None
                if base == "cat":
                    if heredoc is not None:
                        out = heredoc
                    elif args and not args[0].startswith("-"):
                        parts = []
                        for fp in args:
                            txt = _read_written_or_local(fp, written_files, cwd, is_local)
                            if txt is not None:
                                parts.append(txt)
                        if parts:
                            out = "\n".join(parts)
                    elif pipe_buf:
                        out = "\n".join(pipe_buf)
                elif base == "tar":
                    tmode, tpayload = _parse_tar_cmd(args, cwd, written_files, is_local, pipe_buf)
                    if tmode == "manifest":
                        out = tpayload
                elif base == "gzip":
                    if any(a in ("-c", "--stdout", "--to-stdout") for a in args):
                        fargs = [a for a in args if not a.startswith("-")]
                        if fargs:
                            raw_src = _read_written_or_local(fargs[0], written_files, cwd, is_local)
                            if raw_src is not None:
                                out = _encode_gz_manifest(raw_src)
                        elif heredoc is not None:
                            out = _encode_gz_manifest(heredoc)
                        elif pipe_buf:
                            out = _encode_gz_manifest("\n".join(pipe_buf))
                elif base in ("gunzip", "zcat"):
                    if pipe_buf:
                        dec = _decode_gz_manifest("\n".join(pipe_buf))
                        if dec is not None:
                            out = dec
                elif base == "base64":
                    is_decode, file_args = _parse_base64_args(args)
                    if is_decode:
                        src_b64 = "\n".join(pipe_buf) if pipe_buf else (heredoc if heredoc is not None else "")
                        if file_args and file_args[0] != "-":
                            txt = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                            if txt is not None:
                                src_b64 = txt
                        out = _try_decode_base64(src_b64)
                    elif file_args and file_args[0] != "-":
                        raw_src = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                        if raw_src is not None:
                            out = base64.b64encode(raw_src.encode("utf-8")).decode("ascii")
                    elif heredoc is not None:
                        out = base64.b64encode(heredoc.encode("utf-8")).decode("ascii")
                    elif pipe_buf:
                        raw_src = "\n".join(pipe_buf)
                        out = base64.b64encode(raw_src.encode("utf-8")).decode("ascii")
                elif base == "tr" and (pipe_buf or heredoc is not None):
                    tr_in = "\n".join(pipe_buf) if pipe_buf else heredoc
                    out = _apply_tr_filter(tr_in, args)
                elif base == "echo":
                    a_start = 0
                    while a_start < len(args) and args[a_start] in ("-n", "-e", "-E"):
                        a_start += 1
                    out = " ".join(args[a_start:])
                elif base == "printf":
                    out = _extract_printf_text(args)
                if out is not None:
                    pipe_buf = [out]
                    last_out = out
                else:
                    return None
        if isinstance(last_out, str) and (_ESC_DOLLAR in last_out or _ESC_BT in last_out):
            last_out = last_out.replace(_ESC_DOLLAR, "$").replace(_ESC_BT, "`")
        return last_out

    def _read_dollar_subst(text, start_idx):
        n = len(text)
        if start_idx + 2 < n and text[start_idx + 2] == "(":
            return None, start_idx
        depth = 1
        j = start_idx + 2
        sq2 = False
        dq2 = False
        pending_hd = []
        while j < n and depth > 0:
            c2 = text[j]
            if c2 == "\\" and not sq2 and j + 1 < n:
                j += 2
                continue
            if not sq2 and c2 == "$" and j + 1 < n and text[j + 1] == "(":
                nested_body, nested_end = _read_dollar_subst(text, j)
                if nested_body is not None:
                    j = nested_end
                    continue
            if c2 == "'" and not dq2:
                sq2 = not sq2
                j += 1
                continue
            if c2 == '"' and not sq2:
                dq2 = not dq2
                j += 1
                continue
            if not sq2 and not dq2:
                if c2 == "<" and j + 1 < n and text[j + 1] == "<":
                    if j + 2 < n and text[j + 2] == "<":
                        j += 3
                        continue
                    delim, strip_tabs, k = _parse_heredoc_delim_at(text, j + 2)
                    if delim:
                        pending_hd.append((delim, strip_tabs))
                    j = k
                    continue
                if c2 == "\n" and pending_hd:
                    j += 1
                    queue = list(pending_hd)
                    pending_hd.clear()
                    for delim, strip_tabs in queue:
                        while j < n:
                            nl = text.find("\n", j)
                            if nl == -1:
                                line = text[j:]
                                j = n
                            else:
                                line = text[j:nl]
                                j = nl + 1
                            raw_no_nl = line.rstrip("\r")
                            cmp_line = raw_no_nl.lstrip("\t") if strip_tabs else raw_no_nl
                            if cmp_line == delim:
                                break
                    continue
                if c2 == "(":
                    depth += 1
                elif c2 == ")":
                    depth -= 1
            j += 1
        if depth == 0:
            return text[start_idx + 2 : j - 1], j
        return None, start_idx

    def _expand_subst_and_vars(tok_str, written_files, cwd, is_local, svars, *, expand_named_vars=True, subst_depth=0):
        out_c = []
        pos = 0
        tlen = len(tok_str)
        named_svars = (
            {k: v for k, v in svars.items() if isinstance(k, str) and not k.isdigit()}
            if (expand_named_vars and isinstance(svars, dict) and svars)
            else None
        )
        while pos < tlen:
            ch = tok_str[pos]
            if ch == "$" and pos + 1 < tlen and tok_str[pos + 1] == "(":
                body, end_p = _read_dollar_subst(tok_str, pos)
                if body is not None:
                    val = (
                        _eval_subst_output(body, written_files, cwd, is_local, svars, subst_depth=subst_depth)
                        if subst_depth <= 4
                        else None
                    )
                    out_c.append(val if val is not None else tok_str[pos:end_p])
                    pos = end_p
                    continue
            if ch == "`":
                body, end_p = _read_backtick_subst(tok_str, pos)
                if body is not None:
                    unesc = re.sub(r'\\(["$`\\])', r"\1", body)
                    val = (
                        _eval_subst_output(unesc, written_files, cwd, is_local, svars, subst_depth=subst_depth)
                        if subst_depth <= 4
                        else None
                    )
                    out_c.append(val if val is not None else tok_str[pos:end_p])
                    pos = end_p
                    continue
            if ch == "$" and named_svars:
                expr, raw_expr, end_p = _read_var_ref(tok_str, pos)
                if raw_expr is not None:
                    out_c.append(_expand_var_expr(expr, raw_expr, named_svars, allow_positional=False))
                    pos = end_p
                    continue
            out_c.append(ch)
            pos += 1
        return "".join(out_c)

    def _read_backtick_subst(text, start_idx):
        n = len(text)
        j = start_idx + 1
        while j < n:
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if text[j] == "`":
                return text[start_idx + 1 : j], j + 1
            j += 1
        return None, start_idx

    def _read_var_ref(text, start_idx):
        n = len(text)
        if start_idx + 1 >= n:
            return None, None, start_idx
        nxt = text[start_idx + 1]
        if nxt == "{":
            depth = 1
            j = start_idx + 2
            while j < n and depth > 0:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth != 0:
                return None, None, start_idx
            expr = text[start_idx + 2 : j]
            raw = text[start_idx : j + 1]
            if _VAR_EXPR_RE.match(expr):
                return expr, raw, j + 1
            return None, raw, j + 1
        if nxt.isalpha() or nxt == "_":
            j = start_idx + 2
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            return text[start_idx + 1 : j], text[start_idx:j], j
        if nxt.isdigit():
            return nxt, text[start_idx : start_idx + 2], start_idx + 2
        return None, None, start_idx

    def _expand_var_expr(expr, raw_expr, svars, *, allow_positional=True, depth=0):
        if expr is None:
            return raw_expr
        m = _VAR_EXPR_RE.match(expr)
        if not m:
            return raw_expr
        name, colon, default = m.group(1), m.group(2), m.group(3)
        if name.isdigit():
            if not allow_positional:
                return raw_expr
            if default is None:
                return svars[name] if name in svars else raw_expr
            if colon == ":":
                if svars.get(name):
                    return svars[name]
                return _expand_var_refs_in_str(default, svars, allow_positional=allow_positional, depth=depth + 1)
            if name in svars:
                return svars[name]
            return _expand_var_refs_in_str(default, svars, allow_positional=allow_positional, depth=depth + 1)
        if default is None:
            return svars[name] if name in svars else raw_expr
        if name in svars:
            if colon == ":":
                if svars[name]:
                    return svars[name]
                return _expand_var_refs_in_str(default, svars, allow_positional=allow_positional, depth=depth + 1)
            return svars[name]
        return raw_expr

    def _expand_var_refs_in_str(text, svars, *, allow_positional=True, depth=0):
        if depth > 4 or "$" not in text:
            return text
        out = []
        pos = 0
        n = len(text)
        while pos < n:
            if text[pos] == "$":
                expr, raw_expr, end_p = _read_var_ref(text, pos)
                if raw_expr is not None:
                    out.append(_expand_var_expr(expr, raw_expr, svars, allow_positional=allow_positional, depth=depth))
                    pos = end_p
                    continue
            out.append(text[pos])
            pos += 1
        return "".join(out)

    def _parse_shell_segments(script_text, shell_vars=None, written_files=None, cwd=None, is_local=True, subst_depth=0):
        svars = shell_vars if isinstance(shell_vars, dict) else {}
        wfiles = written_files if isinstance(written_files, dict) else {}
        can_expand = subst_depth <= 4

        pipelines = []
        cur_pipeline = []
        cur_tokens = []
        cur_redirects = []
        pending_heredocs = []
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

        def _try_expand_dollar_or_backtick(pos):
            nonlocal has_tok
            ch = script_text[pos]
            if ch == "$" and pos + 1 < n and script_text[pos + 1] == "(":
                body, end_p = _read_dollar_subst(script_text, pos)
                if body is not None:
                    has_tok = True
                    cur_tok.append(script_text[pos:end_p])
                    return True, end_p
                return False, pos
            if ch == "`":
                body, end_p = _read_backtick_subst(script_text, pos)
                if body is not None:
                    has_tok = True
                    cur_tok.append(script_text[pos:end_p])
                    return True, end_p
                return False, pos
            if can_expand and ch == "$":
                vname, raw_expr, end_p = _read_var_ref(script_text, pos)
                if raw_expr is not None:
                    has_tok = True
                    cur_tok.append(_expand_var_expr(vname, raw_expr, svars, allow_positional=True))
                    return True, end_p
            return False, pos

        while i < n:
            ch = script_text[i]
            if in_sq:
                if ch == "'":
                    in_sq = False
                elif ch == "$" and i + 1 < n and script_text[i + 1] == "(":
                    has_tok = True
                    cur_tok.append(_ESC_DOLLAR)
                    i += 1
                    continue
                elif ch == "`":
                    has_tok = True
                    cur_tok.append(_ESC_BT)
                    i += 1
                    continue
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
                    if nxt == "$" and i + 2 < n and script_text[i + 2] == "(":
                        has_tok = True
                        cur_tok.append(_ESC_DOLLAR)
                        i += 2
                        continue
                    if nxt == "`":
                        has_tok = True
                        cur_tok.append(_ESC_BT)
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
                    i += 1
                    continue
                if ch in ("$", "`"):
                    handled, end_p = _try_expand_dollar_or_backtick(i)
                    if handled:
                        i = end_p
                        continue
                cur_tok.append(ch)
                i += 1
                continue

            if ch == "#":
                if not has_tok:
                    while i < n and script_text[i] != "\n":
                        i += 1
                    continue
                cur_tok.append(ch)
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                nxt = script_text[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "$" and i + 2 < n and script_text[i + 2] == "(":
                    has_tok = True
                    cur_tok.append(_ESC_DOLLAR)
                    i += 2
                    continue
                if nxt == "`":
                    has_tok = True
                    cur_tok.append(_ESC_BT)
                    i += 2
                    continue
                has_tok = True
                cur_tok.append(nxt)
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
            if ch in ("$", "`"):
                handled, end_p = _try_expand_dollar_or_backtick(i)
                if handled:
                    i = end_p
                    continue
            if ch in " \t\r":
                _flush_tok()
                i += 1
                continue
            if ch == "\n":
                _flush_seg("\n")
                i += 1
                if pending_heredocs:
                    queue = list(pending_heredocs)
                    pending_heredocs.clear()
                    for delim, strip_tabs, target_holder in queue:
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
                        if target_holder is not None:
                            target_holder["heredoc"] = body
                continue
            if ch == "(":
                if i + 1 < n and script_text[i + 1] == "(":
                    depth_p = 2
                    j = i + 2
                    while j < n and depth_p > 0:
                        if script_text[j] == "(":
                            depth_p += 1
                        elif script_text[j] == ")":
                            depth_p -= 1
                        j += 1
                    has_tok = True
                    cur_tok.append(script_text[i:j])
                    i = j
                    continue
                if has_tok and "".join(cur_tok).endswith("="):
                    depth_p = 1
                    j = i + 1
                    sq2 = False
                    dq2 = False
                    while j < n and depth_p > 0:
                        c2 = script_text[j]
                        if c2 == "\\" and not sq2 and j + 1 < n:
                            j += 2
                            continue
                        if c2 == "'" and not dq2:
                            sq2 = not sq2
                        elif c2 == '"' and not sq2:
                            dq2 = not dq2
                        elif not sq2 and not dq2:
                            if c2 == "(":
                                depth_p += 1
                            elif c2 == ")":
                                depth_p -= 1
                        j += 1
                    has_tok = True
                    cur_tok.append(script_text[i:j])
                    i = j
                    continue
                _flush_seg("(")
                i += 1
                continue
            if ch == ")":
                _flush_seg(")")
                i += 1
                continue
            if ch in "{}" and not has_tok and (i + 1 == n or script_text[i + 1] in " \t\r\n;|&()"):
                _flush_seg(ch)
                i += 1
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
                if i + 2 < n and script_text[i + 1] == "<" and script_text[i + 2] == "<":
                    _flush_tok()
                    word, _quoted, j = _consume_redirect("<<<", i + 3)
                    cur_redirects.append(("<<<", word))
                    i = j
                    continue
                if i + 1 < n and script_text[i + 1] == "<":
                    _flush_tok()
                    strip_tabs = False
                    j = i + 2
                    if j < n and script_text[j] == "-":
                        strip_tabs = True
                        j += 1
                    delim, _quoted, j = _consume_redirect("<<", j)
                    if delim:
                        holder = {"heredoc": None}
                        cur_redirects.append(("<<", holder))
                        pending_heredocs.append((delim, strip_tabs, holder))
                    i = j
                    continue
                _flush_tok()
                target, _quoted, j = _consume_redirect("<", i + 1)
                cur_redirects.append(("<", target))
                i = j
                continue
            if ch == ">":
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
        for pipe in pipelines:
            for seg in pipe:
                for op, val in seg["redirects"]:
                    if op == "<<" and isinstance(val, dict) and val.get("heredoc") is not None:
                        seg["heredoc"] = val["heredoc"]
        return pipelines

    def _strip_wrappers(tokens):
        """Strip env/nohup/timeout/nice/stdbuf/command/exec prefixes.

        NEVER strips `command -v / -V / -pv` (pure lookup, returns ([], {})).
        """
        env_vars = {}
        i = 0
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            if tok in SHELL_KEYWORDS:
                i += 1
                continue
            m_as = _ASSIGN_RE.match(tok)
            if m_as:
                env_vars[m_as.group(1)] = m_as.group(2)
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
                    m_as = _ASSIGN_RE.match(t)
                    if m_as:
                        env_vars[m_as.group(1)] = m_as.group(2)
                        i += 1
                        continue
                    break
                continue
            if base == "command":
                j = i + 1
                is_lookup = False
                while j < n and tokens[j].startswith("-") and tokens[j] != "--":
                    fl = tokens[j][1:]
                    if "v" in fl or "V" in fl:
                        is_lookup = True
                        break
                    j += 1
                if is_lookup:
                    return [], {}
                i = j
                if i < n and tokens[i] == "--":
                    i += 1
                continue
            if base in ("nohup", "exec", "time", "builtin", "setsid"):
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
                    i += 1
                continue
            break
        return tokens[i:], env_vars

    def _parse_xargs_args(args):
        placeholders = set()
        i = 0
        n = len(args)
        while i < n:
            tok = args[i]
            if tok == "--":
                i += 1
                break
            if not tok.startswith("-") or tok == "-":
                break
            if tok.startswith("--"):
                if "=" in tok:
                    opt, val = tok.split("=", 1)
                    if opt in XARGS_REPLACE_LONG and val:
                        placeholders.add(val)
                    i += 1
                    continue
                if tok in XARGS_LONG_WITH_ARG:
                    if tok in XARGS_REPLACE_LONG:
                        if i + 1 < n:
                            placeholders.add(args[i + 1])
                        i += 2
                        continue
                    i += 2
                    continue
                i += 1
                continue
            k = 1
            consumed_next = False
            while k < len(tok):
                ch = tok[k]
                if ch in XARGS_SHORT_WITH_ARG:
                    attached = tok[k + 1 :]
                    if attached:
                        val = attached
                    elif i + 1 < n:
                        val = args[i + 1]
                        consumed_next = True
                    else:
                        val = ""
                    if ch in ("I", "J"):
                        placeholders.add(val or "{}")
                    break
                k += 1
            i += 2 if consumed_next else 1
        return placeholders, args[i:]

    def _is_unresolved_var_model(val, xargs_placeholders=None):
        s = str(val or "")
        if _VAR_REF_RE.search(s):
            return True
        if xargs_placeholders:
            for ph in xargs_placeholders:
                if ph and ph in s:
                    return True
        return False

    def _extract_python_inline_payloads(code):
        import ast

        payloads = []
        try:
            tree = ast.parse(code)
        except SyntaxError:
            for m in re.finditer(r"b64decode\(\s*['\"]([A-Za-z0-9+/=\s]{8,})['\"]\s*\)", code):
                if re.search(r"\b(?:system|popen|run|Popen|check_output|check_call|exec|eval)\s*\(", code):
                    dec = _try_decode_base64(m.group(1))
                    if dec:
                        payloads.append(("exec_shell", dec))
            return payloads

        has_exec_call = False
        b64_decoded_candidates = []
        exec_attr_names = {"system", "popen", "run", "call", "check_output", "check_call", "Popen"}
        exec_bare_names = {"exec", "eval"}

        def _call_name(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                return node.attr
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
            if cname == "b64decode" and node.args:
                b64_val = _const_str(node.args[0])
                if b64_val:
                    dec = _try_decode_base64(b64_val)
                    if dec:
                        b64_decoded_candidates.append(dec)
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

    def _is_non_invoking_cli_call(prog, args):
        """Purely offline check: returns True for --help, -v alone, and management subcommands
        (even after leading flags like `claude --plugin-dir /tmp/x mcp list`).
        """
        if any(a in ("--help", "-h", "--version", "-V") for a in args):
            return True
        if "-v" in args:
            exec_flags = {"-p", "--print", "--prompt", "-m", "--model", "-c", "--continue", "-r", "--resume", "exec", "review"}
            has_exec = any(
                a in exec_flags or a.startswith(("--model=", "--prompt=", "--resume=", "--conversation="))
                for a in args if a != "-v"
            )
            has_pos = any(not a.startswith("-") for a in args)
            if not has_exec and not has_pos:
                return True

        subcmds = NON_INVOKE_SUBCMDS.get(prog)
        if subcmds and args:
            flags_with_arg = CLI_LEADING_FLAGS_WITH_ARG.get(prog, set())
            has_prompt_exec = False
            i = 0
            while i < len(args):
                a = args[i]
                if a == "--":
                    break
                if (
                    (a == "-p" and prog not in ("codex", "codex-api"))
                    or a in ("--print", "--prompt", "--single", "--prompt-file", "--prompt-json")
                    or a.startswith(("--prompt=", "--single=", "--prompt-file=", "--prompt-json="))
                ):
                    has_prompt_exec = True
                    break
                if a in flags_with_arg:
                    i += 2
                    continue
                if a.startswith("--") and "=" in a:
                    i += 1
                    continue
                if a.startswith("-") and a != "-":
                    i += 1
                    continue
                if not has_prompt_exec and a in subcmds:
                    return True
                if not has_prompt_exec and prog in ("codex", "codex-api") and a == "cloud":
                    j = i + 1
                    cloud_skip = {"-c", "--config", "--enable", "--disable"}
                    while j < len(args):
                        ca = args[j]
                        if ca == "--":
                            break
                        if ca in cloud_skip:
                            j += 2
                            continue
                        if ca.startswith("--") and "=" in ca:
                            j += 1
                            continue
                        if ca.startswith("-") and ca != "-":
                            j += 1
                            continue
                        return ca in CODEX_CLOUD_NON_INVOKE_SUBCMDS
                    return False
                break
        return False

    def _record_remote_copy(prog, args, cwd, written_files, is_local, remote_files):
        """Track scp/rsync/wsl-cp file copies into remote_files[(host_key, path_or_base)] = content."""
        opts_with_arg = SCP_OPTS_WITH_ARG if prog == "scp" else (RSYNC_OPTS_WITH_ARG if prog == "rsync" else set())
        pos = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--":
                pos.extend(args[i + 1 :])
                break
            if a in opts_with_arg:
                i += 2
                continue
            if a.startswith("-") and a != "-":
                i += 1
                continue
            pos.append(a)
            i += 1
        if len(pos) < 2:
            return
        dest = pos[-1]
        sources = pos[:-1]
        dest_host = None
        dest_path = ""
        if prog == "wsl-cp":
            if dest.startswith("wsl:"):
                dest_host = "wsl"
                dest_path = dest[4:]
            else:
                return
        else:
            m_rem = re.match(r"^([^/:@\s]+@)?([^/:\s]+):(.*)$", dest)
            if not m_rem:
                return
            dest_host = m_rem.group(2)
            dest_path = m_rem.group(3)
        hkeys = _raw_host_keys(dest_host)
        for src in sources:
            if ":" in src and not os.path.isabs(src) and prog != "wsl-cp":
                continue
            content = _read_written_or_local(src, written_files, cwd, is_local)
            if content is None:
                continue
            src_base = os.path.basename(src)
            for hk in hkeys:
                if dest_path and not dest_path.endswith("/") and dest_path not in (".", "~"):
                    remote_files[(hk, dest_path)] = content
                    remote_files[(hk, os.path.normpath(dest_path))] = content
                    remote_files[(hk, os.path.basename(dest_path))] = content
                else:
                    dp = os.path.join(dest_path, src_base) if dest_path else src_base
                    remote_files[(hk, dp)] = content
                    remote_files[(hk, os.path.normpath(dp))] = content
                if src_base:
                    remote_files[(hk, src_base)] = content

    def _extract_for_loops(script_text):
        loops = []
        out_parts = []
        pos = 0
        n = len(script_text)
        while pos < n:
            m = _FOR_HEADER_RE.search(script_text, pos)
            if not m:
                out_parts.append(script_text[pos:])
                break
            body_start = m.end()
            sep_offset = 1 if script_text[m.start()] in ";\n&|" else 0
            out_parts.append(script_text[pos : m.start() + sep_offset])
            var_name = m.group(1)
            raw_items = m.group(2).strip()
            depth_for = 1
            j = body_start
            sq = False
            dq = False
            done_start = -1
            done_end = -1
            while j < n:
                ch = script_text[j]
                if ch == "\\" and not sq and j + 1 < n:
                    j += 2
                    continue
                if ch == "'" and not dq:
                    sq = not sq
                    j += 1
                    continue
                if ch == '"' and not sq:
                    dq = not dq
                    j += 1
                    continue
                if not sq and not dq:
                    if script_text[j : j + 2] == "do" and (j == 0 or script_text[j - 1] in " \t;\n"):
                        if script_text[j : j + 4] == "done" and (j + 4 == n or script_text[j + 4] in " \t;\n|&"):
                            depth_for -= 1
                            if depth_for == 0:
                                done_start = j
                                done_end = j + 4
                                break
                            j += 4
                            continue
                        if j + 2 == n or script_text[j + 2] in " \t;\n":
                            depth_for += 1
                            j += 2
                            continue
                j += 1
            if done_start < 0:
                out_parts.append(script_text[m.start() + sep_offset :])
                break
            body = script_text[body_start:done_start].strip(" \t\r\n;")
            loops.append((var_name, raw_items, body))
            pos = done_end
        return loops, "".join(out_parts)

    invocations = []
    visited_scripts = set()
    remote_files = {}

    def _with_script_args(base_vars, script_args):
        child = {k: v for k, v in (base_vars or {}).items() if not (isinstance(k, str) and k.isdigit())}
        for pos_i, pos_val in enumerate(script_args or (), 1):
            child[str(pos_i)] = pos_val
        return child

    def _inspect_script(
        script_text,
        target_host,
        depth,
        cwd,
        written_files,
        shell_vars=None,
        in_script_file=False,
        xargs_placeholders=None,
        stdin_payloads=None,
    ):
        if depth > MAX_DEPTH or not script_text or not script_text.strip():
            return
        if not _FAST_TRIGGER_RE.search(script_text):
            return
        is_local = _is_raw_host_local(target_host)
        svars = dict(shell_vars) if isinstance(shell_vars, dict) else {}

        # 1. Inspect command substitutions $(...) / `...` (heredoc bodies stripped first!)
        for sub in _extract_command_substitutions(script_text):
            _inspect_script(sub, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)

        # 2. Extract and unroll simple for-loops so bound loop vars resolve cleanly
        for_loops, linear_text = _extract_for_loops(script_text)

        pipelines = _parse_shell_segments(
            linear_text,
            shell_vars=svars,
            written_files=written_files,
            cwd=cwd,
            is_local=is_local,
        )
        for p_idx, pipe in enumerate(pipelines):
            pipe_payloads = []
            pipe_from_literal = False
            for idx, seg in enumerate(pipe):
                raw_tokens = seg["tokens"]
                redirects = seg["redirects"]
                heredoc = seg["heredoc"]
                if not raw_tokens:
                    continue
                tokens, env_vars = _strip_wrappers(raw_tokens)
                if not tokens:
                    if env_vars:
                        for vk, vv in env_vars.items():
                            ev = _expand_subst_and_vars(
                                vv, written_files, cwd, is_local, svars,
                                expand_named_vars=True, subst_depth=0,
                            )
                            if _ESC_DOLLAR in ev or _ESC_BT in ev:
                                ev = ev.replace(_ESC_DOLLAR, "$").replace(_ESC_BT, "`")
                            svars[vk] = ev
                    continue
                if env_vars:
                    new_env = {}
                    for vk, vv in env_vars.items():
                        ev = (
                            _expand_subst_and_vars(
                                vv, written_files, cwd, is_local, svars,
                                expand_named_vars=True, subst_depth=0,
                            )
                            if ("$(" in vv or "`" in vv or "$" in vv) else vv
                        )
                        if _ESC_DOLLAR in ev or _ESC_BT in ev:
                            ev = ev.replace(_ESC_DOLLAR, "$").replace(_ESC_BT, "`")
                        new_env[vk] = ev
                    env_vars = new_env
                # Sequential single-pass expansion of inline $(...) / `...` and named $VAR
                # using the LIVE written_files and svars updated by earlier pipelines.
                if any(("$" in t or "`" in t) for t in tokens):
                    tokens = [
                        _expand_subst_and_vars(
                            t, written_files, cwd, is_local, svars,
                            expand_named_vars=True, subst_depth=0,
                        )
                        if ("$" in t or "`" in t) else t
                        for t in tokens
                    ]
                if any((_ESC_DOLLAR in t or _ESC_BT in t) for t in tokens):
                    tokens = [t.replace(_ESC_DOLLAR, "$").replace(_ESC_BT, "`") for t in tokens]
                cmd_tok = tokens[0]
                base = os.path.basename(cmd_tok)
                args = tokens[1:]

                redir_stdin = []
                if base in SHELL_CMDS or base in PYTHON_CMDS or base in ("ssh", "wsl-shell"):
                    for op, val in redirects:
                        if op == "<<<" and isinstance(val, str):
                            redir_stdin.append(val)
                        elif op == "<" and isinstance(val, str) and val:
                            rc, _rc_disk = _read_written_or_local_ex(val, written_files, cwd, is_local)
                            if rc is not None:
                                redir_stdin.append(rc)
                eff_stdin = (
                    redir_stdin
                    if redir_stdin
                    else (pipe_payloads if pipe_payloads else (stdin_payloads if (p_idx == 0 and idx == 0 and stdin_payloads) else []))
                )

                if base in ("export", "local", "readonly", "declare", "typeset"):
                    for a in args:
                        if a.startswith("-"):
                            continue
                        m_as = _ASSIGN_RE.match(a)
                        if m_as:
                            svars[m_as.group(1)] = m_as.group(2)
                    continue

                if base == "cd" and args:
                    cwd = _norm_script_path(args[0], cwd)
                    continue

                # Track scp / rsync / wsl-cp copies
                if base in ("scp", "rsync", "wsl-cp"):
                    _record_remote_copy(base, args, cwd, written_files, is_local, remote_files)
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # Determine produced text (for write_files or pipe-to-shell)
                produced = None
                produced_literal = False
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
                    elif eff_stdin:
                        produced = "\n".join(eff_stdin)
                elif base == "echo":
                    a_start = 0
                    while a_start < len(args) and args[a_start] in ("-n", "-e", "-E"):
                        a_start += 1
                    produced = " ".join(args[a_start:])
                    produced_literal = True
                elif base == "printf":
                    produced = _extract_printf_text(args)
                    produced_literal = True
                elif base == "tr" and eff_stdin:
                    produced = _apply_tr_filter("\n".join(eff_stdin), args)
                elif base == "tar":
                    tmode, tpayload = _parse_tar_cmd(args, cwd, written_files, is_local, eff_stdin)
                    if tmode == "manifest":
                        produced = tpayload
                    elif tmode == "extract" and isinstance(tpayload, dict):
                        written_files.update(tpayload)
                    pipe_payloads = [produced] if (produced is not None and idx + 1 < len(pipe)) else []
                    pipe_from_literal = False
                    continue
                elif base == "gzip":
                    if any(a in ("-c", "--stdout", "--to-stdout") for a in args):
                        fargs = [a for a in args if not a.startswith("-")]
                        if fargs:
                            raw_src = _read_written_or_local(fargs[0], written_files, cwd, is_local)
                            if raw_src is not None:
                                produced = _encode_gz_manifest(raw_src)
                        elif eff_stdin:
                            produced = _encode_gz_manifest("\n".join(eff_stdin))
                    pipe_payloads = [produced] if (produced is not None and idx + 1 < len(pipe)) else []
                    pipe_from_literal = False
                    continue
                elif base in ("gunzip", "zcat"):
                    if eff_stdin:
                        dec = _decode_gz_manifest("\n".join(eff_stdin))
                        if dec is not None:
                            produced = dec
                    pipe_payloads = [produced] if (produced is not None and idx + 1 < len(pipe)) else []
                    pipe_from_literal = False
                    continue
                elif base == "base64":
                    is_decode, file_args = _parse_base64_args(args)
                    if is_decode:
                        src_b64 = "\n".join(eff_stdin) if eff_stdin else (heredoc if heredoc is not None else "")
                        if file_args and file_args[0] != "-":
                            txt = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                            if txt is not None:
                                src_b64 = txt
                        dec = _try_decode_base64(src_b64)
                        if dec is not None:
                            produced = dec
                    elif file_args and file_args[0] != "-":
                        raw_src = _read_written_or_local(file_args[0], written_files, cwd, is_local)
                        if raw_src is not None:
                            pipe_payloads.append(base64.b64encode(raw_src.encode("utf-8")).decode("ascii"))
                    elif heredoc is not None:
                        produced = base64.b64encode(heredoc.encode("utf-8")).decode("ascii")
                    elif eff_stdin:
                        raw_src = "\n".join(eff_stdin)
                        produced = base64.b64encode(raw_src.encode("utf-8")).decode("ascii")
                elif base == "tee":
                    if eff_stdin:
                        produced = "\n".join(eff_stdin)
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

                if base in NON_EXEC_CMDS:
                    if produced is not None and idx + 1 < len(pipe):
                        pipe_payloads = [produced]
                        pipe_from_literal = produced_literal
                    elif base == "base64":
                        pass
                    else:
                        pipe_payloads = []
                        pipe_from_literal = False
                    continue

                if base == "base64":
                    if produced is not None:
                        pipe_payloads = [produced]
                        pipe_from_literal = False
                    continue

                # xargs unwrapping
                if base == "xargs":
                    placeholders, rem_tokens = _parse_xargs_args(args)
                    if rem_tokens:
                        if placeholders and eff_stdin and pipe_from_literal:
                            items = [ln.strip() for ln in "\n".join(eff_stdin).splitlines() if ln.strip()]
                            if items:
                                for item in items[:20]:
                                    sub_tokens = []
                                    for t in rem_tokens:
                                        nt = t
                                        for ph in placeholders:
                                            if ph:
                                                nt = nt.replace(ph, item)
                                        sub_tokens.append(nt)
                                    sub_cmd = " ".join(shlex.quote(t) for t in sub_tokens)
                                    _inspect_script(sub_cmd, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                                pipe_payloads = []
                                pipe_from_literal = False
                                continue
                        sub_cmd = " ".join(shlex.quote(t) for t in rem_tokens)
                        _inspect_script(
                            sub_cmd, target_host, depth + 1, cwd, written_files, svars,
                            in_script_file=in_script_file,
                            xargs_placeholders=placeholders or xargs_placeholders,
                        )
                    pipe_payloads = []
                    pipe_from_literal = False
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
                        w_written = dict(written_files)
                        for (hk, rpath), rcontent in remote_files.items():
                            if hk == "wsl":
                                w_written[rpath] = rcontent
                        w_stdin = eff_stdin if eff_stdin else ([heredoc] if heredoc is not None else None)
                        _inspect_script(
                            args[c_idx], "wsl", depth + 1, w_cwd, w_written, svars,
                            in_script_file=in_script_file, stdin_payloads=w_stdin,
                        )
                    pipe_payloads = []
                    pipe_from_literal = False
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
                        rem_args = args[j:]
                        rem_written = {}
                        hkeys = _raw_host_keys(ssh_host)
                        for (hk, rpath), rcontent in remote_files.items():
                            if hk in hkeys:
                                rem_written[rpath] = rcontent
                        rem_stdin = eff_stdin if eff_stdin else ([heredoc] if heredoc is not None else None)
                        if rem_args:
                            rem_cmd = " ".join(rem_args)
                            if rem_stdin and re.fullmatch(r"(?:ba|z|da)?sh(?:\s+-s)?", rem_cmd.strip()):
                                _inspect_script("\n".join(rem_stdin), ssh_host, depth + 1, None, rem_written, svars, in_script_file=in_script_file)
                            else:
                                _inspect_script(
                                    rem_cmd, ssh_host, depth + 1, None, rem_written, svars,
                                    in_script_file=in_script_file, stdin_payloads=rem_stdin,
                                )
                        elif rem_stdin:
                            _inspect_script("\n".join(rem_stdin), ssh_host, depth + 1, None, rem_written, svars, in_script_file=in_script_file)
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # Shells: bash / sh / zsh / dash
                if base in SHELL_CMDS:
                    syntax_only = False
                    c_found = False
                    c_script = None
                    j = 0
                    while j < len(args):
                        a = args[j]
                        if a == "--":
                            j += 1
                            break
                        if a == "--noexec":
                            syntax_only = True
                            j += 1
                            continue
                        if re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", a):
                            syntax_only = True
                            j += 1
                            continue
                        if re.fullmatch(r"-[a-zA-Z]*c", a) and j + 1 < len(args):
                            c_script = args[j + 1]
                            c_found = True
                            break
                        if a.startswith("-") and a != "-":
                            j += 1
                            continue
                        break
                    if syntax_only:
                        pipe_payloads = []
                        pipe_from_literal = False
                        continue
                    if heredoc is not None:
                        _inspect_script(heredoc, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                    if c_found and c_script is not None:
                        _inspect_script(c_script, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                    elif not c_found:
                        if j < len(args) and args[j] != "-":
                            spath = args[j]
                            script_args = args[j + 1 :]
                            ns = _norm_script_path(spath, cwd)
                            vkey = (ns, tuple(script_args))
                            if vkey not in visited_scripts:
                                content, is_disk = _read_written_or_local_ex(spath, written_files, cwd, is_local)
                                if content is not None:
                                    visited_scripts.add(vkey)
                                    _inspect_script(
                                        content, target_host, depth + 1, os.path.dirname(ns) or cwd,
                                        written_files, _with_script_args(svars, script_args), in_script_file=is_disk,
                                    )
                        elif eff_stdin:
                            _inspect_script("\n".join(eff_stdin), target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # source / . <script>
                if base in ("source", ".") and args:
                    spath = args[0]
                    script_args = args[1:]
                    ns = _norm_script_path(spath, cwd)
                    vkey = (ns, tuple(script_args))
                    if vkey not in visited_scripts:
                        content, is_disk = _read_written_or_local_ex(spath, written_files, cwd, is_local)
                        if content is not None:
                            visited_scripts.add(vkey)
                            _inspect_script(
                                content, target_host, depth + 1, os.path.dirname(ns) or cwd,
                                written_files, _with_script_args(svars, script_args), in_script_file=is_disk,
                            )
                    pipe_payloads = []
                    pipe_from_literal = False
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
                                _inspect_script(val, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                    else:
                        j = 0
                        while j < len(args) and args[j].startswith("-") and args[j] != "-":
                            if args[j] == "-m" and j + 1 < len(args):
                                j += 2
                                break
                            j += 1
                        if j < len(args) and args[j] != "-":
                            spath = args[j]
                            if os.path.basename(spath) == "llm-call.py":
                                rem = args[j + 1 :]
                                if not any(a in ("--help", "-h", "--version") for a in rem) and any(
                                    a == "--model" or a.startswith("--model=") for a in rem
                                ):
                                    invocations.append({
                                        "kind": "llm_call",
                                        "program": "llm-call.py",
                                        "args": rem,
                                        "env_vars": env_vars,
                                        "raw_host": target_host,
                                        "in_script_file": in_script_file,
                                        "xargs_placeholders": set(xargs_placeholders) if xargs_placeholders else None,
                                    })
                            else:
                                ns = _norm_script_path(spath, cwd)
                                if ns not in visited_scripts:
                                    content, is_disk = _read_written_or_local_ex(spath, written_files, cwd, is_local)
                                    if content is not None:
                                        visited_scripts.add(ns)
                                        for kind, val in _extract_python_inline_payloads(content):
                                            if kind == "exec_shell":
                                                _inspect_script(
                                                    val, target_host, depth + 1, os.path.dirname(ns) or cwd,
                                                    written_files, svars, in_script_file=is_disk,
                                                )
                        else:
                            py_inline_codes = []
                            if heredoc is not None:
                                py_inline_codes.append(heredoc)
                            if eff_stdin:
                                py_inline_codes.append("\n".join(eff_stdin))
                            for py_code in py_inline_codes:
                                for kind, val in _extract_python_inline_payloads(py_code):
                                    if kind == "write_file":
                                        wf_path, wf_content = val
                                        written_files[_norm_script_path(wf_path, cwd)] = wf_content
                                        written_files[wf_path] = wf_content
                                    elif kind == "exec_shell":
                                        _inspect_script(val, target_host, depth + 1, cwd, written_files, svars, in_script_file=in_script_file)
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # Direct llm-call.py invocation
                if base == "llm-call.py":
                    if not any(a in ("--help", "-h", "--version") for a in args) and any(
                        a == "--model" or a.startswith("--model=") for a in args
                    ):
                        invocations.append({
                            "kind": "llm_call",
                            "program": "llm-call.py",
                            "args": args,
                            "env_vars": env_vars,
                            "raw_host": target_host,
                            "in_script_file": in_script_file,
                            "xargs_placeholders": set(xargs_placeholders) if xargs_placeholders else None,
                        })
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # model-verify starts codex itself, once per model
                tested_models = _model_verify_models(args) if base not in NON_EXEC_CMDS else None
                if tested_models is not None:
                    for m in tested_models:
                        invocations.append({
                            "kind": "cli",
                            "program": "codex",
                            "args": ["exec", "-m", m],
                            "env_vars": env_vars,
                            "codex_home": env_vars.get("CODEX_HOME") or svars.get("CODEX_HOME"),
                            "raw_host": target_host,
                            "in_script_file": in_script_file,
                            "xargs_placeholders": set(xargs_placeholders) if xargs_placeholders else None,
                        })
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # Guarded CLIs (skip non-invoking offline before adding!)
                if base in GUARDED_CLIS:
                    if not _is_non_invoking_cli_call(base, args):
                        invocations.append({
                            "kind": "cli",
                            "program": base,
                            "args": args,
                            "env_vars": env_vars,
                            "codex_home": env_vars.get("CODEX_HOME") or svars.get("CODEX_HOME"),
                            "raw_host": target_host,
                            "in_script_file": in_script_file,
                            "xargs_placeholders": set(xargs_placeholders) if xargs_placeholders else None,
                        })
                    pipe_payloads = []
                    pipe_from_literal = False
                    continue

                # Direct execution of written or local script (e.g. ./run.sh, /dir/run.sh, sub/a.sh)
                if "/" in cmd_tok and base not in DIRECT_EXEC_SKIP_CMDS:
                    ns = _norm_script_path(cmd_tok, cwd)
                    vkey = (ns, tuple(args))
                    if ns and ns not in visited_scripts and vkey not in visited_scripts:
                        content, is_disk = _read_written_or_local_ex(cmd_tok, written_files, cwd, is_local)
                        if content is not None:
                            first_line = content.splitlines()[0].casefold() if content else ""
                            is_py_script = ns.endswith(".py") or (first_line.startswith("#!") and "python" in first_line)
                            if is_py_script:
                                visited_scripts.add(ns)
                                for kind, val in _extract_python_inline_payloads(content):
                                    if kind == "exec_shell":
                                        _inspect_script(
                                            val, target_host, depth + 1, os.path.dirname(ns) or cwd,
                                            written_files, svars, in_script_file=is_disk,
                                        )
                            elif content.startswith("#!") or ns.endswith((".sh", ".bash", ".zsh")):
                                visited_scripts.add(vkey)
                                _inspect_script(
                                    content, target_host, depth + 1, os.path.dirname(ns) or cwd,
                                    written_files, _with_script_args(svars, args), in_script_file=is_disk,
                                )

                pipe_payloads = []
                pipe_from_literal = False

        # 3. Unroll extracted for-loops with current svars
        for var_name, raw_items, body in for_loops:
            item_pipes = _parse_shell_segments(raw_items, shell_vars=svars, written_files=written_files, cwd=cwd, is_local=is_local)
            items = []
            for ip in item_pipes:
                for iseg in ip:
                    items.extend(iseg["tokens"])
            if not items:
                items = [raw_items]
            for item in items[:32]:
                loop_vars = dict(svars)
                loop_vars[var_name] = item
                _inspect_script(
                    body, target_host, depth + 1, cwd, written_files, loop_vars,
                    in_script_file=in_script_file, xargs_placeholders=xargs_placeholders,
                )

    init_cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd").strip() else None
    _inspect_script(cmd, default_host, 0, init_cwd, {}, {}, in_script_file=False)

    # FAST EXIT: ZERO network calls and ZERO heavy imports for non-invoking commands!
    if not invocations:
        return _emit_allow(harness)

    # -----------------------------------------------------------------------
    # Network / policy resolution (ONLY reached when an invocation was found)
    # -----------------------------------------------------------------------
    scripts_dir = Path(__file__).resolve().parent.parent / "skills" / "calling-models" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    from _approval_guard import (
        append_approval_audit,
        classify_expensive_family,
        detect_local_host,
        is_known_direct_fallback_model,
        normalize_for_match,
        normalize_host,
        normalize_key,
        verify_transcript_approval,
    )

    _status_cache = {
        "harnesses": None,
        "models": None,
        "harnesses_loaded": False,
        "models_loaded": False,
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

    def _norm_host(raw_h):
        if not raw_h or not str(raw_h).strip():
            if _status_cache["local_host"] is None:
                _status_cache["local_host"] = detect_local_host(_get_harnesses_payload())
            return _status_cache["local_host"]
        return normalize_host(raw_h, _get_harnesses_payload())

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

    def _find_harness_entry(eff_host, hkey):
        hp = _get_harnesses_payload()
        if not isinstance(hp, dict):
            return None
        hs = hp.get("harnesses")
        if not isinstance(hs, list):
            return None
        for item in hs:
            if not isinstance(item, dict):
                continue
            ih = normalize_host(item.get("host"), hp)
            iname = str(item.get("harness") or "").strip().casefold()
            if ih == eff_host and iname == hkey:
                return item
        return None

    def _lookup_models_payload_policy(model):
        mp = _get_models_payload()
        if not isinstance(mp, dict):
            return None, []
        items = mp.get("data")
        if not isinstance(items, list):
            return None, []
        m_norm = normalize_for_match(model)
        m_key = normalize_key(model)
        m_raw_low = str(model or "").strip().casefold()
        has_gated_prefix = m_raw_low.startswith(GATED_MODEL_PREFIXES)

        id_matches = []
        alias_matches = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "")
            use = str((item.get("usage_policy") or {}).get("use") or "").strip().casefold() or "ask_first"
            als = [a for a in (item.get("aliases") or []) if isinstance(a, str) and a]
            cand_aliases = list(als)
            if raw_id:
                cand_aliases.append(raw_id)
            if raw_id and (normalize_for_match(raw_id) == m_norm or normalize_key(raw_id) == m_key):
                id_matches.append((use, cand_aliases))
                continue
            if not has_gated_prefix:
                alias_hit = any(normalize_for_match(a) == m_norm or normalize_key(a) == m_key for a in als)
                tail_hit = False
                if not alias_hit and "/" not in m_raw_low and "/" in raw_id:
                    id_low = raw_id.strip().casefold()
                    if not id_low.startswith(GATED_MODEL_PREFIXES):
                        tail = raw_id.rsplit("/", 1)[-1]
                        tail_hit = (normalize_for_match(tail) == m_norm or normalize_key(tail) == m_key)
                if alias_hit or tail_hit:
                    alias_matches.append((use, cand_aliases))

        matches = id_matches if id_matches else alias_matches
        if not matches:
            return None, []
        merged_aliases = []
        seen = set()
        for _u, als in matches:
            for a in als:
                if a not in seen:
                    seen.add(a)
                    merged_aliases.append(a)
        if all(u == "direct" for u, _a in matches):
            return "direct", merged_aliases
        return "ask_first", merged_aliases

    def _resolve_model_policy_in_entry(model, entry, *, strip_channel_for_entry=False):
        m_norm = normalize_for_match(model)
        if isinstance(entry, dict):
            entry_models = [me for me in (entry.get("models") or []) if isinstance(me, dict)]
            for me in entry_models:
                cand_names = []
                if isinstance(me.get("model"), str):
                    cand_names.append(me["model"])
                for a in (me.get("aliases") or []):
                    if isinstance(a, str):
                        cand_names.append(a)
                if any(normalize_for_match(c) == m_norm for c in cand_names if c):
                    use = str(me.get("use") or "").strip().casefold()
                    return use or "ask_first", [c for c in cand_names if c]
            if strip_channel_for_entry and "/" in str(model or ""):
                prefix, bare = str(model).strip().split("/", 1)
                if prefix.casefold() in CODEX_CHANNEL_PREFIXES and bare.strip():
                    bare_norm = normalize_for_match(bare)
                    for me in entry_models:
                        cand_names = []
                        if isinstance(me.get("model"), str):
                            cand_names.append(me["model"])
                        for a in (me.get("aliases") or []):
                            if isinstance(a, str):
                                cand_names.append(a)
                        if any(normalize_for_match(c) == bare_norm for c in cand_names if c):
                            use = str(me.get("use") or "").strip().casefold()
                            return use or "ask_first", [c for c in cand_names if c]
        hp = _get_harnesses_payload()
        mp_use, mp_aliases = _lookup_models_payload_policy(model)
        if mp_use is not None:
            return mp_use, mp_aliases
        if isinstance(hp, dict) and isinstance(hp.get("harnesses"), list):
            return "ask_first", []
        if is_known_direct_fallback_model(model):
            return "direct", []
        if strip_channel_for_entry and "/" in str(model or ""):
            prefix, bare = str(model).strip().split("/", 1)
            bare = bare.strip()
            if (
                prefix.casefold() in CODEX_CHANNEL_PREFIXES
                and bare
                and normalize_for_match(bare) in ("luna", "gpt-6-luna")
                and is_known_direct_fallback_model(bare)
            ):
                return "direct", []
        return "ask_first", []

    def _strip_toml_comment(line):
        in_sq = False
        in_dq = False
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if ch == "\\" and in_dq and i + 1 < n:
                i += 2
                continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq
            elif ch == '"' and not in_sq:
                in_dq = not in_dq
            elif ch == "#" and not in_sq and not in_dq:
                return line[:i]
            i += 1
        return line

    def _extract_toml_model(toml_text, profile_name=None):
        if not toml_text:
            return None
        try:
            import tomllib  # Python 3.11+
            doc = tomllib.loads(toml_text)
            if isinstance(doc, dict):
                if profile_name is None:
                    m = doc.get("model")
                    if isinstance(m, str) and m.strip():
                        return m.strip()
                    return None
                profs = doc.get("profiles")
                if isinstance(profs, dict) and isinstance(profs.get(profile_name), dict):
                    m = profs[profile_name].get("model")
                    if isinstance(m, str) and m.strip():
                        return m.strip()
                return None
        except ImportError:
            pass
        except Exception:
            return None

        # Python 3.10 fallback parser (handles top-level and [profiles.<name>] / [profiles."<name>"])
        cur_sec = ""
        target_secs = set()
        if profile_name is not None:
            target_secs = {
                f"profiles.{profile_name}",
                f'profiles."{profile_name}"',
                f"profiles.'{profile_name}'",
            }
        for raw_line in toml_text.splitlines():
            line = _strip_toml_comment(raw_line).strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
                inner = line[1:-1].strip()
                inner = re.sub(r"\s*\.\s*", ".", inner)
                cur_sec = inner
                continue
            in_target = (cur_sec == "") if profile_name is None else (cur_sec in target_secs)
            if not in_target:
                continue
            m_kv = re.match(r"^model\s*=\s*(?:\"(.*)\"|'(.*)')\s*$", line)
            if m_kv:
                val = (m_kv.group(1) if m_kv.group(1) is not None else m_kv.group(2)).strip()
                if val:
                    return val
        return None

    def _resolve_codex_profile_model(profile_name, codex_home_override, is_local_target):
        if not is_local_target:
            return None
        prof = str(profile_name or "").strip()
        if (
            not prof
            or "/" in prof
            or "\\" in prof
            or ".." in prof
            or prof.startswith((".", "-"))
        ):
            return None
        codex_home = str(codex_home_override or "").strip() or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        codex_home = os.path.expanduser(codex_home)
        # Layout 1: <codex_home>/<profile>.config.toml (top-level model = "...")
        p1 = os.path.join(codex_home, f"{prof}.config.toml")
        t1 = _safe_read_local_script(p1, None)
        if t1 is not None:
            m1 = _extract_toml_model(t1, profile_name=None)
            if m1:
                return m1
        # Layout 2: <codex_home>/config.toml ([profiles.<profile>] model = "...")
        p2 = os.path.join(codex_home, "config.toml")
        t2 = _safe_read_local_script(p2, None)
        if t2 is not None:
            m2 = _extract_toml_model(t2, profile_name=prof)
            if m2:
                return m2
        return None

    def _find_resumed_session_model(prog, session_id):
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
            cand = os.path.join(home, ".gemini", "antigravity-cli", "brain", sid, ".system_generated", "logs", "transcript.jsonl")
            if os.path.isfile(cand) and not _is_fuse_path(os.path.realpath(cand)):
                try:
                    with open(cand, "r", encoding="utf-8", errors="replace") as fh:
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

    findings = []
    for inv in invocations:
        prog = inv["program"]
        args = inv["args"]
        env_vars = inv["env_vars"]
        in_script_file = inv["in_script_file"]
        xph = inv["xargs_placeholders"]
        raw_host = inv["raw_host"]

        if inv["kind"] == "llm_call":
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
                i += 1
            if not model:
                continue
            if _is_unresolved_var_model(model, xph):
                if in_script_file:
                    continue
                findings.append({"program": "llm-call.py", "model": model, "aliases": [], "host": raw_host or "local", "unresolved_var": True})
                continue
            eff_host = _norm_host(raw_host)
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
                continue
            if isinstance(mp, dict):
                findings.append({"program": "llm-call.py", "model": model, "aliases": aliases, "host": eff_host})
                continue
            if api_low not in ASK_FIRST_APIS and is_known_direct_fallback_model(model):
                continue
            findings.append({"program": "llm-call.py", "model": model, "aliases": aliases, "host": eff_host})
            continue

        # Guarded CLI
        models = []
        resume_id = None
        profile = None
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
                else:
                    m_prof = re.match(r"^\s*profile\s*=\s*['\"]?([^'\"]+)['\"]?\s*$", val)
                    if m_prof:
                        profile = m_prof.group(1).strip()
                i += 2
                continue
            if a.startswith(("--config=", "-c=")) and prog in ("codex", "codex-api"):
                val = a.split("=", 1)[1]
                m_cfg = re.match(r"^\s*model\s*=\s*['\"]?([^'\"]+)['\"]?\s*$", val)
                if m_cfg:
                    models.append(m_cfg.group(1).strip())
                else:
                    m_prof = re.match(r"^\s*profile\s*=\s*['\"]?([^'\"]+)['\"]?\s*$", val)
                    if m_prof:
                        profile = m_prof.group(1).strip()
                i += 1
                continue
            if a in ("-p", "--profile") and i + 1 < len(args) and prog in ("codex", "codex-api"):
                profile = args[i + 1]
                i += 2
                continue
            if a.startswith(("--profile=", "-p=")) and prog in ("codex", "codex-api"):
                profile = a.split("=", 1)[1]
                i += 1
                continue
            if a.startswith("-p") and len(a) > 2 and prog in ("codex", "codex-api"):
                profile = a[2:]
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
            if a in ("resume", "fork") and i + 1 < len(args) and not args[i + 1].startswith("-") and prog in ("codex", "codex-api"):
                resume_id = args[i + 1]
                i += 2
                continue
            i += 1

        if not models:
            if prog in ("agy", "agy-min") and env_vars.get("AGY_MIN_MODEL"):
                models.append(env_vars["AGY_MIN_MODEL"])
            elif prog in ("claude", "claude_old", "claude-old", "claude-launch.sh") and env_vars.get("ANTHROPIC_MODEL"):
                models.append(env_vars["ANTHROPIC_MODEL"])

        if models:
            for m in models:
                if _is_unresolved_var_model(m, xph):
                    if in_script_file:
                        continue
                    findings.append({"program": prog, "model": m, "aliases": [], "host": raw_host or "local", "unresolved_var": True})
                    continue
                eff_host = _norm_host(raw_host)
                entry = _find_harness_entry(eff_host, _canonical_harness_key(prog))
                st, aliases = _resolve_model_policy_in_entry(m, entry, strip_channel_for_entry=(prog in ("codex", "codex-api")))
                if st in ("ask_first", "not_allowed"):
                    findings.append({"program": prog, "model": m, "aliases": aliases, "host": eff_host})
                elif st == "unknown" and classify_expensive_family(m) is not None:
                    findings.append({"program": prog, "model": m, "aliases": aliases, "host": eff_host})
            continue

        if not models and profile and prog in ("codex", "codex-api"):
            eff_host = _norm_host(raw_host)
            is_local_inv = _is_raw_host_local(raw_host)
            prof_model = _resolve_codex_profile_model(profile, inv.get("codex_home"), is_local_inv)
            if prof_model:
                entry = _find_harness_entry(eff_host, _canonical_harness_key(prog))
                st, aliases = _resolve_model_policy_in_entry(prof_model, entry, strip_channel_for_entry=True)
                if st in ("ask_first", "not_allowed"):
                    findings.append({"program": prog, "model": prof_model, "aliases": aliases, "host": eff_host})
                elif st == "unknown" and classify_expensive_family(prof_model) is not None:
                    findings.append({"program": prog, "model": prof_model, "aliases": aliases, "host": eff_host})
                continue
            findings.append({"program": prog, "model": f"codex --profile {profile}", "aliases": [], "host": eff_host})
            continue

        if not models and resume_id:
            resumed = _find_resumed_session_model(prog, resume_id)
            if resumed:
                eff_host = _norm_host(raw_host)
                entry = _find_harness_entry(eff_host, _canonical_harness_key(prog))
                st, aliases = _resolve_model_policy_in_entry(resumed, entry, strip_channel_for_entry=(prog in ("codex", "codex-api")))
                if st in ("ask_first", "not_allowed") or (st == "unknown" and classify_expensive_family(resumed) is not None):
                    findings.append({"program": prog, "model": resumed, "aliases": aliases, "host": eff_host})
                continue

        if prog == "dsh":
            continue
        eff_host = _norm_host(raw_host)
        entry = _find_harness_entry(eff_host, _canonical_harness_key(prog))
        if isinstance(entry, dict):
            def_model = entry.get("default_model")
            if isinstance(def_model, str) and def_model.strip():
                st, aliases = _resolve_model_policy_in_entry(def_model, entry, strip_channel_for_entry=(prog in ("codex", "codex-api")))
                if st == "direct":
                    continue
                findings.append({"program": prog, "model": def_model.strip(), "aliases": aliases, "host": eff_host})
                continue
        findings.append({"program": prog, "model": f"{prog} (default)", "aliases": [prog], "host": eff_host})

    if not findings:
        return _emit_allow(harness)

    # Check unresolved variable/placeholder model names immediately (NO jev call needed)
    for f in findings:
        if f.get("unresolved_var"):
            eff_host = _norm_host(f["host"]) if f["host"] != "local" else _norm_host(None)
            reason = (
                f"已拦截：命令使用了无法在当前命令行静态确定值的变量或占位符作为模型名（{f['program']} / {f['model']}，"
                f"目标机 {eff_host}）。"
                "请把具体模型名直接写在命令里，不要用未解析变量或占位符传模型名。"
            )
            return _emit_deny(harness, reason)

    # Resolve transcript path (fail-closed once an ask_first invocation is confirmed!)
    transcript_path = None
    agy_conv_id = None
    if harness == "agy":
        for container in (data, data.get("common") if isinstance(data.get("common"), dict) else {}):
            raw_cid = container.get("conversationId") or container.get("conversation_id")
            if isinstance(raw_cid, str) and raw_cid.strip():
                agy_conv_id = raw_cid.strip()
                break
        for container in (data, data.get("common") if isinstance(data.get("common"), dict) else {}):
            tp = container.get("transcriptPath") or container.get("transcript_path")
            if isinstance(tp, str) and tp.strip():
                transcript_path = tp.strip()
                break
        if not transcript_path:
            cid = agy_conv_id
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
        remaining = hook_deadline - time.monotonic()
        if remaining < 2.0:
            reason = (
                f"已拦截：命令将调用须先征得用户同意的 CLI/模型（{f['program']} / {f['model']}，"
                f"目标机 {f['host']}；核验结果：hook_timeout（审批核验耗时接近上限））。"
                "请立即停下并向用户说明原因、询问是否同意使用该模型；"
                "不要擅自换别的须批准模型，也不要改用其他命令、脚本或通道绕过。"
            )
            return _emit_deny(harness, reason)
        try:
            res = verify_transcript_approval(
                transcript_path,
                f["model"],
                harness=harness,
                target_aliases=f["aliases"],
                conversation_id=agy_conv_id,
                machine=f.get("host", ""),
                purpose="调用高价/需确认模型",
                timeout_s=min(15.0, remaining),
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
            jev_model=res.jev_model,
            jev_scores=res.jev_scores,
        )

    return _emit_allow(harness)


if __name__ == "__main__":
    raise SystemExit(_fast_main())
