"""实体登记：模型别名解析、配置指纹去重、节点/suite/case 登记。"""

import hashlib
import json
import re
import shlex
from typing import Any

from .normalize import METRIC_SEED, RATE
from .security import redact, redact_cmd

_FLAG_ALIASES = {
    "tp": "tensor_parallel_size",
    "pp": "pipeline_parallel_size",
    "dcp": "decode_context_parallel_size",
}

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_FLAGS_RE = re.compile(r"(^|\s)-{1,2}[A-Za-z]")


def canonical_key(key: str) -> str:
    k = key.strip().lstrip("-").lower().replace("-", "_")
    return _FLAG_ALIASES.get(k, k)


def _scalar(value: str):
    if _INT_RE.match(value):
        return int(value)
    if _FLOAT_RE.match(value):
        f = float(value)
        return int(f) if f.is_integer() else f
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    return value


def parse_serve_flags(text: str) -> dict[str, Any]:
    """把 serve 命令行参数解析为与顺序无关的规范 dict。"""
    tokens = shlex.split(text)
    flags: dict[str, Any] = {}
    positional: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("-") and not _INT_RE.match(tok) and not _FLOAT_RE.match(tok):
            if "=" in tok:
                key, value = tok.split("=", 1)
                flags[canonical_key(key)] = _scalar(value)
            elif i + 1 < len(tokens) and (
                not tokens[i + 1].startswith("-")
                or _INT_RE.match(tokens[i + 1])
                or _FLOAT_RE.match(tokens[i + 1])
            ):
                flags[canonical_key(tok)] = _scalar(tokens[i + 1])
                i += 1
            else:
                flags[canonical_key(tok)] = True
        else:
            positional.append(tok)
        i += 1
    if positional:
        flags["_args"] = positional
    return flags


def normalize_params(params: Any) -> Any:
    if isinstance(params, str):
        if _FLAGS_RE.search(params):
            return normalize_params(parse_serve_flags(params))
        return _scalar(params)
    if isinstance(params, dict):
        out: dict[str, Any] = {}
        for k, v in params.items():
            out[canonical_key(str(k))] = normalize_params(v)
        return dict(sorted(out.items()))
    if isinstance(params, list):
        return [normalize_params(v) for v in params]
    if isinstance(params, bool):
        return params
    if isinstance(params, int):
        return params
    if isinstance(params, float):
        return int(params) if params.is_integer() else params
    return params


def config_fingerprint(params: Any) -> str:
    canonical = normalize_params(params)
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Flags whose value is a secret: they must not take part in the identity hash.
_SECRET_PARAM_KEYS = {"api_key", "api_token", "token", "hf_token"}


def serve_params(serve_cmd: Any) -> dict[str, Any]:
    """Explicit flags of the recorded serve command, without secrets or argv[0..].

    The serve command is what actually ran, so these values belong to the
    configuration identity even when the manifest's ``params`` is incomplete.
    """
    if not isinstance(serve_cmd, str) or not serve_cmd.strip():
        return {}
    try:
        flags = parse_serve_flags(serve_cmd)
    except ValueError:
        return {}
    flags.pop("_args", None)
    return {k: v for k, v in flags.items() if k not in _SECRET_PARAM_KEYS}


DOCKER_BOOL_FLAGS = {
    "privileged", "rm", "d", "i", "t", "it", "itd", "tty", "interactive", "init",
    "detach", "publish_all", "no_healthcheck", "read_only", "oom_kill_disable",
    "sig_proxy", "help",
}
DOCKER_KEY_ALIASES = {
    "net": "network", "network": "network", "e": "container_env", "env": "container_env",
    "v": "mounts", "volume": "mounts", "p": "ports", "publish": "ports",
    "h": "hostname", "u": "user", "w": "workdir", "m": "memory",
    "cap_add": "cap_add", "device": "devices", "name": "container_name",
    "shm_size": "shm_size", "runtime": "runtime", "ipc": "ipc", "pid": "pid",
}
DOCKER_KEY_ORDER = [
    "container_name", "image", "network", "runtime", "shm_size", "privileged",
    "ipc", "pid", "ports", "mounts", "container_env", "cap_add", "ulimit",
]


