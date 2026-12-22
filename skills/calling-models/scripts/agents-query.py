#!/usr/bin/env python3
"""Query the current model entry table in the private agents-local repository."""

import argparse
import difflib
import fnmatch
import importlib.util
import json
import locale
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request


REMOTE = "git@github.com:DearCaat/agents-local.git"
REMOTE_HTTPS = "https://github.com/DearCaat/agents-local.git"  # SSH 不通的机器（只配了 https Git 认证）
SOURCE = "https://github.com/DearCaat/agents-local/blob"
TABLES = {
    "entries": "local/entries.md",
    "routes": "local/api-routes.tsv",
    "harnesses": "local/harnesses.md",
    "gateway": "local/gateway.md",
    "targets": "local/targets.json",
}
DEFAULT_LIVE_TIMEOUT = 5.0


class MissingFile(RuntimeError):
    """The fetched commit has no file at the requested path (checked with git ls-tree)."""


def _kill_tree(process):
    """Kill the process and everything it started (its process group, or its tree on Windows), then reap it.
    Bounded to about one second in total, so that the next transport still gets most of its share."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=0.7)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=0.3)
    except subprocess.TimeoutExpired:
        pass


def _newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _run(args, *, timeout, env, check=True, encoding="utf-8"):
    """subprocess.run for Git steps. Output goes to temporary files, not pipes, so a descendant that keeps a
    handle open cannot hold the caller past the timeout; on timeout or interrupt (Ctrl-C) the whole process
    tree is killed. Output is decoded only after the command finished, so a timeout is always reported as
    TimeoutExpired. Returns CompletedProcess with text stdout/stderr."""
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(args, env=env, stdout=out, stderr=err, **group)
        try:
            process.wait(timeout=timeout)
        except BaseException:  # TimeoutExpired, KeyboardInterrupt
            _kill_tree(process)
            raise
        out.seek(0)
        err.seek(0)
        # same newline handling as text=True (universal newlines): \r\n and \r become \n
        stdout = _newlines(out.read().decode(encoding))
        stderr = _newlines(err.read().decode(encoding, "replace"))
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def read_tables(paths, deadline=None):
    """Return (commit, {path: text}). deadline is a time.monotonic() value bounding all Git steps together;
    SSH may use at most half of what is left, so https still gets a chance when SSH hangs."""

    def left(share=1.0):
        if deadline is None:
            return 20
        remain = deadline - time.monotonic()
        if remain <= 0:
            raise subprocess.TimeoutExpired("git", 0)
        return min(20, remain * share)

    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ssh_config = next(
        (
            Path(env[key]) / ".git/config"
            for key in ("AGENTS_DATA_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA", "GROK_PLUGIN_DATA")
            if env.get(key)
        ),
        None,
    )
    if "GIT_SSH_COMMAND" not in env and "GIT_SSH" not in env and ssh_config and ssh_config.is_file():
        # Reuse the configured Git authentication without opening the local inventory.
        ssh = _run(
            ["git", "config", "--file", str(ssh_config), "--get", "core.sshCommand"],
            env=env, timeout=min(5, left()), check=False,
            encoding=locale.getpreferredencoding(False),  # git config prints values in the local encoding
        )
        if ssh.returncode == 0 and ssh.stdout.strip():
            env["GIT_SSH_COMMAND"] = ssh.stdout.strip()
    if "GIT_SSH" not in env:
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=5")

    with tempfile.TemporaryDirectory(prefix="agents-query-") as directory:
        git = ["git", "--git-dir", directory]
        _run(git + ["init", "--bare", "--quiet"], env=env, timeout=left())
        try:
            _run(git + ["fetch", "--quiet", "--depth=1", "--no-tags", REMOTE, "refs/heads/main"],
                 env=env, timeout=left(0.5))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            _run(git + ["fetch", "--quiet", "--depth=1", "--no-tags", REMOTE_HTTPS, "refs/heads/main"],
                 env=env, timeout=left())
        commit = _run(git + ["rev-parse", "FETCH_HEAD"], env=env, timeout=left()).stdout.strip()
        listed = _run(git + ["ls-tree", "--name-only", commit, "--", *paths], env=env, timeout=left()).stdout
        listed_paths = {line.strip() for line in listed.splitlines() if line.strip()}
        tables = {}
        for path in paths:
            if path not in listed_paths:
                raise MissingFile(f"该提交里没有这个文件。\n{SOURCE}/{commit}/{path}")
            try:
                tables[path] = _run(git + ["show", f"{commit}:{path}"], env=env, timeout=left()).stdout
            except subprocess.CalledProcessError:
                raise RuntimeError(f"无法读取该提交中的文件。\n{SOURCE}/{commit}/{path}") from None
    return commit, tables


def read_table(path, deadline=None):
    """Return (commit, text). See read_tables() for deadline and transport rules."""
    commit, tables = read_tables([path], deadline=deadline)
    return commit, tables[path]


_ORIG_READ_TABLE = read_table


_QUOTE_CHARS = " \t\r\n「」『』\"'\u201c\u201d\u2018\u2019"


def normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    value = value.strip(_QUOTE_CHARS)
    value = re.sub(r"[、,;；]+", ", ", value)
    value = re.sub(r"\s*,\s*", ", ", value)
    return re.sub(r"[\s-]+", " ", value).strip(" ,")


def matching_entries(table, query):
    heading = ""
    fields = []
    has_entries = False
    for number, line in enumerate(table.splitlines(), 1):
        if line.startswith("## "):
            heading = line.removeprefix("## ")
            fields = []
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
        if cells[0] == "说法":
            fields = cells
            continue
        if not fields or re.fullmatch(r"[:\-]+", cells[0]):
            continue
        aliases = [quoted or code for quoted, code in re.findall(r"「([^」]+)」|`([^`]+)`", cells[0])]
        if len(cells) != len(fields) or not aliases:
            raise RuntimeError(f"入口表第 {number} 行格式无法识别。")
        has_entries = True
        if query in {normalize(alias) for alias in aliases}:
            yield number, heading, dict(zip(fields, cells))
    if not has_entries:
        raise RuntimeError("入口表缺少可识别的登记行。")


def matching_pending_notes(table, query):
    in_pending_section = False
    for number, line in enumerate(table.splitlines(), 1):
        if line.startswith("## "):
            in_pending_section = line == "## 待核"
        if not in_pending_section or not line.startswith("- "):
            continue
        label, separator, detail = line[2:].partition("：")
        if separator and normalize(label.removesuffix(" 裸名").strip("`「」")) == query:
            yield number, detail.strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _load_routes_module():
    path = Path(__file__).resolve().with_name("routes.py")
    spec = importlib.util.spec_from_file_location("agents_routes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_local_file(path, label):
    try:
        return Path(path).read_bytes().decode("utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise RuntimeError(f"{label} is not readable: {path} (link target missing)") from None
        raise RuntimeError(f"{label} is missing: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"{label} is not readable: {path} ({type(exc).__name__})") from None


def _parse_targets_json(text, source_label):
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RuntimeError(f"invalid targets.json ({source_label}): {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("targets"), list):
        raise RuntimeError(f"invalid targets.json ({source_label}): missing targets list")
    return data


def _parse_routes_text(routes_mod, text, source_label):
    rows = routes_mod.parse(text)
    if not routes_mod.usable(rows):
        raise RuntimeError(f"route registry is not usable: {source_label}")
    return rows


def targets_cache_path(routes_mod=None):
    if routes_mod is None:
        routes_mod = _load_routes_module()
    return Path(routes_mod.cache_path()).parent / "targets.json"


def _read_targets_cache(routes_mod, path):
    """Return (record, problem) for cached targets+routes; record is None when missing or invalid."""
    try:
        rec = json.loads(Path(path).read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return None, f"cache {path} unreadable ({type(exc).__name__})"

    ok = (
        isinstance(rec, dict)
        and isinstance(rec.get("commit"), str)
        and routes_mod.COMMIT_RE.fullmatch(rec["commit"])
        and isinstance(rec.get("targets_text"), str)
        and isinstance(rec.get("routes_text"), str)
        and isinstance(rec.get("fetched_at"), (int, float))
        and not isinstance(rec["fetched_at"], bool)
    )
    if ok:
        try:
            ok = math.isfinite(float(rec["fetched_at"]))
        except OverflowError:
            ok = False
    if ok:
        try:
            _parse_targets_json(rec["targets_text"], str(path))
            _parse_routes_text(routes_mod, rec["routes_text"], str(path))
        except RuntimeError:
            ok = False
    if not ok:
        return None, f"cache {path} incomplete or invalid"
    return rec, None


def _fetch_remote_tables(deadline):
    if read_table is _ORIG_READ_TABLE:
        commit, tables = read_tables((TABLES["targets"], TABLES["routes"]), deadline=deadline)
        return commit, tables[TABLES["targets"]], tables[TABLES["routes"]]
    t_commit, targets_text = read_table(TABLES["targets"], deadline=deadline)
    r_commit, routes_text = read_table(TABLES["routes"], deadline=deadline)
    if r_commit != t_commit:
        raise RuntimeError(
            f"remote targets and routes came from different commits ({t_commit[:7]} vs {r_commit[:7]})"
        )
    return t_commit, targets_text, routes_text


def _remote_failure_note(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "remote agents-local timed out"
    if isinstance(exc, subprocess.CalledProcessError):
        return "remote agents-local unreadable"
    if isinstance(exc, FileNotFoundError):
        return "git not found"
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__


def _parse_remote_bundle(routes_mod, commit, targets_text, routes_text):
    source_str = f"{SOURCE}/{commit}/{TABLES['targets']}"
    targets_data = _parse_targets_json(targets_text, source_str)
    route_rows = _parse_routes_text(routes_mod, routes_text, f"{SOURCE}/{commit}/{TABLES['routes']}")
    return targets_data, route_rows, source_str


def load_targets_data(source=None, local_root=None, refresh=False):
    """Load (targets_data, route_rows, source_str) from local override or cached remote origin/main."""
    if source not in (None, "local", "remote"):
        raise RuntimeError(f"unsupported source: {source}")
    routes_mod = _load_routes_module()
    script_dir = Path(__file__).resolve().parent
    skill_dir = script_dir.parent
    override = routes_mod.local_override_dir()
    use_local = source == "local" or (source is None and (local_root is not None or override is not None))

    if use_local:
        local_dir = Path(local_root) if local_root is not None else Path(routes_mod.local_dir(str(skill_dir)))
        targets_path = local_dir / "targets.json"
        routes_path = local_dir / "api-routes.tsv"
        targets_text = _read_local_file(targets_path, "targets.json")
        source_str = str(targets_path)
        targets_data = _parse_targets_json(targets_text, source_str)
        routes_text = _read_local_file(routes_path, "api-routes.tsv")
        route_rows = _parse_routes_text(routes_mod, routes_text, str(routes_path))
        return targets_data, route_rows, source_str

    cache_file = targets_cache_path(routes_mod)
    now = time.time()
    rec, cache_problem = _read_targets_cache(routes_mod, cache_file)
    if not refresh and rec is not None and 0 <= now - rec["fetched_at"] < routes_mod.CACHE_TTL:
        commit = rec["commit"]
        bundle = _parse_remote_bundle(routes_mod, commit, rec["targets_text"], rec["routes_text"])
        print(
            f"agents-query: target registry from cache {cache_file} "
            f"(agents-local@{commit[:7]}, {routes_mod._age_text(rec, now)})",
            file=sys.stderr,
        )
        return bundle

    try:
        commit, targets_text, routes_text = _fetch_remote_tables(
            deadline=time.monotonic() + routes_mod.DISCOVERY_TIMEOUT
        )
        bundle = _parse_remote_bundle(routes_mod, commit, targets_text, routes_text)
    except Exception as exc:
        if rec is not None:
            commit = rec["commit"]
            bundle = _parse_remote_bundle(routes_mod, commit, rec["targets_text"], rec["routes_text"])
            print(
                f"agents-query: target registry from STALE cache {cache_file} "
                f"(agents-local@{commit[:7]}, {routes_mod._age_text(rec, now)}); "
                f"{_remote_failure_note(exc)}",
                file=sys.stderr,
            )
            return bundle
        if cache_problem:
            if isinstance(exc, RuntimeError):
                raise RuntimeError(f"{exc}; {cache_problem}") from None
            print(f"agents-query: {cache_problem}", file=sys.stderr)
        raise

    record = {
        "commit": commit,
        "targets_text": targets_text,
        "routes_text": routes_text,
        "fetched_at": now,
    }
    try:
        routes_mod._write_cache(str(cache_file), record, prefix=".targets_")
    except OSError as exc:
        print(
            f"agents-query: target registry from agents-local@{commit[:7]} "
            f"(not cached: {cache_file}: {type(exc).__name__})",
            file=sys.stderr,
        )
    return bundle


def resolve_credential_value(ref, plugin_dir=None):
    """Resolve a credential_ref cleanly without failing or printing secrets."""
    if not isinstance(ref, str):
        return None
    ref = ref.strip()
    if not ref or ref in ("-", "host-managed", "managed-session") or any(ch.isspace() for ch in ref):
        return None
    if ref.startswith("file:"):
        path = os.path.expanduser(os.path.expandvars(ref[len("file:"):]))
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    name = ref[len("env:"):] if ref.startswith("env:") else ref
    env_val = os.environ.get(name, "").strip()
    if env_val:
        return env_val

    routes_mod = _load_routes_module()
    if plugin_dir is None:
        plugin_dir = Path(__file__).resolve().parents[3]
    creds_path = routes_mod.credentials_file(str(plugin_dir))
    try:
        with open(creds_path, encoding="utf-8") as handle:
            for line in handle:
                match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                if match and match.group(1) == name:
                    value = match.group(2).strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                        value = value[1:-1]
                    if value:
                        return value
    except OSError:
        return None
    return None


def redact_token(text, token):
    if token and isinstance(text, str):
        return text.replace(token, "[REDACTED]")
    return text


def fetch_live_json(url, *, token=None, user_agent=None, timeout=DEFAULT_LIVE_TIMEOUT):
    """GET JSON bypassing ambient proxies and redirects; returns (status, data, error)."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if user_agent:
        headers["User-Agent"] = user_agent
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.getcode()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except OSError:
            raw = b""
        finally:
            exc.close()
        detail = raw.decode("utf-8", "replace").strip()
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                detail = json.dumps(
                    parsed.get("error") or parsed.get("message") or parsed.get("detail") or parsed,
                    ensure_ascii=False,
                )
        except ValueError:
            pass
        msg = f"HTTP {status}" + (f": {detail}" if detail else "")
        return status, None, redact_token(msg, token)[:600]
    except urllib.error.URLError as exc:
        return None, None, redact_token(str(exc.reason), token)[:600]
    except OSError as exc:
        return None, None, redact_token(str(exc), token)[:600]

    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text), None
    except ValueError as exc:
        return status, None, redact_token(f"invalid JSON: {exc}", token)[:600]


