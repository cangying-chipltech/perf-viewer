"""读取侧聚合查询，供 API 与页面共用。"""

import json
from datetime import datetime, timezone

from .config import DEFAULT_SCORING
from .normalize import COUNTS, ESTIMATE, RATE, RATES, rate_mean
from .groups import group_configs
from .scope import effective_scenario_ids, parse_config_ids, parse_source_scenario_ids
from .scoring import cached_comparison


def _parse_ts(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _latest_ts(rows):
    latest, latest_dt = None, None
    for r in rows:
        dt = _parse_ts(r["ended_at"] or r["started_at"])
        if dt is None:
            continue
        if latest_dt is None or dt > latest_dt:
            latest_dt, latest = dt, r["ended_at"] or r["started_at"]
    return latest


def _in_clause(ids):
    ids = list(ids)
    if not ids:
        return None, []
    return ",".join("?" * len(ids)), ids


def _parse_config(row: dict) -> dict:
    row["params"] = json.loads(row["params"])
    row["deploy"] = json.loads(row.get("deploy") or "{}")
    return row


def pk_gap_configs(conn, scenario_id: int, config_id: int | None) -> list[dict]:
    """返回场景内有数据、但与给定配置所在聚合组没有共同 case 的聚合配置。"""
    if not config_id:
        return []
    scenario = conn.execute("SELECT config_ids FROM scenario WHERE id = ?",
                            (scenario_id,)).fetchone()
    selected_config_ids = parse_config_ids(scenario["config_ids"] if scenario else None)
    config_ph = ",".join("?" * len(selected_config_ids))
    config_clause = (f" AND r.config_id IN ({config_ph})"
                     if selected_config_ids else "")
    scope_ids = effective_scenario_ids(conn, scenario_id)
    scope_ph = ",".join("?" * len(scope_ids))
    suite_ids = [r["suite_id"] for r in conn.execute(
        f"SELECT DISTINCT suite_id FROM scenario_suite"
        f" WHERE scenario_id IN ({scope_ph})", scope_ids).fetchall()]
    if not suite_ids:
        return []
    ph, params = _in_clause(suite_ids)
    rows = conn.execute(
        f"SELECT DISTINCT r.config_id AS id, c.name, c.params FROM run r"
        f" JOIN config_set c ON c.id = r.config_id"
        f" WHERE r.suite_id IN ({ph}) AND r.valid = 1 AND r.excluded = 0"
        f" AND r.scenario_id IN ({scope_ph}){config_clause}"
        f" ORDER BY r.config_id",
        (*params, *scope_ids, *selected_config_ids)).fetchall()
    groups = group_configs([dict(r) for r in rows])
    candidate = next((g for g in groups
                      if any(c["id"] == config_id for c in g["configs"])), None)
    if candidate is None:
        return []
    gaps = []
    for group in groups:
        if group is candidate:
            continue
        common = None
        for ca in candidate["configs"]:
            for cb in group["configs"]:
                common = conn.execute(
                    f"SELECT 1 FROM case_result a"
                    f" JOIN run ra ON ra.id = a.run_id"
                    f" JOIN case_result b ON b.case_id = a.case_id"
                    f" JOIN run rb ON rb.id = b.run_id"
                    f" WHERE ra.config_id = ? AND rb.config_id = ?"
                    f" AND ra.suite_id IN ({ph}) AND rb.suite_id IN ({ph})"
                    f" AND ra.valid = 1 AND ra.excluded = 0"
                    f" AND rb.valid = 1 AND rb.excluded = 0"
                    f" AND ra.scenario_id IN ({scope_ph})"
                    f" AND rb.scenario_id IN ({scope_ph}) LIMIT 1",
                    (ca["id"], cb["id"], *params, *params,
                     *scope_ids, *scope_ids)).fetchone()
                if common:
                    break
            if common:
                break
        if not common:
            gaps.append({"id": group["id"], "name": group["label"]})
    return gaps


def model_summaries(conn) -> list[dict]:
    models = [dict(r) for r in conn.execute("SELECT * FROM model ORDER BY name").fetchall()]
    if not models:
        return []
    ph, params = _in_clause(m["id"] for m in models)
    scenarios = [dict(r) for r in conn.execute(
        f"SELECT * FROM scenario WHERE model_id IN ({ph}) ORDER BY id", params).fetchall()]
    scen_by_model: dict = {}
    for s in scenarios:
        scen_by_model.setdefault(s["model_id"], []).append(s)
    counts = {r["model_id"]: r["n"] for r in conn.execute(
        f"SELECT model_id, COUNT(*) AS n FROM run WHERE model_id IN ({ph}) GROUP BY model_id",
        params).fetchall()}
    ts_by_model: dict = {}
    for r in conn.execute(
            f"SELECT model_id, ended_at, started_at FROM run WHERE model_id IN ({ph})",
            params).fetchall():
        ts_by_model.setdefault(r["model_id"], []).append(r)
    best_ids = {s["best_config_id"] for s in scenarios if s["best_config_id"]}
    best_map: dict = {}
    if best_ids:
        bph, bparams = _in_clause(best_ids)
        best_map = {r["id"]: _parse_config(dict(r)) for r in conn.execute(
            f"SELECT * FROM config_set WHERE id IN ({bph})", bparams).fetchall()}
    out = []
    for m in models:
        scen_summaries = []
        for s in scen_by_model.get(m["id"], []):
            gaps = pk_gap_configs(conn, s["id"], s["best_config_id"])
            scen_summaries.append({
                "id": s["id"], "name": s["name"], "best_status": s["best_status"],
                "best_config": best_map.get(s["best_config_id"]), "best_reason": s["best_reason"],
                "best_pk_gaps": gaps,
                "best_status_effective": "undetermined" if gaps else s["best_status"],
            })
        out.append({
            "id": m["id"], "name": m["name"], "aliases": json.loads(m["aliases"]),
            "notes": m["notes"], "scenario_count": len(scen_summaries),
            "run_count": counts.get(m["id"], 0),
            "last_updated": _latest_ts(ts_by_model.get(m["id"], [])),
            "scenarios": scen_summaries,
        })
    return out


def model_detail(conn, name: str) -> dict | None:
    row = conn.execute("SELECT * FROM model WHERE name = ?", (name,)).fetchone()
    if not row and name.isdigit():
        row = conn.execute("SELECT * FROM model WHERE id = ?", (int(name),)).fetchone()
    if not row:
        row = next((r for r in conn.execute("SELECT * FROM model").fetchall()
                    if name in json.loads(r["aliases"])), None)
    if not row:
        return None
    m = dict(row)
    scenarios = [dict(r) for r in conn.execute(
        "SELECT * FROM scenario WHERE model_id = ? ORDER BY id", (m["id"],)).fetchall()]
    suites_by_scen: dict = {}
    best_map: dict = {}
    if scenarios:
        sph, sparams = _in_clause(s["id"] for s in scenarios)
        for r in conn.execute(
                f"SELECT ss.scenario_id, su.* FROM suite su"
                f" JOIN scenario_suite ss ON ss.suite_id = su.id"
                f" WHERE ss.scenario_id IN ({sph}) ORDER BY su.id", sparams).fetchall():
            suites_by_scen.setdefault(r["scenario_id"], []).append(dict(r))
        best_ids = {s["best_config_id"] for s in scenarios if s["best_config_id"]}
        if best_ids:
            bph, bparams = _in_clause(best_ids)
            best_map = {r["id"]: _parse_config(dict(r)) for r in conn.execute(
                f"SELECT * FROM config_set WHERE id IN ({bph})", bparams).fetchall()}
    for s in scenarios:
        s["suites"] = suites_by_scen.get(s["id"], [])
        s["best_config"] = best_map.get(s["best_config_id"])
        s["best_pk_gaps"] = pk_gap_configs(conn, s["id"], s["best_config_id"])
        s["best_status_effective"] = ("undetermined" if s["best_pk_gaps"]
                                      else s["best_status"])
    configs = [dict(r) for r in conn.execute(
        "SELECT * FROM config_set WHERE model_id = ? ORDER BY id", (m["id"],)).fetchall()]
    run_counts: dict = {}
    if configs:
        cph, cparams = _in_clause(c["id"] for c in configs)
        run_counts = {r["config_id"]: r["n"] for r in conn.execute(
            f"SELECT config_id, COUNT(*) AS n FROM run WHERE config_id IN ({cph})"
            " GROUP BY config_id", cparams).fetchall()}
    for c in configs:
        _parse_config(c)
        c["run_count"] = run_counts.get(c["id"], 0)
    m["aliases"] = json.loads(m["aliases"])
    m["scenarios"] = scenarios
    m["configs"] = configs
    return m


def run_detail(conn, run_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    if not row:
        return None
    run = dict(row)
    run["manifest"] = json.loads(run["manifest"])
    for key, table in (("model", "model"), ("config", "config_set"),
                       ("node", "node"), ("suite", "suite")):
        fk = run[f"{key}_id"]
        r = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (fk,)).fetchone()
        run[key] = dict(r) if r else None
    if run["config"]:
        _parse_config(run["config"])
    results = []
    for cr in conn.execute(
            "SELECT cr.*, tc.case_key, tc.description, tc.params AS case_params, tc.weight"
            " FROM case_result cr JOIN test_case tc ON tc.id = cr.case_id"
            " WHERE cr.run_id = ? ORDER BY tc.sort_order, tc.id", (run_id,)).fetchall():
        item = dict(cr)
        item["metrics"] = json.loads(item["metrics"])
        item['metric_sources'] = run['manifest'].get('metric_sources', {}).get(item['case_key'], {})
        meta = (run['manifest'].get('case_meta') or {}).get(item['case_key'], {})
        if meta.get('spec_decode'):
            item['spec_decode'] = meta['spec_decode']
        item["case_params"] = json.loads(item["case_params"])
        results.append(item)
    run["case_results"] = results
    run["artifacts"] = [dict(r) for r in conn.execute(
        "SELECT * FROM artifact WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()]
    return run


def scenario_detail(conn, scenario_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM scenario WHERE id = ?", (scenario_id,)).fetchone()
    if not row:
        return None
    s = dict(row)
    s["scoring"] = json.loads(s["scoring"] or "{}")
    scope_ids = effective_scenario_ids(conn, scenario_id)
    scope_ph = ",".join("?" * len(scope_ids))
    s["source_scenario_ids"] = parse_source_scenario_ids(s.get("source_scenario_ids"))
    s["config_ids"] = parse_config_ids(s.get("config_ids"))
    s["selected_configs"] = [dict(r) for r in conn.execute(
        f"SELECT id, name FROM config_set WHERE id IN ({','.join('?' * len(s['config_ids']))})"
        f" ORDER BY id", s["config_ids"]).fetchall()] if s["config_ids"] else []
    s["source_scenarios"] = [dict(r) for r in conn.execute(
        f"SELECT id, name FROM scenario WHERE id IN ({scope_ph})"
        f" AND id != ? ORDER BY id", (*scope_ids, scenario_id)).fetchall()]
    s["suites"] = [dict(r) for r in conn.execute(
        "SELECT DISTINCT su.* FROM suite su JOIN scenario_suite ss ON ss.suite_id = su.id"
        f" WHERE ss.scenario_id IN ({scope_ph}) ORDER BY su.id", scope_ids).fetchall()]
    if s["best_config_id"]:
        cfg = conn.execute("SELECT * FROM config_set WHERE id = ?",
                           (s["best_config_id"],)).fetchone()
        s["best_config"] = _parse_config(dict(cfg)) if cfg else None
    else:
        s["best_config"] = None
    s["best_pk_gaps"] = pk_gap_configs(conn, scenario_id, s["best_config_id"])
    s["best_status_effective"] = ("undetermined" if s["best_pk_gaps"]
                                  else s["best_status"])
    s["artifacts"] = [dict(r) for r in conn.execute(
        "SELECT * FROM artifact WHERE scenario_id = ? ORDER BY id", (scenario_id,)).fetchall()]
    s["history"] = [dict(r) for r in conn.execute(
        "SELECT * FROM best_history WHERE scenario_id = ? ORDER BY id DESC",
        (scenario_id,)).fetchall()]
    model = conn.execute("SELECT * FROM model WHERE id = ?", (s["model_id"],)).fetchone()
    s["model"] = dict(model) if model else None
    return s


def comparison_view(conn, scenario_id: int, suite_id: int | None, mode: str,
                    config_ids: list[int] | None = None,
                    node_labels: list[str] | None = None) -> dict:
    data = dict(cached_comparison(conn, scenario_id, suite_id, config_ids, node_labels))
    data["mode"] = mode
    return data


def runs_by_node(conn, limit: int | None = None, offset: int = 0,
                 node_label: str | None = None,
                 execution_group: str | None = None,
                 config_name: str | None = None) -> dict:
    """运行记录按节点分组；可按节点过滤并按导入顺序分页，供节点视角页面使用。"""
    filters = []
    params: list = []
    if node_label:
        filters.append("n.label = ?")
        params.append(node_label)
    if execution_group:
        filters.append("COALESCE(r.execution_group_override, r.execution_name) = ?")
        params.append(execution_group)
    if config_name:
        filters.append("cfg.name = ?")
        params.append(config_name)
    where = (" WHERE " + " AND ".join(filters)) if filters else ""
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM run r"
        " JOIN node n ON n.id = r.node_id"
        " JOIN config_set cfg ON cfg.id = r.config_id" + where,
        params).fetchone()["n"]
    sql = (
        "SELECT r.id, r.started_at, r.ended_at, r.valid, r.excluded, r.backend,"
        " r.worker_label, r.batch_id, r.scenario_id, r.execution_name,"
        " r.execution_group_override,"
        " COALESCE(r.execution_group_override, r.execution_name) AS execution_group,"
        " r.model_id, m.name AS model_name,"
        " r.config_id, cfg.name AS config_name,"
        " r.node_id, n.label AS node_label, n.description AS node_description,"
        " r.suite_id, su.key AS suite_key,"
        " s.name AS scenario_name,"
        " (SELECT COUNT(*) FROM case_result cr WHERE cr.run_id = r.id) AS case_count,"
        " (SELECT COUNT(*) FROM artifact a WHERE a.run_id = r.id) AS artifact_count"
        " FROM run r"
        " JOIN model m ON m.id = r.model_id"
        " JOIN config_set cfg ON cfg.id = r.config_id"
        " JOIN node n ON n.id = r.node_id"
        " JOIN suite su ON su.id = r.suite_id"
        " LEFT JOIN scenario s ON s.id = r.scenario_id"
        + where +
        " ORDER BY r.id DESC")
    params = list(params)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    nodes: dict[int, dict] = {}
    for row in rows:
        item = dict(row)
        item["valid"] = bool(item["valid"])
        item["excluded"] = bool(item["excluded"])
        node = nodes.setdefault(item["node_id"], {
            "id": item["node_id"], "label": item["node_label"],
            "description": item["node_description"], "runs": [], "valid_count": 0,
        })
        node["runs"].append(item)
        if item["valid"] and not item["excluded"]:
            node["valid_count"] += 1
    return {
        "nodes": sorted(nodes.values(), key=lambda n: n["label"]),
        "total": total,
    }


def execution_groups(conn, node_label: str | None = None,
                     config_name: str | None = None) -> list[str]:
    filters = ["COALESCE(r.execution_group_override, r.execution_name) IS NOT NULL"]
    params: list = []
    if node_label:
        filters.append("n.label = ?")
        params.append(node_label)
    if config_name:
        filters.append("cfg.name = ?")
        params.append(config_name)
    rows = conn.execute(
        "SELECT DISTINCT COALESCE(execution_group_override, execution_name) AS name"
        " FROM run r JOIN node n ON n.id = r.node_id"
        " JOIN config_set cfg ON cfg.id = r.config_id"
        " WHERE " + " AND ".join(filters) + " ORDER BY name", params).fetchall()
    return [r["name"] for r in rows]


def grouped_runs(conn, node_label: str | None = None,
                 config_name: str | None = None) -> list[dict]:
    """归组页面的运行摘要，组名可被人工覆盖。"""
    filters = ["COALESCE(r.execution_group_override, r.execution_name) IS NOT NULL"]
    params: list = []
    if node_label:
        filters.append("n.label = ?")
        params.append(node_label)
    if config_name:
        filters.append("cfg.name = ?")
        params.append(config_name)
    rows = conn.execute(
        "SELECT r.id, r.started_at, r.valid, r.excluded, n.label AS node_label,"
        " cfg.name AS config_name, r.config_id, r.model_id, m.name AS model_name,"
        " COALESCE(r.execution_group_override, r.execution_name) AS group_name"
        " FROM run r JOIN node n ON n.id=r.node_id JOIN config_set cfg ON cfg.id=r.config_id"
        " JOIN model m ON m.id=r.model_id WHERE " + " AND ".join(filters) +
        " ORDER BY r.id DESC", params).fetchall()
    groups: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        group = groups.setdefault(item["group_name"], {
            "name": item["group_name"], "runs": [], "nodes": set(), "configs": set(),
        })
        group["runs"].append(item)
        group["nodes"].add(item["node_label"])
        group["configs"].add(item["config_name"])
    for group in groups.values():
        group["nodes"] = sorted(group["nodes"])
        group["configs"] = sorted(group["configs"])
        group["latest"] = group["runs"][0] if group["runs"] else None
    return sorted(groups.values(), key=lambda item: item["name"])


def grouped_runs_by_node(conn, node_label: str | None = None,
                         config_name: str | None = None) -> list[dict]:
    """归组记录按节点分组，页面展示结构与运行记录页一致。"""
    groups = grouped_runs(conn, node_label, config_name)
    nodes: dict[str, dict] = {}
    for group in groups:
        for run in group["runs"]:
            node = nodes.setdefault(run["node_label"], {
                "label": run["node_label"], "groups": {},
            })
            item = node["groups"].setdefault(group["name"], {
                "name": group["name"], "runs": [], "configs": set(),
            })
            item["runs"].append(run)
            item["configs"].add(run["config_name"])
    result = []
    for node in nodes.values():
        groups_list = list(node["groups"].values())
        for group in groups_list:
            group["configs"] = sorted(group["configs"])
        node["groups"] = sorted(groups_list, key=lambda item: item["name"])
        node["run_count"] = sum(len(item["runs"]) for item in groups_list)
        result.append(node)
    return sorted(result, key=lambda item: item["label"])


def grouped_comparison(conn, selections: list[tuple[str, str]], node_label: str | None = None,
                       config_name: str | None = None, base: str | None = None) -> dict | None:
    groups = {(n["label"], g["name"]): g for n in grouped_runs_by_node(conn, node_label, config_name)
              for g in n["groups"]}
    if len(selections) < 2 or any(pair not in groups for pair in selections):
        return None
    columns = []
    run_keys = {}
    models = set()
    for index, (node, name) in enumerate(selections, 1):
        group = groups[node, name]
        key = f"{node}::{name}"
        runs = [r for r in group["runs"] if r["valid"] and not r["excluded"]]
        run_keys.update({r["id"]: key for r in runs})
        models.update(r["model_name"] for r in runs)
        columns.append({"config_id": key, "config_name": f"{node} · {name}",
                        "label": f"G{index}", "run_count": len(runs),
                        "configs": group["configs"],
                        "config_ids": sorted({r["config_id"] for r in group["runs"]})})
    ph = ",".join("?" * len(run_keys)) or "NULL"
    rows = conn.execute(
        "SELECT r.id AS run_id, su.key AS suite_key, su.name AS suite_name,"
        " tc.case_key, tc.params AS case_params, tc.sort_order, cr.metrics, s.scoring"
        " FROM run r JOIN suite su ON su.id=r.suite_id"
        " LEFT JOIN scenario s ON s.id=r.scenario_id"
        " JOIN case_result cr ON cr.run_id=r.id JOIN test_case tc ON tc.id=cr.case_id"
        f" WHERE r.id IN ({ph}) ORDER BY su.key, tc.sort_order, tc.id, r.id",
        tuple(run_keys)).fetchall()
    epsilon = max((_scoring_epsilon(s) for s in {r["scoring"] for r in rows if r["scoring"]}),
                  default=float(DEFAULT_SCORING["epsilon"]))
    return {"model_name": "、".join(sorted(models)),
            **_metric_comparison(conn, columns, base or columns[0]["config_id"], epsilon,
                                 ((run_keys[r["run_id"]], r) for r in rows))}


def _scoring_epsilon(raw) -> float:
    scoring = dict(DEFAULT_SCORING)
    try:
        scoring.update(json.loads(raw or "{}"))
    except (TypeError, json.JSONDecodeError):
        pass
    try:
        return float(scoring.get("epsilon", DEFAULT_SCORING["epsilon"]))
    except (TypeError, ValueError):
        return float(DEFAULT_SCORING["epsilon"])


def _run_epsilon(run: dict) -> float:
    scenario = run.get("scenario") or {}
    return _scoring_epsilon(scenario.get("scoring"))


def run_comparison(conn, a_id: int, b_id: int) -> dict | None:
    """两条运行记录的逐 case/指标对比。"""
    a = run_detail(conn, a_id)
    b = run_detail(conn, b_id)
    if not a or not b:
        return None
    for run in (a, b):
        scenario = None
        if run.get("scenario_id"):
            row = conn.execute(
                "SELECT id, name, scoring FROM scenario WHERE id = ?",
                (run["scenario_id"],)).fetchone()
            scenario = dict(row) if row else None
        run["scenario"] = scenario

    metric_defs = [dict(r) for r in conn.execute(
        "SELECT * FROM metric_def ORDER BY rowid").fetchall()]
    defs = {m["key"]: m for m in metric_defs}
    order = [m["key"] for m in metric_defs]
    rank = {key: idx for idx, key in enumerate(order)}
    epsilon = max(_run_epsilon(a), _run_epsilon(b))

    a_cases = {cr["case_key"]: cr for cr in a["case_results"]}
    b_cases = {cr["case_key"]: cr for cr in b["case_results"]}
    case_keys = [cr["case_key"] for cr in a["case_results"]]
    case_keys.extend(k for k in b_cases if k not in a_cases)

    rows = []
    wins = {"a": 0, "b": 0, "tie": 0}
    shared_cases = compared = mismatched_cases = 0
    for key in case_keys:
        ca, cb = a_cases.get(key), b_cases.get(key)
        if ca and cb:
            shared_cases += 1
        params_match = bool(ca and cb and ca["case_params"] == cb["case_params"])
        params_mismatch = bool(ca and cb and not params_match)
        if params_mismatch:
            mismatched_cases += 1
        keys: list[str] = []
        for source in (ca, cb):
            if source:
                for mk in source["metrics"]:
                    if mk not in keys:
                        keys.append(mk)
        keys.sort(key=lambda k: rank.get(k, len(order)))
        metrics = []
        for mk in keys:
            va = ca["metrics"].get(mk) if ca else None
            vb = cb["metrics"].get(mk) if cb else None
            metric_def = defs.get(mk) or {
                "key": mk, "display_name": mk, "unit": "", "direction": "lower"}
            diff = rel = better = None
            if mk == ESTIMATE and va is not None and vb is not None and params_match:
                diff = vb - va
            elif va is not None and vb is not None and params_match and mk not in COUNTS:
                diff = vb - va
                rel = diff / abs(va) if va and mk != RATE else None
                denom = max(abs(va), abs(vb))
                compared += 1
                if denom == 0 or abs(va - vb) / denom <= epsilon:
                    better = "tie"
                else:
                    lower = (metric_def.get("direction") or "lower") == "lower"
                    better = "a" if (va < vb if lower else va > vb) else "b"
                wins[better] += 1
            metrics.append({"key": mk, "def": metric_def, "a": va, "b": vb,
                            "diff": diff, "rel": rel, "better": better})
        if not metrics:
            metrics.append({"key": None, "a": None, "b": None, "diff": None,
                            "rel": None, "better": None,
                            "def": {"display_name": "—", "unit": ""}})
        rows.append({"case_key": key, "a": ca, "b": cb, "metrics": metrics,
                     "params_mismatch": params_mismatch})
    return {"a": a, "b": b, "rows": rows, "wins": wins,
            "shared_cases": shared_cases, "compared": compared,
            "mismatched_cases": mismatched_cases, "epsilon": epsilon,
            "same_suite": a["suite_id"] == b["suite_id"]}


def _split_concat(value) -> list[str]:
    return [item for item in (value or "").split(",") if item]


def node_scenarios(conn, node_label: str) -> dict | None:
    """某个节点覆盖的场景，以及各场景在该节点上的有效 run/配置/套件。"""
    node = conn.execute("SELECT * FROM node WHERE label = ?", (node_label,)).fetchone()
    if not node:
        return None
    rows = conn.execute(
        "SELECT s.id AS scenario_id, s.name AS scenario_name, s.model_id,"
        " m.name AS model_name,"
        " COUNT(DISTINCT r.id) AS run_count,"
        " SUM(CASE WHEN r.valid = 1 AND r.excluded = 0 THEN 1 ELSE 0 END)"
        "   AS valid_run_count,"
        " COUNT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN r.config_id END) AS config_count,"
        " COUNT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN r.suite_id END) AS suite_count,"
        " GROUP_CONCAT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN cfg.name END) AS config_names,"
        " GROUP_CONCAT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN su.key END) AS suite_keys,"
        " MAX(CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN COALESCE(r.ended_at, r.started_at) END) AS last_at"
        " FROM run r"
        " JOIN node n ON n.id = r.node_id"
        " JOIN scenario s ON s.id = r.scenario_id"
        " JOIN model m ON m.id = s.model_id"
        " JOIN config_set cfg ON cfg.id = r.config_id"
        " JOIN suite su ON su.id = r.suite_id"
        " WHERE n.label = ?"
        " GROUP BY s.id, s.name, s.model_id, m.name"
        " ORDER BY m.name, s.name", (node_label,)).fetchall()
    scenarios = []
    for row in rows:
        item = dict(row)
        item["valid_run_count"] = int(item["valid_run_count"] or 0)
        item["config_names"] = _split_concat(item["config_names"])
        item["suite_keys"] = _split_concat(item["suite_keys"])
        scenarios.append(item)
    return {"node": dict(node), "scenarios": scenarios}


def node_configs(conn, node_label: str) -> dict | None:
    """某个节点上覆盖的配置，以及各配置的覆盖场景/套件/有效 run 数。"""
    coverage = node_scenarios(conn, node_label)
    if coverage is None:
        return None
    rows = conn.execute(
        "SELECT cfg.id AS config_id, cfg.name AS config_name, cfg.model_id,"
        " m.name AS model_name,"
        " COUNT(DISTINCT r.id) AS run_count,"
        " SUM(CASE WHEN r.valid = 1 AND r.excluded = 0 THEN 1 ELSE 0 END)"
        "   AS valid_run_count,"
        " COUNT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN r.scenario_id END) AS scenario_count,"
        " GROUP_CONCAT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN s.name END) AS scenario_names,"
        " GROUP_CONCAT(DISTINCT CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN su.key END) AS suite_keys,"
        " MAX(CASE WHEN r.valid = 1 AND r.excluded = 0"
        "   THEN COALESCE(r.ended_at, r.started_at) END) AS last_at"
        " FROM run r"
        " JOIN node n ON n.id = r.node_id"
        " JOIN config_set cfg ON cfg.id = r.config_id"
        " JOIN model m ON m.id = cfg.model_id"
        " LEFT JOIN scenario s ON s.id = r.scenario_id"
        " JOIN suite su ON su.id = r.suite_id"
        " WHERE n.label = ?"
        " GROUP BY cfg.id, cfg.name, cfg.model_id, m.name"
        " ORDER BY (last_at IS NULL), last_at DESC, m.name, cfg.name",
        (node_label,)).fetchall()
    configs = []
    for row in rows:
        item = dict(row)
        item["valid_run_count"] = int(item["valid_run_count"] or 0)
        item["scenario_names"] = _split_concat(item["scenario_names"])
        item["suite_keys"] = _split_concat(item["suite_keys"])
        configs.append(item)
    return {"node": coverage["node"], "scenarios": coverage["scenarios"],
            "configs": configs}


def all_node_configs(conn) -> list[dict]:
    """所有节点上的配置覆盖，供跨节点配置选择使用。"""
    rows = conn.execute(
        "SELECT n.label AS node_label, cfg.id AS config_id, cfg.name AS config_name,"
        " cfg.model_id, m.name AS model_name, COUNT(DISTINCT r.id) AS run_count,"
        " SUM(CASE WHEN r.valid = 1 AND r.excluded = 0 THEN 1 ELSE 0 END) AS valid_run_count,"
        " MAX(CASE WHEN r.valid = 1 AND r.excluded = 0 THEN COALESCE(r.ended_at,r.started_at) END) AS last_at"
        " FROM run r JOIN node n ON n.id=r.node_id JOIN config_set cfg ON cfg.id=r.config_id"
        " JOIN model m ON m.id=cfg.model_id GROUP BY n.label,cfg.id,cfg.name,cfg.model_id,m.name"
        " ORDER BY n.label,m.name,cfg.name").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["valid_run_count"] = int(item["valid_run_count"] or 0)
        item["target"] = f"{item['node_label']}::{item['config_id']}"
        result.append(item)
    return result


def cross_node_config_comparison(conn, targets: list[tuple[str, int]], base: str | None = None) -> dict | None:
    targets = list(dict.fromkeys((node, int(cid)) for node, cid in targets))
    if len(targets) < 2:
        raise ValueError("至少选择两个配置")
    options = {(r["node_label"], r["config_id"]): r for r in all_node_configs(conn)}
    selected = [options[t] for t in targets if t in options]
    if len(selected) != len(targets):
        raise ValueError("所选配置在节点上没有运行数据")
    if len({r["model_id"] for r in selected}) > 1:
        raise ValueError("只能对比同一模型的配置")
    keys = [f"{n}::{cid}" for n, cid in targets]
    if base is not None and base not in keys:
        raise ValueError("基线配置必须在所选配置中")
    columns = []
    for i, row in enumerate(selected, 1):
        item = dict(row)
        item.update({"config_id": f"{item['node_label']}::{item['config_id']}",
                     "label": f"C{i}", "config_name": f"{item['node_label']} · {item['config_name']}",
                     "run_count": item["valid_run_count"]})
        full = conn.execute("SELECT params, deploy, fingerprint FROM config_set WHERE id = ?",
                            (row["config_id"],)).fetchone()
        item["params"] = json.loads(full["params"] or "{}")
        item["deploy"] = json.loads(full["deploy"] or "{}")
        item["fingerprint"] = full["fingerprint"]
        columns.append(item)
    ph = ",".join("?" * len(targets))
    predicates = " OR ".join("(n.label = ? AND r.config_id = ?)" for _ in targets)
    params = [v for pair in targets for v in pair]
    rows = conn.execute(
        "SELECT n.label AS node_label, r.config_id, su.key AS suite_key, su.name AS suite_name,"
        " tc.case_key, tc.params AS case_params, tc.sort_order, cr.metrics, s.scoring"
        " FROM run r JOIN node n ON n.id=r.node_id LEFT JOIN scenario s ON s.id=r.scenario_id"
        " JOIN suite su ON su.id=r.suite_id JOIN case_result cr ON cr.run_id=r.id"
        " JOIN test_case tc ON tc.id=cr.case_id WHERE r.valid=1 AND r.excluded=0 AND (" + predicates + ")"
        " ORDER BY su.key,tc.sort_order,tc.id,r.id", params).fetchall()
    epsilon = max((_scoring_epsilon(r["scoring"]) for r in rows if r["scoring"]), default=float(DEFAULT_SCORING["epsilon"]))
    return {"model_name": selected[0]["model_name"],
            **_metric_comparison(conn, columns, base or keys[0], epsilon,
                                 ((f"{r['node_label']}::{r['config_id']}", r) for r in rows))}


def node_config_comparison(conn, node_label: str,
                           config_ids: list[int],
                           base_id: int | None = None) -> dict | None:
    """同一节点上所选配置的逐 case/指标对比。

    配置值 = 该节点上该配置的全部有效 run 均值（跨其覆盖的场景合并）。
    base_id 指定百分比差值的基线配置，缺省用第一个所选配置。
    """
    ids = list(dict.fromkeys(int(cid) for cid in config_ids))
    if len(ids) < 2:
        raise ValueError("至少选择两个配置")
    coverage = node_configs(conn, node_label)
    if coverage is None:
        return None
    by_id = {c["config_id"]: c for c in coverage["configs"]}
    missing = [cid for cid in ids if cid not in by_id]
    if missing:
        raise ValueError("所选配置在该节点没有运行数据")
    if base_id is not None:
        base_id = int(base_id)
        if base_id not in ids:
            raise ValueError("基线配置必须在所选配置中")
    base_id = base_id if base_id is not None else ids[0]
    configs = [by_id[cid] for cid in ids]
    empty = [c["config_name"] for c in configs if not c["valid_run_count"]]
    if empty:
        raise ValueError("以下配置在该节点没有有效运行数据：" + "、".join(empty))
    model_ids = {c["model_id"] for c in configs}
    if len(model_ids) > 1:
        raise ValueError("只能对比同一模型的配置")

    ph = ",".join("?" * len(ids))
    config_rows = conn.execute(
        f"SELECT * FROM config_set WHERE id IN ({ph})", ids).fetchall()
    full_by_id = {row["id"]: dict(row) for row in config_rows}
    for cfg in configs:
        full = full_by_id.get(cfg["config_id"], {})
        cfg["fingerprint"] = full.get("fingerprint")
        try:
            cfg["params"] = json.loads(full.get("params") or "{}")
        except (TypeError, json.JSONDecodeError):
            cfg["params"] = {}
        try:
            cfg["deploy"] = json.loads(full.get("deploy") or "{}")
        except (TypeError, json.JSONDecodeError):
            cfg["deploy"] = {}

    scenario_rows = conn.execute(
        "SELECT DISTINCT s.scoring FROM scenario s"
        " JOIN run r ON r.scenario_id = s.id"
        " JOIN node n ON n.id = r.node_id"
        " WHERE n.label = ? AND r.valid = 1 AND r.excluded = 0"
        f" AND r.config_id IN ({ph})", (node_label, *ids)).fetchall()
    epsilon = max((_scoring_epsilon(r["scoring"]) for r in scenario_rows),
                  default=float(DEFAULT_SCORING["epsilon"]))

    rows = conn.execute(
        "SELECT r.id AS run_id, r.scenario_id, r.config_id,"
        " cfg.name AS config_name, cfg.fingerprint, s.name AS scenario_name,"
        " su.key AS suite_key, su.name AS suite_name,"
        " tc.case_key, tc.params AS case_params, tc.sort_order, cr.metrics"
        " FROM run r"
        " JOIN node n ON n.id = r.node_id"
        " LEFT JOIN scenario s ON s.id = r.scenario_id"
        " JOIN config_set cfg ON cfg.id = r.config_id"
        " JOIN suite su ON su.id = r.suite_id"
        " JOIN case_result cr ON cr.run_id = r.id"
        " JOIN test_case tc ON tc.id = cr.case_id"
        f" WHERE n.label = ? AND r.valid = 1 AND r.excluded = 0"
        f" AND r.config_id IN ({ph})"
        " ORDER BY su.key, tc.sort_order, tc.id, r.id",
        (node_label, *ids)).fetchall()

    for idx, cfg in enumerate(configs, start=1):
        cfg["label"] = f"C{idx}"
    return {"node": coverage["node"], "model_name": configs[0]["model_name"],
            **_metric_comparison(conn, configs, base_id, epsilon,
                                 ((r["config_id"], r) for r in rows))}


def _metric_comparison(conn, configs, base_id, epsilon, keyed_rows):
    """Column keys are configuration IDs or node-qualified group names."""
    ids = [cfg["config_id"] for cfg in configs]
    cases: dict[tuple, dict] = {}
    for cid, row in keyed_rows:
        try:
            params = json.loads(row["case_params"] or "{}")
        except (TypeError, json.JSONDecodeError):
            params = {}
        sig = json.dumps(params, sort_keys=True, ensure_ascii=False)
        key = (row["suite_key"], row["case_key"], sig)
        case = cases.setdefault(key, {
            "suite_key": row["suite_key"], "suite_name": row["suite_name"],
            "case_key": row["case_key"], "params": params,
            "sort_order": row["sort_order"], "metrics": {},
        })
        try:
            metrics = json.loads(row["metrics"] or "{}")
        except (TypeError, json.JSONDecodeError):
            metrics = {}
        for mk, value in metrics.items():
            if value is None or mk in COUNTS:
                continue
            if mk == RATE:
                case.setdefault('rates', {}).setdefault(cid, []).append(metrics)
            case["metrics"].setdefault(mk, {}).setdefault(cid, []).append(float(value))

    config_labels = {cfg["config_id"]: cfg["label"] for cfg in configs}
    config_names = {cfg["config_id"]: cfg["config_name"] for cfg in configs}

    metric_defs = [dict(r) for r in conn.execute(
        "SELECT * FROM metric_def ORDER BY rowid").fetchall()]
    defs = {m["key"]: m for m in metric_defs}
    order = [m["key"] for m in metric_defs]

    wins = {cfg["config_id"]: 0 for cfg in configs}
    ties = compared = 0
    case_views = []
    for case in sorted(cases.values(), key=lambda c: (
            c["suite_key"], c["sort_order"], c["case_key"],
            json.dumps(c["params"], sort_keys=True, ensure_ascii=False))):
        metric_keys = [k for k in order if k in case["metrics"]]
        metric_keys += [k for k in case["metrics"] if k not in defs]
        metric_views = []
        for mk in metric_keys:
            metric_def = defs.get(mk) or {
                "key": mk, "display_name": mk, "unit": "", "direction": "lower"}
            stats = {}
            for cid, raw in case["metrics"][mk].items():
                stats[cid] = {
                    "mean": rate_mean(case['rates'][cid]) if mk == RATE else sum(raw) / len(raw),
                    "n": len(raw),
                    "min": min(raw), "max": max(raw),
                }
            base_cid = (base_id if base_id in stats
                        else next((cid for cid in ids if cid in stats), None))
            base_mean = stats[base_cid]["mean"] if base_cid is not None else None
            for stat in stats.values():
                stat['base_mean'] = base_mean
                if mk in RATES or base_mean is None or abs(base_mean) < 1e-12:
                    stat["rel"] = None
                else:
                    stat["rel"] = (stat["mean"] - base_mean) / abs(base_mean)
            rel_base_label = config_labels.get(base_cid) if base_cid else None
            best: list[int | str] = []
            tie = False
            if len(stats) >= 2 and mk != ESTIMATE:
                compared += 1
                lower = (metric_def.get("direction") or "lower") == "lower"
                means = [v["mean"] for v in stats.values()]
                best_value = min(means) if lower else max(means)
                for cid, stat in stats.items():
                    denom = max(abs(stat["mean"]), abs(best_value))
                    if denom == 0 or abs(stat["mean"] - best_value) / denom <= epsilon:
                        best.append(cid)
                tie = len(best) == len(stats)
                if tie:
                    ties += 1
                else:
                    for cid in best:
                        wins[cid] += 1
            metric_views.append({
                "key": mk, "def": metric_def, "by_config": stats,
                "best": [] if tie else best, "tie": tie,
                "rel_base_label": rel_base_label,
                "comparable": len(stats) >= 2,
            })
        if metric_views:
            case_views.append({**case, "metric_rows": metric_views})

    return {
        "configs": configs,
        "config_labels": config_labels, "config_names": config_names,
        "cases": case_views, "wins": wins, "ties": ties,
        "compared": compared, "epsilon": epsilon,
        "base_id": base_id,
    }