def image_identity(ref: Any) -> Any:
    """镜像 identity：去掉 registry/namespace 与 _with_ray 后缀，仅保留 name:tag。

    镜像仓库（registry/namespace）只代表获取渠道，不代表配置本身；同一
    name:tag 从不同仓库拉取不应把配置拆成两份。
    """
    if not isinstance(ref, str) or not ref.strip():
        return ref
    return ref.strip().split("/")[-1].replace("_with_ray", "")


def docker_canon(key: str) -> str:
    k = key.lstrip("-").lower().replace("-", "_")
    return DOCKER_KEY_ALIASES.get(k, k)


def _parse_docker_run(cmd: Any) -> tuple[dict, str]:
    """解析 docker run：返回 (参数 dict（image 为原始完整引用）, 镜像原始 token)。"""
    if not isinstance(cmd, str) or not cmd.strip():
        return {}, ""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return {}, ""
    try:
        start = tokens.index("run") + 1
    except ValueError:
        return {}, ""
    out: dict = {}
    positional: list[str] = []

    def _add(key: str, value):
        key = docker_canon(key)
        if key in out:
            if not isinstance(out[key], list):
                out[key] = [out[key]]
            out[key].append(value)
        else:
            out[key] = value

    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--") and "=" in tok:
            key, value = tok.split("=", 1)
            _add(key, value)
        elif tok.startswith("--"):
            key = docker_canon(tok)
            if key in DOCKER_BOOL_FLAGS:
                _add(key, True)
            elif i + 1 < len(tokens):
                _add(key, tokens[i + 1])
                i += 1
            else:
                _add(key, True)
        elif tok.startswith("-") and len(tok) > 1:
            if len(tok) > 2:
                i += 1
                continue
            key = docker_canon(tok)
            if key in DOCKER_BOOL_FLAGS or i + 1 >= len(tokens):
                _add(key, True)
            else:
                _add(key, tokens[i + 1])
                i += 1
        else:
            positional.append(tok)
        i += 1
    image = positional[-1] if positional else ""
    if image:
        out["image"] = image
    return out, image


def docker_args(cmd: Any) -> dict:
    """docker run 参数（image 归一为 name:tag，忽略 registry/namespace），供对比展示。"""
    args, image = _parse_docker_run(cmd)
    if image:
        args["image"] = image_identity(image)
    return args


def normalize_docker_image(cmd: Any) -> str:
    """docker 命令内的镜像引用归一为 name:tag（忽略 registry/namespace 与 _with_ray）。"""
    text = " ".join(str(cmd or "").split())
    if not text:
        return ""
    _, image = _parse_docker_run(text)
    if not image:
        return text
    idx = text.rfind(image)
    if idx < 0:
        return text
    return text[:idx] + image_identity(image) + text[idx + len(image):]


def _identity_env(env: Any) -> dict:
    """Environment variables that carry information; ``***`` means "redacted/unknown".

    Values stay literal strings: ``1`` and ``001`` (or ``1`` and ``1.0``) are
    different environment values, so numeric coercion would collapse two distinct
    deployments into one configuration.
    """
    if not isinstance(env, dict):
        return {}
    out = {}
    for key, value in sorted(env.items()):
        text = str(value)
        if text == "***":
            continue
        out[str(key)] = text
    return out


def config_identity(params: Any, deploy: Any = None) -> tuple[str, dict]:
    """Fingerprint a configuration by everything that defines the served model.

    ``config_fingerprint`` only sees the declared parameters, which let a
    configuration whose serve command switched cudagraph mode (or any other flag
    that is not declared) collide with the previous one. The identity therefore
    merges the declared parameters with the flags parsed from the recorded
    ``deploy.serve_cmd`` and the exported model environment; the serve command
    wins on conflicts because it is the record of what actually ran. The docker
    image is keyed by ``name:tag`` only — pulling the same image from another
    registry is the same configuration, not a new one.

    Returns ``(fingerprint, params_to_store)``. Without a deploy the result is
    identical to ``config_fingerprint``.
    """
    merged: dict[str, Any] = {}
    normalized = normalize_params(params) if params is not None else {}
    if isinstance(normalized, dict):
        merged.update(normalized)
    else:
        merged["_params"] = normalized
    deploy_norm = normalize_deploy(deploy) if deploy else {}
    merged.update(serve_params(deploy_norm.get("serve_cmd")))
    payload: dict[str, Any] = {}
    env = _identity_env(deploy_norm.get("env"))
    if env:
        payload["env"] = env
    docker = normalize_docker_image(deploy_norm.get("docker_cmd"))
    if docker:
        payload["docker"] = docker
    if not payload:
        return config_fingerprint(merged), merged
    payload["params"] = merged
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), merged