def extract_models_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            return payload["data"]
        if isinstance(payload.get("models"), list):
            return payload["models"]
    return None


def compare_tool_model(target, live_models):
    """Compare target capabilities against live /models records -> (verified, mismatches, error)."""
    model_id = target.get("model")
    if not model_id:
        return True, [], None
    rec = None
    for item in live_models:
        if item == model_id:
            rec = item
            break
        if isinstance(item, dict) and item.get("id") == model_id:
            rec = item
            break
    if rec is None:
        return False, [], f"model {model_id!r} not found in live /models"
    if not isinstance(rec, dict):
        return True, [], None

    mismatches = []
    checks = (
        ("allowed_modes", "modes", True),
        ("allowed_efforts", "efforts", True),
        ("default_effort", "default_effort", False),
        ("timeout_s", "timeout_s", False),
    )
    for target_key, live_key, is_list in checks:
        if target.get(target_key) is None:
            continue
        expected = target[target_key]
        actual = rec.get(live_key)
        if is_list:
            if not isinstance(actual, list) or sorted(map(str, expected)) != sorted(map(str, actual)):
                mismatches.append(f"{target_key}: target={expected} live={actual}")
        elif actual != expected:
            mismatches.append(f"{target_key}: target={expected!r} live={actual!r}")
    return len(mismatches) == 0, mismatches, None


def _compact_dict(data, keep_keys=("id", "kind", "state", "ask_first", "source")):
    out = {}
    for key, value in data.items():
        if isinstance(value, dict):
            nested = _compact_dict(value, keep_keys=())
            if nested or key in keep_keys:
                out[key] = nested
            continue
        if key in keep_keys or value not in (None, "", [], {}):
            out[key] = value
    return out


def _routes_index(route_rows):
    index = {}
    for row in route_rows:
        if not row or row[0] == "api_id":
            continue
        index.setdefault(row[0], row)
    return index


def _verify_cpa_tool_live(resolved, timeout):
    tool_base = resolved.get("tool_base_url")
    if resolved.get("kind") != "cpa-tool" or not tool_base:
        return None
    token = resolve_credential_value(resolved.get("credential_ref"))
    status, payload, error = fetch_live_json(f"{tool_base}/models", token=token, timeout=timeout)
    if error is not None:
        return {"verified": False, "error": error}
    models = extract_models_list(payload)
    if models is None:
        return {"verified": False, "error": "live /models response missing models list"}
    verified, mismatches, cmp_error = compare_tool_model(resolved, models)
    live = {"verified": verified}
    if resolved.get("model"):
        live["model"] = resolved["model"]
    else:
        live["models_count"] = len(models)
    if mismatches:
        live["mismatches"] = mismatches
    if cmp_error:
        live["error"] = cmp_error
    return _compact_dict(live, keep_keys=("verified",))


def _enrich_target(target, routes_by_id, source_str=None):
    resolved = dict(target)
    resolved["ask_first"] = bool(target.get("ask_first", False))
    route = routes_by_id.get(target.get("api_id"))
    if route and len(route) >= 7:
        base_url = route[1].strip()
        wire = route[2].strip()
        cred_ref = route[3].strip()
        auth_scheme = route[5].strip()
        route_state = route[6].strip()
        if base_url and base_url != "-":
            resolved["base_url"] = base_url
            if target.get("kind") == "cpa-tool" and target.get("tool"):
                resolved["tool_base_url"] = f"{base_url.rstrip('/')}/{target['tool']}"
        if wire and wire != "-":
            resolved["wire_protocol"] = wire
        if cred_ref and cred_ref != "-":
            resolved["credential_ref"] = cred_ref
        if auth_scheme and auth_scheme != "-":
            resolved["auth_scheme"] = auth_scheme
        if route_state and route_state != "-":
            resolved["route_state"] = route_state
    if target.get("state") == "unavailable":
        resolved["notice"] = _retired_notice(target)
    if source_str is not None:
        resolved["source"] = source_str
    return _compact_dict(resolved)


def _targets_by_id(targets_data):
    out = {}
    for target in targets_data.get("targets") or []:
        if isinstance(target, dict) and isinstance(target.get("id"), str) and target["id"].strip():
            out[target["id"]] = target
    return out


def _match_family(targets_data, query):
    families = targets_data.get("families")
    if not isinstance(families, dict) or not query:
        return None
    for fkey, fobj in families.items():
        if not isinstance(fkey, str) or not isinstance(fobj, dict):
            continue
        keys = {normalize(fkey)}
        for alias in fobj.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                keys.add(normalize(alias))
        if query in keys:
            return fkey, fobj
    return None


def _candidate_summary(target, routes_by_id):
    enriched = _enrich_target(target, routes_by_id)
    keep = (
        "id",
        "model",
        "kind",
        "client",
        "state",
        "ask_first",
        "ask_first_reason",
        "api_id",
        "base_url",
        "tool_base_url",
        "invoke",
        "machines",
        "replacement",
        "notice",
        "reason",
        "notes",
    )
    return _compact_dict({k: enriched.get(k) for k in keep}, keep_keys=("id", "state", "ask_first"))


def _short_note(text, limit=120):
    if not isinstance(text, str):
        return ""
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _tokenize(text):
    return {tok for tok in re.split(r"[\s/_.:,;()\[\]]+", text) if tok}