def _normalize_env(env: Any) -> dict:
    """env 支持 dict、'K=V' 字符串列表、或多行/空格分隔的 K=V 文本。"""
    pairs: list[str] = []
    if isinstance(env, dict):
        out = {str(k): str(v) for k, v in env.items() if v is not None}
        return redact(out)
    if isinstance(env, str):
        for line in env.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            pairs.extend(shlex.split(line))
    elif isinstance(env, list):
        pairs = [str(item) for item in env]
    else:
        raise ValueError("deploy.env 必须是对象、K=V 列表或 K=V 文本")
    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"deploy.env 条目缺少 '=': {pair}")
        key, value = pair.split("=", 1)
        out[key.strip()] = value
    return redact(out)


def normalize_deploy(deploy: Any) -> dict:
    """部署信息归一化：docker_cmd/env/serve_cmd/extra_cmds + 来源等附加字段；敏感值脱敏。

    extra_cmds：附加启动/编排命令列表，形如
    {"extra_cmds": [{"title": "head · ray start --head", "cmd": "docker exec ... ray start --head", "note": "..."}]}
    不参与配置指纹（指纹仅由 params 决定）。
    """
    if deploy is None:
        return {}
    if not isinstance(deploy, dict):
        raise ValueError("deploy 必须是 JSON 对象")
    out: dict = {}
    for key in ("docker_cmd", "serve_cmd"):
        val = deploy.get(key)
        if val is None:
            continue
        if not isinstance(val, str):
            raise ValueError(f"deploy.{key} 必须是字符串")
        val = val.strip()
        if val:
            out[key] = redact_cmd(val)
    if deploy.get("env") is not None:
        out["env"] = _normalize_env(deploy["env"])
    extra = deploy.get("extra_cmds")
    if extra is not None:
        if not isinstance(extra, list):
            raise ValueError("deploy.extra_cmds 必须是数组")
        items = []
        for item in extra:
            if not isinstance(item, dict) or not item.get("cmd"):
                raise ValueError("deploy.extra_cmds 每项必须是含 cmd 的对象")
            if not isinstance(item["cmd"], str):
                raise ValueError("deploy.extra_cmds[].cmd 必须是字符串")
            cmd = redact_cmd(item["cmd"].strip())
            if not cmd:
                continue
            entry = {"cmd": cmd}
            title = item.get("title")
            if title not in (None, ""):
                entry["title"] = redact_cmd(str(title).strip())
            note = item.get("note")
            if note not in (None, ""):
                entry["note"] = redact_cmd(str(note).strip())
            items.append(entry)
        if items:
            out["extra_cmds"] = items
    for key, val in deploy.items():
        if key in ("docker_cmd", "serve_cmd", "env", "extra_cmds") or val is None:
            continue
        if isinstance(val, str):
            out[key] = redact_cmd(val)
        elif isinstance(val, (dict, list)):
            out[key] = redact(val)
        else:
            out[key] = val
    return out


def seed_metric_defs(conn) -> None:
    conn.execute("UPDATE metric_def SET display_name = '实际接受率' WHERE key = ?"
                 " AND display_name = '投机解码接受率'", (RATE,))
    for key, display, unit, direction in METRIC_SEED:
        conn.execute(
            "INSERT OR IGNORE INTO metric_def(key, display_name, unit, direction) VALUES(?,?,?,?)",
            (key, display, unit, direction),
        )