def _fuzzy_suggestions(targets_data, raw_query, limit=5):
    """Return up to `limit` closest target/family suggestions for a missed query."""
    raw_clean = unicodedata.normalize("NFKC", raw_query or "").casefold().strip(_QUOTE_CHARS)
    query = normalize(raw_query or "")
    if not raw_clean and not query:
        return []

    is_glob = ("*" in raw_clean) or ("?" in raw_clean)
    glob_norm = raw_clean.replace("，", ",").replace("、", ",")
    glob_stem = re.sub(r"[*?]+", "", glob_norm).strip()
    q_tokens = _tokenize(query)

    entries = []
    all_key_owners = {}
    for target in targets_data.get("targets") or []:
        if not isinstance(target, dict):
            continue
        tid = target.get("id")
        if not isinstance(tid, str) or not tid.strip():
            continue
        keys = set()
        raw_keys = set()
        for val in [tid, target.get("model"), *(target.get("aliases") or [])]:
            if isinstance(val, str) and val.strip():
                raw_keys.add(unicodedata.normalize("NFKC", val).casefold().strip(_QUOTE_CHARS))
                keys.add(normalize(val))
        item = {"id": tid, "kind": target.get("kind"), "state": target.get("state")}
        if target.get("model"):
            item["model"] = target["model"]
        note = _short_note(target.get("notes") or target.get("reason") or "")
        if note:
            item["notes"] = note
        entries.append((tid, item, keys, raw_keys))
        for k in keys:
            all_key_owners.setdefault(k, []).append(tid)

    families = targets_data.get("families")
    if isinstance(families, dict):
        for fkey, fobj in families.items():
            if not isinstance(fkey, str) or not isinstance(fobj, dict):
                continue
            fid = f"family:{fkey}"
            keys = {normalize(fkey)}
            raw_keys = {unicodedata.normalize("NFKC", fkey).casefold().strip(_QUOTE_CHARS)}
            for alias in fobj.get("aliases") or []:
                if isinstance(alias, str) and alias.strip():
                    raw_keys.add(unicodedata.normalize("NFKC", alias).casefold().strip(_QUOTE_CHARS))
                    keys.add(normalize(alias))
            item = {"id": fid, "kind": "family", "state": "ambiguous"}
            note = _short_note(fobj.get("note") or "")
            if note:
                item["notes"] = note
            entries.append((fid, item, keys, raw_keys))
            for k in keys:
                all_key_owners.setdefault(k, []).append(fid)

    close_keys = set(difflib.get_close_matches(query, list(all_key_owners), n=limit * 4, cutoff=0.55)) if query else set()
    scored = []
    for entry_id, item, keys, raw_keys in entries:
        best = 0.0
        if is_glob:
            for rk in raw_keys:
                if fnmatch.fnmatchcase(rk, glob_norm) or (glob_stem and rk.startswith(glob_stem)):
                    best = max(best, 100.0 - len(rk) * 0.01)
        if query:
            for k in keys:
                if k == query:
                    best = max(best, 95.0)
                elif len(query) >= 2 and k.startswith(query):
                    best = max(best, 80.0 - len(k) * 0.01)
                elif len(query) >= 2 and query in k:
                    best = max(best, 65.0 - len(k) * 0.01)
                elif len(k) >= 3 and k in query:
                    best = max(best, 55.0 + len(k) * 0.1)
        if q_tokens:
            max_overlap = 0
            for k in keys:
                ov = len(q_tokens & _tokenize(k))
                if ov > max_overlap:
                    max_overlap = ov
            if max_overlap:
                best = max(best, 40.0 + max_overlap * 10.0)
        if query:
            for k in keys:
                if k in close_keys:
                    ratio = difflib.SequenceMatcher(None, query, k).ratio()
                    best = max(best, 20.0 + ratio * 30.0)
        if best > 0.0:
            avail_bonus = 0.5 if item.get("state") == "available" else 0.0
            scored.append((-(best + avail_bonus), entry_id, item))

    scored.sort(key=lambda row: (row[0], row[1]))
    return [_compact_dict(row[2], keep_keys=("id", "state")) for row in scored[:limit]]


def _md_cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        text = "、".join(str(v) for v in value if v not in (None, ""))
    else:
        text = str(value)
    text = re.sub(r"\r?\n+", " ", text).strip()
    return text.replace("|", "\\|")


def _fmt_aliases_cell(target):
    aliases = [a for a in (target.get("aliases") or []) if isinstance(a, str) and a.strip()]
    if not aliases:
        return ""
    return "、".join(f"`{_md_cell(a)}`" for a in aliases)


def _fmt_entry_cell(target, routes_by_id):
    api_id = target.get("api_id") or ""
    route = routes_by_id.get(api_id)
    parts = []
    if api_id:
        parts.append(f"`{_md_cell(api_id)}`")
    if route and len(route) >= 7:
        base_url = route[1].strip()
        if base_url and base_url != "-":
            if target.get("kind") == "cpa-tool" and target.get("tool"):
                parts.append(f"`{base_url.rstrip('/')}/{target['tool']}`")
            else:
                parts.append(f"`{base_url}`")
    if target.get("client"):
        parts.append(f"client={_md_cell(target['client'])}")
    return " ".join(parts)


def _fmt_ask_cell(target):
    if not target.get("ask_first"):
        return "否"
    reason = _md_cell(target.get("ask_first_reason") or "")
    return f"是（{reason}）" if reason else "是"


def _fmt_say_cell(primary, aliases):
    seen = set()
    items = []
    for raw in [primary, *(aliases or [])]:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if not val or val in seen:
            continue
        seen.add(val)
        items.append(f"`{_md_cell(val)}`")
    return "、".join(items)


_TABLE2_STATE_LABELS = {
    "unavailable": "【已下线/不可用】",
    "restricted": "【受限】",
    "unverified": "【待核】",
}


def _retired_notice(target):
    replacement = target.get("replacement")
    if isinstance(replacement, str) and replacement.strip():
        return f"已下线，禁止静默替换：先告诉用户它已下线，问要不要换成 {replacement.strip()}，不要自己换。"
    return "已下线，禁止静默替换：无替代项，先告诉用户它已下线，不要自己换。"


def render_entries_markdown(targets_data, route_rows):
    """Deterministically render local/entries.md from targets.json + api-routes.tsv.

    Every table uses Column 0 == `说法` with backticked id + aliases so older
    agents 0.3.0 `matching_entries()` callers remain 100% compatible.
    """
    routes_by_id = _routes_index(route_rows)
    targets = [t for t in (targets_data.get("targets") or []) if isinstance(t, dict)]
    available = sorted([t for t in targets if t.get("state") == "available"], key=lambda t: t.get("id", ""))
    non_available = sorted(
        [t for t in targets if t.get("state") in ("restricted", "unverified", "unavailable")],
        key=lambda t: ({"unavailable": 0, "restricted": 1, "unverified": 2}.get(t.get("state"), 9), t.get("id", "")),
    )

    updated_at = targets_data.get("updated_at") or ""
    lines = [
        "<!-- GENERATED FROM local/targets.json + local/api-routes.tsv; DO NOT HAND-EDIT -->",
        "",
        "# 入口表",
        "",
        "本表由 `local/targets.json` + `local/api-routes.tsv` 自动生成（勿手改）。"
        + (f"数据日期：`{updated_at}`。" if updated_at else "")
        + "查询请用 `agents-query.py ask <名字>` 或 `agents-query.py resolve <名字> --json`；"
        "修改 `targets.json` / `api-routes.tsv` 后运行 `agents-query.py render-entries --write` 并用 `check-drift.py` 核验。",
        "",
        "## 表一：可用入口",
        "",
        "| 说法 | ID | 模型 | 类型 | 入口 / 通道 | 机器 | 怎么调 | 先问？ | 最近核验 | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for t in available:
        row = [
            _fmt_say_cell(t.get("id", ""), t.get("aliases")),
            f"`{_md_cell(t.get('id', ''))}`",
            f"`{_md_cell(t['model'])}`" if t.get("model") else "",
            _md_cell(t.get("kind", "")),
            _fmt_entry_cell(t, routes_by_id),
            _md_cell(t.get("machines", "")),
            _md_cell(t.get("invoke", "")),
            _fmt_ask_cell(t),
            _md_cell(t.get("verified_at", "")),
            _md_cell(t.get("notes", "")),
        ]
        lines.append("| " + " | ".join(row) + " |")

    lines.extend([
        "",
        "## 表二：受限 / 待核 / 已下线",
        "",
        "| 说法 | ID | 状态 | 替代 | 原因 / 备注 |",
        "|---|---|---|---|---|",
    ])
    for t in non_available:
        details = []
        if t.get("state") == "unavailable":
            details.append(_md_cell(_retired_notice(t)))
        if t.get("reason"):
            details.append(_md_cell(t["reason"]))
        if t.get("notes"):
            details.append(_md_cell(t["notes"]))
        if t.get("invoke") and t.get("state") != "unavailable":
            details.append(f"调用：{_md_cell(t['invoke'])}")
        if t.get("ask_first"):
            details.append(f"先问：{_fmt_ask_cell(t)}")
        row = [
            _fmt_say_cell(t.get("id", ""), t.get("aliases")),
            f"`{_md_cell(t.get('id', ''))}`",
            _TABLE2_STATE_LABELS.get(t.get("state"), _md_cell(t.get("state", ""))),
            f"`{_md_cell(t['replacement'])}`" if t.get("replacement") else "",
            "；".join(details),
        ]
        lines.append("| " + " | ".join(row) + " |")

    families = targets_data.get("families")
    if isinstance(families, dict) and families:
        lines.extend([
            "",
            "## 表三：多候选家族（请按场景选择）",
            "",
            "| 说法 | 候选列表 | 说明 |",
            "|---|---|---|",
        ])
        for fkey in sorted(families):
            fobj = families[fkey]
            if not isinstance(fobj, dict):
                continue
            cands = "、".join(f"`{_md_cell(c)}`" for c in (fobj.get("candidates") or []) if isinstance(c, str) and c.strip())
            lines.append("| " + " | ".join([
                _fmt_say_cell(fkey, fobj.get("aliases")),
                cands,
                _md_cell(fobj.get("note", "")),
            ]) + " |")

    pending_items = []
    for t in sorted(targets, key=lambda item: item.get("id", "")):
        pn = t.get("pending_note")
        if isinstance(pn, str) and pn.strip():
            pending_items.append(f"- `{_md_cell(t.get('id', ''))}`：{_md_cell(pn)}")
    for item in targets_data.get("pending_notes") or []:
        if isinstance(item, str) and item.strip():
            pending_items.append(f"- {_md_cell(item)}")
    if pending_items:
        lines.extend(["", "## 待核", ""])
        lines.extend(pending_items)

    return "\n".join(lines).rstrip("\n") + "\n"

_FALLBACK_STOP_ASK_LINE = "兜底：若上述免问通道均不通，直接向用户说明哪些通道不通并停下来询问是否改用须批准通道，不要轮番空试。"
_LIVE_STATUS_URL = "http://127.0.0.1:8317/tools-status/models"

_PURPOSE_PATTERNS = (
    ("strong_review", re.compile(r"(强模型|比.*强|更强|复核|审查|深.{0,2}推理|深度分析|\breview\b|\bstrong\b)", re.I)),
    ("vision", re.compile(r"(看图|识图|读图|图片|视觉|多模态|\bvision\b|\bimage\b)", re.I)),
    ("judge", re.compile(r"(批量判定|判定|分类|打分|筛查|\bjudge\b|\bnoul\b|\bchoice\b|\bscore\b)", re.I)),
    ("pdf_parse", re.compile(r"(pdf|论文解析|文档解析|解析|\bparse\b)", re.I)),
    ("coding_cheap", re.compile(r"(写代码|看代码|代码|便宜|廉价|杂事|低成本|免费|省钱|\bcheap\b|\bfree\b|\bcoding\b)", re.I)),
    ("overview", re.compile(r"(哪些.{0,4}(?:能用|可用)|能用什么|有什么.{0,4}模型|什么能用|模型列表|可用模型|入口表|清单|\bgateway\b|\bavailable\b|\blist\b)", re.I)),
)

_PURPOSE_SPECS = {
    "strong_review": {
        "title": "强模型 / 复核 / 深度推理",
        "direct": ("gemini4-carbon", "boyue/gpt-6-luna", "yf/deepseek-flash"),
        "ask_first": ("gpt-6.3-astra", "claude-opus", "claude-fable", "claude-sonnet"),
    },
    "vision": {
        "title": "看图 / 多模态",
        "direct": ("gemini4-h", "gemini4-carbon", "jev", "pj-lab/glm-5.3-flash"),
        "ask_first": ("gpt-6.3-astra", "claude-opus", "claude-sonnet"),
    },
    "judge": {
        "title": "批量判定 / 分类 / 打分",
        "direct": ("jev",),
        "ask_first": (),
    },
    "pdf_parse": {
        "title": "PDF / 文档解析",
        "direct": ("mineru", "oxr"),
        "ask_first": (),
    },
    "coding_cheap": {
        "title": "写代码 / 便宜子代理 / 免费低成本",
        "direct": ("codex", "ag/gemini-helium", "auto-free/deepseek-flash", "yf/deepseek-flash"),
        "ask_first": (),
    },
}

_PURPOSE_TAGS = {
    "gemini4-carbon": "免费网页深度推理",
    "gemini4-h": "免费网页看图",
    "boyue/gpt-6-luna": "已授权收费",
    "yf/deepseek-flash": "已授权收费",
    "auto-free/deepseek-flash": "免费",
    "jev": "免费 d3-ultra",
    "mineru": "免费",
    "oxr": "免费",
    "pj-lab/glm-5.3-flash": "免费能读图；勿用 wb/glm-5.3-flash，看不到图",
    "codex": "默认 gpt-6-luna/max",
    "ag/gemini-helium": "原生 agy-min，禁直调 API",
}


def _match_purpose(name):
    raw = unicodedata.normalize("NFKC", name or "").strip()
    if not raw:
        return None
    for key, pattern in _PURPOSE_PATTERNS:
        if pattern.search(raw):
            return key
    return None


def _short_source_label(source_str):
    if not source_str:
        return "targets.json"
    m = re.search(r"/blob/([0-9a-f]{7,40})/", source_str)
    if m:
        return f"agents-local@{m.group(1)[:7]}"
    p = Path(source_str)
    if p.name:
        return f"{p.parent.name}/{p.name}" if p.parent.name else p.name
    return source_str


def _bare_cmd(target):
    invoke = str(target.get("invoke") or "").strip()
    if not invoke:
        return ""
    tid = target.get("id") or ""
    if tid == "codex":
        m = re.search(r"(codex exec\b[^；]+)", invoke)
        cmd = m.group(1).strip() if m else invoke.split("；", 1)[0].strip()
    else:
        cmd = invoke.split("（", 1)[0].split("；", 1)[0].strip()
    cmd = re.sub(r"(?:/[A-Za-z0-9._-]+)+/(?=(?:cpa-gemini|llm-call\.py|tool-call\.py|codex|agy-min)\b)", "", cmd)
    cmd = cmd.replace("--in <jsonl>", "--in <in.jsonl>").replace("--out <jsonl>", "--out <out.jsonl>")
    if cmd.startswith("llm-call.py") and "--in " not in cmd:
        cmd += " --in <in.jsonl> --out <out.jsonl>"
    return cmd


def _purpose_tag(tid, target, purpose):
    if tid == "gemini4-carbon" and purpose == "vision":
        return "免费网页看图"
    if tid == "jev":
        sc = target.get("suggested_concurrency")
        if purpose == "judge":
            return f"免费双 H100，建议并发 {sc}" if sc is not None else "免费双 H100"
        return "免费 d3-ultra，支持 image 判定"
    if tid in ("mineru", "oxr"):
        sc = target.get("suggested_concurrency")
        return f"免费，建议并发 {sc}" if sc is not None else "免费"
    return _PURPOSE_TAGS.get(tid, "")


def _fetch_live_status_line(timeout=1.5):
    if os.environ.get("AGENTS_DISABLE_LIVE_STATUS") == "1":
        return "- 实时健康(8317)：已跳过"
    _, payload, err = fetch_live_json(_LIVE_STATUS_URL, token=None, timeout=timeout)
    if err is not None:
        return f"- 实时健康(8317)：暂不可达（{_short_note(err, 60)}）"
    models = extract_models_list(payload)
    if models is None:
        return "- 实时健康(8317)：返回格式异常"
    ok_count = 0
    degraded = []
    other = []
    for item in models:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "").strip().lower()
        mid = str(item.get("id") or "?")
        if st == "ok":
            ok_count += 1
        elif st == "degraded":
            degraded.append(mid)
        else:
            other.append(f"{mid}:{st or '?'}")
    parts = [f"ok {ok_count}"]
    if degraded:
        shown = ", ".join(degraded[:3]) + (f" 等{len(degraded)}个" if len(degraded) > 3 else "")
        parts.append(f"degraded {len(degraded)}（{shown}）")
    if other:
        shown = ", ".join(other[:2]) + (f" 等{len(other)}个" if len(other) > 2 else "")
        parts.append(f"异常 {len(other)}（{shown}）")
    return "- 实时健康(8317)：" + " / ".join(parts)