def resolve_model(conn, name: str, aliases: list[str] | None = None) -> dict:
    aliases = [a for a in (aliases or []) if a and a != name]
    candidates = {name, *aliases}
    rows = conn.execute("SELECT * FROM model").fetchall()
    for row in rows:
        existing = {row["name"], *json.loads(row["aliases"])}
        if existing & candidates:
            merged = sorted((existing | candidates) - {row["name"]})
            conn.execute(
                "UPDATE model SET aliases = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), row["id"]),
            )
            return dict(conn.execute("SELECT * FROM model WHERE id = ?", (row["id"],)).fetchone())
    cur = conn.execute(
        "INSERT INTO model(name, aliases) VALUES(?,?)",
        (name, json.dumps(sorted(set(aliases)), ensure_ascii=False)),
    )
    return dict(conn.execute("SELECT * FROM model WHERE id = ?", (cur.lastrowid,)).fetchone())


def _deploy_signature(deploy: dict) -> dict:
    """Canonical deployment signature for the parts identity cannot fully cover.

    Flags are order-independent and secrets/redacted env values are ignored, so a
    redeclared command does not fork a config; positional serve arguments (the
    model path, for example) still distinguish genuinely different deployments.
    """
    serve_cmd = str(deploy.get("serve_cmd") or "").strip()
    args: list = []
    flags: dict = {}
    if serve_cmd:
        try:
            parsed = parse_serve_flags(serve_cmd)
        except ValueError:
            return {"serve_cmd": " ".join(serve_cmd.split())}
        args = list(parsed.pop("_args", []) or [])
        flags = {k: v for k, v in parsed.items() if k not in _SECRET_PARAM_KEYS}
    return {
        "serve_args": args,
        "serve_flags": flags,
        "docker_cmd": normalize_docker_image(deploy.get("docker_cmd")),
        "env": _identity_env(deploy.get("env")),
    }


def _params_cover_declared(stored: Any, declared: Any) -> bool:
    """Whether stored (possibly deploy-merged) params cover an import's declared params."""
    if isinstance(stored, dict) and isinstance(declared, dict):
        return all(stored.get(key) == value for key, value in declared.items())
    return stored == declared


def _merge_deploy(current: dict, incoming: dict) -> dict:
    """Keep the stored deployment, refreshing commands and appending extra_cmds."""
    merged = dict(current)
    for key, val in incoming.items():
        if key == "extra_cmds" or val in (None, "", [], {}):
            continue
        merged[key] = val
    extra = list(merged.get("extra_cmds") or [])
    seen = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in extra}
    for item in incoming.get("extra_cmds") or []:
        marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if marker not in seen:
            extra.append(item)
            seen.add(marker)
    if extra:
        merged["extra_cmds"] = extra
    return merged


def _config_with_identity(conn, model_id: int, fp: str, deploy_norm: dict):
    """按当前 identity 找回只有镜像仓库不同的历史配置行。

    旧版本把整条 docker 命令（含镜像 registry）计入指纹，同一个配置从不同仓库
    拉取会留下两条记录。这里用当前规则重算已有配置的身份：命中即视为同一配置，
    并优先选择原始 deploy（含同一仓库）完全一致的那条，保证重复导入仍落在原行上。
    """
    candidates = []
    for other in conn.execute("SELECT * FROM config_set WHERE model_id = ?",
                              (model_id,)).fetchall():
        try:
            params = json.loads(other["params"] or "{}")
            deploy = json.loads(other["deploy"] or "{}")
            same_identity = config_identity(params, deploy)[0] == fp
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        if same_identity:
            candidates.append((other, deploy))
    if not candidates:
        return None
    for row, deploy in candidates:
        if deploy == deploy_norm:
            return row
    return candidates[0][0]