def _format_purpose_output(purpose, targets_data, source_str):
    by_id = _targets_by_id(targets_data)
    avail = {tid: t for tid, t in by_id.items() if t.get("state") == "available"}
    src = _short_source_label(source_str)

    if purpose == "overview":
        def pick_free(ids):
            return [tid for tid in ids if tid in avail and not avail[tid].get("ask_first")]

        def pick_ask(ids):
            return [tid for tid in ids if tid in avail and avail[tid].get("ask_first")]

        sr = pick_free(("gemini4-carbon", "boyue/gpt-6-luna", "yf/deepseek-flash"))
        vis = pick_free(("gemini4-h", "gemini4-carbon", "jev", "pj-lab/glm-5.3-flash"))
        jdg = pick_free(("jev",))
        pdf = pick_free(("mineru", "oxr"))
        cod = pick_free(("codex", "ag/gemini-helium", "auto-free/deepseek-flash", "yf/deepseek-flash"))
        ask_list = pick_ask((
            "gpt-6.3-astra", "claude-opus", "claude-fable", "claude-sonnet",
            "gemini4-carbon", "boyue/gpt-6-luna", "yf/deepseek-flash", "pj-lab/glm-5.3-flash",
        ))
        vela_note = "；vela 已下线" if by_id.get("vela", {}).get("state") == "unavailable" else ""
        jdg_sc = avail["jev"].get("suggested_concurrency") if "jev" in avail else None
        jdg_txt = f"jev（tool-call.py jev --model d3-ultra{f'，并发 {jdg_sc}' if jdg_sc is not None else ''}{vela_note}）" if jdg else f"无可用免问入口{vela_note}"
        pdf_parts = [f"{tid}（并发 {avail[tid]['suggested_concurrency']}）" if avail[tid].get("suggested_concurrency") is not None else tid for tid in pdf]
        cod_parts = []
        for tid in cod:
            if tid == "codex":
                cod_parts.append("codex（codex exec -m gpt-6-luna）")
            elif tid == "ag/gemini-helium":
                cod_parts.append("ag/gemini-helium（agy-min）")
            else:
                cod_parts.append(tid)
        cod_parts.append("Claude 原生 haiku")
        lines = [
            f"可用入口总览（来源：{src}；细分查 agents-query.py ask <用途>）",
            f"- 强模型/复核（免问）：{'、'.join(sr) or '无'}（cpa-gemini / llm-call.py）",
            f"- 看图（免问）：{'、'.join(vis) or '无'}（cpa-gemini / tool-call.py / llm-call.py）",
            f"- 批量判定（免问）：{jdg_txt}",
            f"- PDF/文档解析（免问）：{'、'.join(pdf_parts) or '无'}（tool-call.py）",
            f"- 写代码/便宜（免问）：{'、'.join(cod_parts)}",
            f"- 须先问用户（默认拦截，含原生子代理）：{'、'.join(ask_list) or '无'}",
            _fetch_live_status_line(timeout=1.5),
            _FALLBACK_STOP_ASK_LINE,
        ]
        return "\n".join(lines[:10])

    spec = _PURPOSE_SPECS[purpose]
    direct_items = []
    ask_items = []
    for tid in spec["direct"]:
        t = avail.get(tid)
        if t is None:
            continue
        if t.get("ask_first"):
            ask_items.append(tid)
        else:
            direct_items.append((tid, t))
    for tid in spec["ask_first"]:
        t = avail.get(tid)
        if t is not None and t.get("ask_first") and tid not in ask_items:
            ask_items.append(tid)

    lines = [f"用途：{spec['title']}（来源：{src}）", "可直接用（免问）："]
    if purpose == "vision" and "gemini4-h" in [k for k, _ in direct_items] and "gemini4-carbon" in [k for k, _ in direct_items]:
        h_cmd = _bare_cmd(avail["gemini4-h"])
        lines.append(f"- gemini4-h / gemini4-carbon（免费网页看图）：{h_cmd}")
        direct_items = [(k, v) for k, v in direct_items if k not in ("gemini4-h", "gemini4-carbon")]
    for tid, t in direct_items:
        tag = _purpose_tag(tid, t, purpose)
        cmd = _bare_cmd(t)
        label = f"{tid}（{tag}）" if tag else tid
        lines.append(f"- {label}：{cmd}" if cmd else f"- {label}")
    if purpose == "coding_cheap":
        lines.append("- Claude 原生 haiku 子代理（免问；API yf/claude-haiku-* 及原生 opus/fable/sonnet 须先问）")
    if len(lines) == 2:
        lines.append("- （当前 targets.json 无可用免问入口）")

    if purpose == "judge" and by_id.get("vela", {}).get("state") == "unavailable":
        lines.append("提示：vela 已下线不可静默替换；通用大模型须先问用户，不可擅自顶替。")
    if ask_items:
        lines.append(f"须先问用户（未问严禁调用，含宿主原生子代理；llm-call.py 默认拦截）：{'、'.join(ask_items)}。")
    lines.append(_FALLBACK_STOP_ASK_LINE)
    return "\n".join(lines[:10])


def _resolve_with_bundle(name, targets_data, route_rows, source_str, *, live=False, timeout=DEFAULT_LIVE_TIMEOUT):
    routes_by_id = _routes_index(route_rows)
    query = normalize(name)

    family_hit = _match_family(targets_data, query)
    if family_hit is not None:
        fkey, fobj = family_hit
        by_id = _targets_by_id(targets_data)
        cand_ids = [c for c in (fobj.get("candidates") or []) if isinstance(c, str) and c.strip()]
        candidates = [_candidate_summary(by_id[c], routes_by_id) for c in cand_ids if c in by_id]
        result = {
            "status": "ambiguous",
            "family": fkey,
            "matches": cand_ids,
            "source": source_str,
        }
        if fobj.get("note"):
            result["note"] = fobj["note"]
        if candidates:
            result["candidates"] = candidates
        return result

    matches = []
    for target in targets_data["targets"]:
        if not isinstance(target, dict):
            continue
        candidates = set()
        if isinstance(target.get("id"), str) and target["id"].strip():
            candidates.add(normalize(target["id"]))
        for alias in target.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                candidates.add(normalize(alias))
        if query and query in candidates:
            matches.append(target)

    if not matches:
        result = {"status": "not_found", "source": source_str}
        suggestions = _fuzzy_suggestions(targets_data, name)
        if suggestions:
            result["suggestions"] = suggestions
        return result
    if len(matches) > 1:
        return {
            "status": "ambiguous",
            "matches": [m.get("id", "") for m in matches],
            "candidates": [_candidate_summary(m, routes_by_id) for m in matches],
            "source": source_str,
        }

    resolved = _enrich_target(matches[0], routes_by_id, source_str)
    if live:
        live_info = _verify_cpa_tool_live(resolved, timeout)
        if live_info is not None:
            resolved["live"] = live_info
    return _compact_dict(resolved)


def ask_target_or_purpose(name, *, source=None, refresh=False, local_root=None):
    targets_data, route_rows, source_str = load_targets_data(source=source, local_root=local_root, refresh=refresh)
    result = _resolve_with_bundle(name, targets_data, route_rows, source_str)
    if result.get("status") == "not_found":
        purpose = _match_purpose(name)
        if purpose is not None:
            return _format_purpose_output(purpose, targets_data, source_str), 0
    return _format_ask_result(name, result)


def resolve_target(name, *, source=None, live=False, refresh=False, timeout=DEFAULT_LIVE_TIMEOUT, local_root=None):
    """Resolve a target by id, alias, or family and enrich it from api-routes.tsv."""
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("--timeout must be a positive finite number")
    targets_data, route_rows, source_str = load_targets_data(source=source, local_root=local_root, refresh=refresh)
    return _resolve_with_bundle(name, targets_data, route_rows, source_str, live=live, timeout=timeout)


def _format_resolved_text(resolved):
    lines = []
    for key, value in resolved.items():
        if isinstance(value, (list, dict, bool)):
            formatted = json.dumps(value, ensure_ascii=False)
        else:
            formatted = str(value)
        lines.append(f"{key}  {formatted}")
    return "\n".join(lines)


_STATE_LABELS = {
    "available": "可用 (available)",
    "restricted": "受限 (restricted)",
    "unverified": "未验收 (unverified)",
    "unavailable": "已下线/不可用 (unavailable)",
}


def _format_candidate_block(cand):
    parts = [f"- {cand.get('id', '')}  [{_STATE_LABELS.get(cand.get('state'), cand.get('state', ''))}]"]
    meta = []
    if cand.get("model"):
        meta.append(f"模型={cand['model']}")
    if cand.get("kind"):
        meta.append(f"类型={cand['kind']}")
    if cand.get("client"):
        meta.append(f"客户端={cand['client']}")
    if cand.get("api_id"):
        ep = cand.get("tool_base_url") or cand.get("base_url") or ""
        meta.append(f"通道={cand['api_id']}" + (f" ({ep})" if ep else ""))
    if cand.get("machines"):
        meta.append(f"机器={cand['machines']}")
    if cand.get("ask_first"):
        reason = cand.get("ask_first_reason")
        meta.append("先问文浩=是" + (f"（{reason}）" if reason else ""))
    else:
        meta.append("先问文浩=否")
    if meta:
        parts.append("  " + " | ".join(meta))
    if cand.get("invoke"):
        parts.append(f"  怎么调: {cand['invoke']}")
    if cand.get("state") == "unavailable":
        parts.append(f"  提示: {cand.get('notice') or _retired_notice(cand)}")
    if cand.get("replacement"):
        parts.append(f"  替代: {cand['replacement']}")
    if cand.get("notes"):
        parts.append(f"  备注: {cand['notes']}")
    elif cand.get("reason"):
        parts.append(f"  原因: {cand['reason']}")
    return "\n".join(parts)


def _format_ask_result(name, result):
    status = result.get("status")
    source = result.get("source", "")
    if status == "not_found":
        lines = [f"未精确登记：{name}"]
        suggestions = result.get("suggestions") or []
        if suggestions:
            lines.append("最接近的候选：")
            for item in suggestions:
                bits = [f"- {item.get('id', '')}"]
                if item.get("model"):
                    bits.append(f"model={item['model']}")
                if item.get("state"):
                    bits.append(f"state={item['state']}")
                if item.get("notes"):
                    bits.append(item["notes"])
                lines.append("  ".join(bits))
        else:
            lines.append("（无相近候选；可查 agents-query.py show targets、agentbus_peers 或问文浩）")
        if source:
            lines.append(f"来源  {source}")
        return "\n".join(lines), 1

    if status == "ambiguous":
        lines = ["有多个候选，请按场景选择："]
        if result.get("family"):
            lines.append(f"家族  {result['family']}")
        if result.get("note"):
            lines.append(f"说明  {result['note']}")
        candidates = result.get("candidates") or []
        if candidates:
            for cand in candidates:
                lines.append(_format_candidate_block(cand))
        else:
            for mid in result.get("matches") or []:
                lines.append(f"- {mid}")
        if source:
            lines.append(f"来源  {source}")
        return "\n".join(lines), 0

    state = result.get("state")
    if state == "unavailable":
        lines = [
            f"状态  {_STATE_LABELS['unavailable']}",
            f"名称/ID  {result.get('id', '')}",
            f"提示  {result.get('notice') or _retired_notice(result)}",
        ]
        if result.get("model"):
            lines.append(f"模型  {result['model']}")
        lines.append(f"原因  {result.get('reason') or '已下线/不可用'}")
        if result.get("replacement"):
            lines.append(f"替代  {result['replacement']}")
        if result.get("notes"):
            lines.append(f"备注  {result['notes']}")
        if source:
            lines.append(f"来源  {source}")
        return "\n".join(lines), 0

    lines = [
        f"名称/ID  {result.get('id', '')}",
        f"状态  {_STATE_LABELS.get(state, state)}",
    ]
    if result.get("aliases"):
        lines.append(f"别名  {', '.join(result['aliases'])}")
    if result.get("model"):
        lines.append(f"模型  {result['model']}")
    entry_parts = []
    if result.get("api_id"):
        entry_parts.append(result["api_id"])
    ep = result.get("tool_base_url") or result.get("base_url")
    if ep:
        entry_parts.append(ep)
    if result.get("wire_protocol"):
        entry_parts.append(result["wire_protocol"])
    if result.get("client"):
        entry_parts.append(f"client={result['client']}")
    if entry_parts:
        lines.append(f"通道/入口  {' / '.join(entry_parts)}")
    if result.get("machines"):
        lines.append(f"机器  {result['machines']}")
    if result.get("invoke"):
        lines.append(f"怎么调  {result['invoke']}")
    if result.get("ask_first"):
        reason = result.get("ask_first_reason")
        lines.append("先问文浩？  是" + (f"（{reason}）" if reason else ""))
    else:
        lines.append("先问文浩？  否")
    if result.get("suggested_concurrency") is not None:
        lines.append(f"建议并发  {result['suggested_concurrency']}")
    if result.get("verified_at"):
        lines.append(f"最近核验  {result['verified_at']}")
    if result.get("reason"):
        lines.append(f"原因  {result['reason']}")
    if result.get("replacement"):
        lines.append(f"替代  {result['replacement']}")
    if result.get("notes"):
        lines.append(f"备注  {result['notes']}")
    if result.get("pending_note"):
        lines.append(f"待核  {result['pending_note']}")
    if source:
        lines.append(f"来源  {source}")
    return "\n".join(lines), 0