def register_config(conn, model_id: int, name: str, params: Any, notes: str | None = None,
                    deploy: Any = None):
    """Register a configuration set, keyed by ``config_identity``.

    A configuration is append-only evidence: if the same declared params arrive
    with a different deployment record (another serve command, image or model
    environment), the existing row is left untouched and a separate
    configuration is registered. Overwriting it would relabel every run that was
    imported earlier with a command it never ran. An image pulled from another
    registry (same ``name:tag``) is the same configuration.
    """
    deploy_norm = normalize_deploy(deploy) if deploy is not None else {}
    fp, stored = config_identity(params, deploy_norm)
    row = conn.execute(
        "SELECT * FROM config_set WHERE model_id = ? AND fingerprint = ?", (model_id, fp)
    ).fetchone()
    if row is None:
        row = _config_with_identity(conn, model_id, fp, deploy_norm)
    if row:
        current = json.loads(row["deploy"] or "{}")
        if deploy_norm and _deploy_signature(current) != _deploy_signature(deploy_norm):
            salt = json.dumps(_deploy_signature(deploy_norm), sort_keys=True, ensure_ascii=False)
            fp = hashlib.sha256((fp + salt).encode("utf-8")).hexdigest()
            row = conn.execute(
                "SELECT * FROM config_set WHERE model_id = ? AND fingerprint = ?",
                (model_id, fp),
            ).fetchone()
        if row:
            merged = _merge_deploy(json.loads(row["deploy"] or "{}"), deploy_norm)
            if merged != json.loads(row["deploy"] or "{}"):
                conn.execute("UPDATE config_set SET deploy = ? WHERE id = ?",
                             (json.dumps(merged, ensure_ascii=False), row["id"]))
            return dict(conn.execute("SELECT * FROM config_set WHERE id = ?",
                                     (row["id"],)).fetchone()), False
    if not deploy_norm:
        # An import without a deployment record makes no claim about how the model
        # was served. Reuse the single existing configuration with the same
        # declared params instead of forking a params-only duplicate.
        candidates = [
            dict(other) for other in conn.execute(
                "SELECT * FROM config_set WHERE model_id = ?", (model_id,)).fetchall()
            if _params_cover_declared(
                normalize_params(json.loads(other["params"] or "{}")), stored)
        ]
        if len(candidates) == 1:
            return candidates[0], False
    base_name = name
    n = 1
    while True:
        named = conn.execute(
            "SELECT id, fingerprint FROM config_set WHERE model_id = ? AND name = ?",
            (model_id, name),
        ).fetchone()
        if named is None:
            break
        suffix = fp[:6] if n == 1 else f"{fp[:6]}-{n}"
        name = f"{base_name}-{suffix}"
        n += 1
    cur = conn.execute(
        "INSERT INTO config_set(model_id, name, params, fingerprint, notes, deploy)"
        " VALUES(?,?,?,?,?,?)",
        (model_id, name, json.dumps(stored, ensure_ascii=False), fp, notes,
         json.dumps(deploy_norm, ensure_ascii=False)),
    )
    return dict(conn.execute("SELECT * FROM config_set WHERE id = ?", (cur.lastrowid,)).fetchone()), True


def register_node(conn, label: str, description: str | None = None) -> dict:
    row = conn.execute("SELECT * FROM node WHERE label = ?", (label,)).fetchone()
    if row:
        return dict(row)
    cur = conn.execute("INSERT INTO node(label, description) VALUES(?,?)", (label, description))
    return dict(conn.execute("SELECT * FROM node WHERE id = ?", (cur.lastrowid,)).fetchone())


def ensure_suite(conn, key: str, name: str | None = None, description: str | None = None) -> dict:
    row = conn.execute("SELECT * FROM suite WHERE key = ?", (key,)).fetchone()
    if row:
        return dict(row)
    cur = conn.execute(
        "INSERT INTO suite(key, name, description) VALUES(?,?,?)", (key, name or key, description)
    )
    return dict(conn.execute("SELECT * FROM suite WHERE id = ?", (cur.lastrowid,)).fetchone())


def ensure_case(conn, suite_id: int, case_key: str, params: dict | None = None,
                description: str = "", sort_order: int = 0) -> dict:
    row = conn.execute(
        "SELECT * FROM test_case WHERE suite_id = ? AND case_key = ?", (suite_id, case_key)
    ).fetchone()
    if row:
        return dict(row)
    cur = conn.execute(
        "INSERT INTO test_case(suite_id, case_key, description, params, sort_order) VALUES(?,?,?,?,?)",
        (suite_id, case_key, description, json.dumps(params or {}, ensure_ascii=False), sort_order),
    )
    return dict(conn.execute("SELECT * FROM test_case WHERE id = ?", (cur.lastrowid,)).fetchone())