def _run_resolve(args):
    result = resolve_target(
        args.name,
        source=args.source,
        live=args.live,
        refresh=args.refresh,
        timeout=args.timeout,
    )
    status = result.get("status")
    if status == "not_found":
        msg_lines = [f"未找到目标：{args.name}"]
        for item in result.get("suggestions") or []:
            msg_lines.append(f"  相近候选: {item.get('id', '')} ({item.get('state', '')})")
        msg_lines.append(result["source"])
        print("\n".join(msg_lines), file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 1
    if status == "ambiguous":
        head = f"名称对应多个目标：{', '.join(result['matches'])}"
        if result.get("family"):
            head = f"名称命中家族 {result['family']}：{', '.join(result['matches'])}"
        lines = [head]
        if result.get("note"):
            lines.append(f"说明：{result['note']}")
        for cand in result.get("candidates") or []:
            lines.append(f"  - {cand.get('id', '')}: state={cand.get('state', '')}, model={cand.get('model', '')}")
        lines.append(result["source"])
        print("\n".join(lines), file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        return 1

    if result.get("state") != "available":
        reason = result.get("reason") or f"state={result.get('state')}"
        replacement = result.get("replacement")
        if result.get("state") == "unavailable":
            msg = f"目标不可用 (unavailable): {result.get('notice') or _retired_notice(result)} 原因: {reason}"
        else:
            msg = f"目标不可用 ({result.get('state')}): {reason}"
        if replacement:
            msg += f" -> replacement={replacement}"
        print(msg, file=sys.stderr)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(_format_resolved_text(result))
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(_format_resolved_text(result))
    return 0


def _run_render_entries(args):
    routes_mod = _load_routes_module()
    local_root = args.local_dir
    if args.write and local_root is None:
        override = routes_mod.local_override_dir()
        if override is None:
            raise RuntimeError("--write requires --local-dir or AGENTS_LOCAL_ROOT")
        local_root = override
    if local_root is not None:
        targets_data, route_rows, _ = load_targets_data(source="local", local_root=local_root)
    else:
        targets_data, route_rows, _ = load_targets_data(source=None)
    rendered = render_entries_markdown(targets_data, route_rows)
    if args.write:
        target_path = Path(local_root) / "entries.md"
        fd, tmp_name = tempfile.mkstemp(prefix=".entries_", suffix=".tmp", dir=str(target_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(rendered)
            os.replace(tmp_name, target_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        print(f"wrote {target_path}", file=sys.stderr)
    else:
        print(rendered, end="")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("ask", help="look up a registered name, alias, or family from targets.json")
    ask.add_argument("name")
    ask.add_argument(
        "--source",
        choices=("remote", "local"),
        default=None,
        help="where to read targets.json and api-routes.tsv (default: local if AGENTS_LOCAL_ROOT is set, else remote)",
    )
    ask.add_argument("--refresh", action="store_true", help="bypass the 300s remote cache")
    show = commands.add_parser("show", help="read a reference table")
    show.add_argument("table", choices=TABLES)
    show.add_argument(
        "--source",
        choices=("remote", "local"),
        default=None,
        help="where to read the table (default: local if AGENTS_LOCAL_ROOT is set, else remote)",
    )
    resolve = commands.add_parser("resolve", help="resolve a target from targets.json and api-routes.tsv")
    resolve.add_argument("name")
    resolve.add_argument("--json", action="store_true", help="emit compact JSON to stdout")
    resolve.add_argument("--live", action="store_true", help="verify cpa-tool targets against live /models")
    resolve.add_argument(
        "--source",
        choices=("remote", "local"),
        default=None,
        help="where to read targets.json and api-routes.tsv (default: local if AGENTS_LOCAL_ROOT is set, else remote)",
    )
    resolve.add_argument(
        "--refresh",
        action="store_true",
        help="bypass the 300s remote cache and fetch live origin/main",
    )
    resolve.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_LIVE_TIMEOUT,
        help=f"HTTP timeout in seconds for --live (default: {DEFAULT_LIVE_TIMEOUT})",
    )
    render = commands.add_parser("render-entries", help="render local/entries.md from targets.json and api-routes.tsv")
    render.add_argument("--local-dir", default=None, help="directory containing targets.json and api-routes.tsv")
    render.add_argument("--write", action="store_true", help="atomically write <local-dir>/entries.md")
    args = parser.parse_args()

    try:
        if args.command == "resolve":
            return _run_resolve(args)
        if args.command == "render-entries":
            return _run_render_entries(args)
        if args.command == "ask":
            text, rc = ask_target_or_purpose(args.name, source=args.source, refresh=args.refresh)
            print(text, file=(sys.stdout if rc == 0 else sys.stderr))
            return rc

        path = TABLES[args.table]
        routes_mod = _load_routes_module()
        override = routes_mod.local_override_dir()
        use_local = args.source == "local" or (args.source is None and override is not None)
        if use_local:
            local_dir = Path(override) if override is not None else Path(routes_mod.local_dir(str(Path(__file__).resolve().parent.parent)))
            file_path = local_dir / Path(path).name
            table = _read_local_file(file_path, Path(path).name)
            print(str(file_path), file=sys.stderr)
            print(table, end="")
            return 0
        commit, table = read_table(path)
        source = f"{SOURCE}/{commit}/{path}"
        print(source, file=sys.stderr)
        print(table, end="")
        return 0
    except FileNotFoundError:
        print("当前环境找不到 Git，无法查询入口表。", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("读取入口表超时。", file=sys.stderr)
    except subprocess.CalledProcessError as error:
        if "Permission denied (publickey)" in (error.stderr or ""):
            print("GitHub SSH 认证失败。请检查私有仓库的读取授权。", file=sys.stderr)
        else:
            print("读取 GitHub 私有仓库失败。请检查网络和仓库读取授权。", file=sys.stderr)
    except UnicodeError:
        print("入口表无法按 UTF-8 读取。", file=sys.stderr)
    except RuntimeError as error:
        print(error, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
