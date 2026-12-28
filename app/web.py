"""页面路由：Jinja2 + htmx + ECharts，浏览免认证。"""

import json
import re
from pathlib import Path
from urllib.parse import quote

import markdown as md
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import config
from .ansi import render_ansi
from .audit import deploy_audit
from .db import get_db
from .normalize import COUNTS, ESTIMATE, LENGTH, RATE, RATES, TOTAL, rate_mean
from .entities import (DOCKER_KEY_ORDER, docker_args, normalize_params,
                       parse_serve_flags)
from .groups import group_configs
from .queries import (all_node_configs, cross_node_config_comparison, execution_groups, grouped_comparison, grouped_runs, grouped_runs_by_node, model_detail, model_summaries, node_config_comparison,
                      node_configs, run_comparison, run_detail, runs_by_node,
                      execution_groups,
                      scenario_detail)
from .repro import resolve_repro
from .scope import effective_scenario_ids, parse_config_ids, parse_source_scenario_ids
from .scoring import _compare, cached_comparison
from .security import sanitize_html

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["model_url"] = lambda name: "/models/" + quote(name, safe="")
templates.env.globals["asset_version"] = str(int(
    max((Path(__file__).parent / "static" / name).stat().st_mtime
        for name in ("app.js", "app.css"))))


def _fmt(value, digits=3):
    if value is None:
        return "—"
    if abs(value) >= 1000:
        return f"{value:,.1f}"
    return f"{value:.{digits}f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


def _short(value, limit=72):
    if value is None:
        return "—"
    if isinstance(value, list):
        text = ", ".join(str(v) for v in value)
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _signed(value, digits=3):
    if value is None:
        return "—"
    return ("+" if value > 0 else "") + _fmt(value, digits)


def _pct(value):
    if value is None:
        return "—"
    return f"{value * 100:+.1f}%"


def _metric(value, key):
    if value is not None and key in COUNTS:
        return f"{value:,}"
    if value is not None and key in RATES:
        return f"{value:.2%}"
    if value is not None and key == TOTAL:
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    return _fmt(value)


def _change(b, a, key):
    if a is None or b is None:
        return "—"
    if key in RATES:
        return f"{(b - a) * 100:+.2f} pp"
    return f"{(b - a) / abs(a):+.2%}" if a else "—"


templates.env.filters["metric_value"] = _metric
templates.env.globals['rate_keys'] = RATES
templates.env.filters["change"] = _change
templates.env.filters["fmt"] = _fmt
templates.env.filters["short"] = _short
templates.env.filters["signed"] = _signed
templates.env.filters["pct"] = _pct


def render_markdown(text: str, artifacts: list[dict]) -> str:
    html = md.markdown(text, extensions=["tables", "fenced_code"])
    for art in artifacts:
        basename = Path(art["rel_path"]).name
        url = f"/api/artifacts/{art['id']}"
        html = re.sub(
            r'(src|href)="([^"]*/)?' + re.escape(basename) + r'"',
            rf'\1="{url}"', html)
    return sanitize_html(html)


def artifact_path(rel_path: str) -> Path | None:
    base = config.ARTIFACTS_DIR.resolve()
    path = (base / rel_path).resolve()
    if not path.is_relative_to(base):
        return None
    return path


def _mark(score: float | None) -> str:
    if score is None:
        return ""
    if score > 0.5:
        return "win"
    if score < 0.5:
        return "loss"
    return "tie"


def _case_decision_notes(case_out: dict) -> list[str]:
    """单个测试项无法判定最优时的说明；不要求用例全覆盖。"""
    notes: list[str] = []
    cfg_ids = case_out.get("configs_with_data") or []
    pairwises = case_out.get("pairwise") or []
    if not cfg_ids:
        return ["暂无有效运行数据，本测试项不参与横向对比。"]
    if len(cfg_ids) == 1:
        return ["仅一套配置有该测试项数据，本测试项不参与横向对比。"]
    if not pairwises:
        return ["配置间无共同指标，本测试项不参与横向对比。"]
    scores = [pw.get("case_score") for pw in pairwises if pw.get("case_score") is not None]
    if scores and all(abs(score - 0.5) <= 1e-9 for score in scores):
        notes.append("各配置在该测试项打平，无法判定最优；建议补充重复运行或统一节点后复测。")
    details = [d for pw in pairwises for d in (pw.get("metrics") or {}).values()]
    if details and all(d.get("node_mode") is None for d in details):
        notes.append("无共同节点且缺少节点校正证据，仅按最优值比较；"
                     "建议补充同节点测试以提高结论可信度。")
    return notes


def build_table(comp: dict, suite_out: dict, mode: str) -> list[dict]:
    """case×metric 行 × 配置列 的展示视图模型。

    mode:
    - same-node：原始节点代表值均值；标记优先用同节点胜负，无共同节点时用节点校正胜负。
    - adjusted：把各节点代表值折算到同一基准后的值，用于跨节点配置的横向对比。
    - best：历史最好值。
    """
    epsilon = float(comp["scoring"]["epsilon"])
    metric_defs = comp["metric_defs"]
    configs = comp["configs"]
    rows = []
    for case_out in suite_out["cases"]:
        case = case_out["case"]
        cfg_ids = case_out["configs_with_data"]
        notes = _case_decision_notes(case_out)
        if not cfg_ids:
            rows.append({"case": case, "metric": None, "cells": [], "empty": True,
                         "notes": notes})
            continue
        for metric in case_out["metric_keys"]:
            direction = metric_defs[metric]["direction"]
            cells = []
            raw_values = []
            for cid in cfg_ids:
                cell = case_out["cells"].get(cid, {}).get(metric)
                if not cell:
                    cells.append({"config_id": cid, "name": configs[cid]["name"],
                                  "value": None, "node_mode": None})
                    raw_values.append(None)
                    continue
                if mode == "best":
                    rep = cell["best"]
                    record = (case_out.get("best_records") or {}).get(cid)
                    record_value = (record or {}).get("metrics", {}).get(metric)
                    value = record_value if record_value is not None else rep["value"]
                    n_label = (f"记录 #{record['run_id']} · {rep['n_runs']} runs"
                               if record_value is not None else f"{rep['n_runs']} runs")
                    rng = (rep["min"], rep["max"])
                    run_ids = ([record["run_id"]] if record_value is not None
                               else rep["run_ids"])
                    node_mode = None
                    adjusted_value = None
                elif mode == "adjusted":
                    adjusted_reps = [r for r in cell["same"].values()
                                     if r.get("adjusted") is not None]
                    if not adjusted_reps:
                        value = None
                        n_label = "无可校正节点"
                        rng = (None, None)
                        run_ids = []
                        node_mode = None
                        adjusted_value = None
                    else:
                        value = sum(r["adjusted"] for r in adjusted_reps) / len(adjusted_reps)
                        n_label = f"{len(adjusted_reps)} 节点校正"
                        rng = (min(r["adjusted"] for r in adjusted_reps),
                               max(r["adjusted"] for r in adjusted_reps))
                        run_ids = sorted({rid for r in adjusted_reps for rid in r["run_ids"]})
                        node_mode = "adjusted"
                        adjusted_value = value
                else:
                    node_reps = list(cell["same"].values())
                    value = cell.get('rate_mean', sum(r["value"] for r in node_reps) / len(node_reps))
                    n_label = f"{len(node_reps)} 节点"
                    rng = (min(r["value"] for r in node_reps),
                           max(r["value"] for r in node_reps))
                    run_ids = sorted({rid for r in node_reps for rid in r["run_ids"]})
                    adjusted_reps = [r for r in node_reps if r.get("adjusted") is not None]
                    adjusted_value = (sum(r["adjusted"] for r in adjusted_reps)
                                      / len(adjusted_reps)) if adjusted_reps else None
                    node_mode = None
                cells.append({
                    "config_id": cid, "name": configs[cid]["name"],
                    "value": value, "n_label": n_label, "min": rng[0], "max": rng[1],
                    "run_ids": run_ids, "node_mode": node_mode,
                    "adjusted_value": adjusted_value,
                })
                raw_values.append(value)
            present = [v for v in raw_values if v is not None]
            row_best = (min(present) if direction == "lower" else max(present)) if present else None
            for cell, value in zip(cells, raw_values):
                if value is None or row_best is None or metric == ESTIMATE:
                    cell["mark"] = ""
                    cell["score"] = None
                    continue
                if mode in ("best", "adjusted"):
                    score = _compare(value, row_best, direction, epsilon)
                else:
                    scores = []
                    for pw in case_out["pairwise"]:
                        other = pw["b"] if pw["a"] == cell["config_id"] else (
                            pw["a"] if pw["b"] == cell["config_id"] else None)
                        if other is None:
                            continue
                        detail = pw["metrics"].get(metric)
                        if not detail or detail["win_rate_node"] is None:
                            continue
                        s = detail["win_rate_node"]
                        if detail.get("node_mode") == "adjusted":
                            cell["node_mode"] = "adjusted"
                        scores.append(s if pw["a"] == cell["config_id"] else 1.0 - s)
                    score = sum(scores) / len(scores) if scores else None
                cell["score"] = score
                cell["mark"] = _mark(score)
            rows.append({"case": case, "metric": metric,
                         "metric_def": metric_defs[metric], "cells": cells, "empty": False,
                         "notes": notes, "repro": case_out.get("repro") or {}})
    return rows


def build_node_matrix(comp: dict, suite_out: dict) -> list[dict]:
    """同节点视图：按 case×指标×节点展开各配置的原始值与校正后值。

    只保留被至少两套配置共同覆盖的节点；标记沿用同节点比较的方向与 ε，
    仅作展示，不参与评分。
    """
    epsilon = float(comp["scoring"]["epsilon"])
    metric_defs = comp["metric_defs"]
    configs = comp["configs"]
    effects = suite_out.get("node_effects") or {}
    out = []
    for case_out in suite_out["cases"]:
        cfg_ids = case_out["configs_with_data"]
        if len(cfg_ids) < 2:
            continue
        nodes_by_label: dict[str, dict] = {}
        for metric in case_out["metric_keys"]:
            direction = metric_defs[metric]["direction"]
            by_node: dict[str, dict[int, dict]] = {}
            for cid in cfg_ids:
                cell = case_out["cells"].get(cid, {}).get(metric)
                if not cell:
                    continue
                for node, rep in cell["same"].items():
                    by_node.setdefault(node, {})[cid] = rep
            effect = effects.get(metric) or {}
            known = set(effect.get("known") or ())
            factors = effect.get("factor") or {}
            for node in sorted(by_node):
                reps = by_node[node]
                if len(reps) < 2:
                    continue
                best = (min(r["value"] for r in reps.values()) if direction == "lower"
                        else max(r["value"] for r in reps.values()))
                scores = {cid: _compare(rep["value"], best, direction, epsilon)
                          for cid, rep in reps.items()}
                has_loss = any(score < 0.5 for score in scores.values())
                cells = {
                    cid: {
                        "config_id": cid,
                        "value": rep["value"],
                        "adjusted": rep.get("adjusted"),
                        "n_runs": rep.get("n_runs"),
                        "mark": "" if metric == ESTIMATE else ("win" if has_loss and rep["value"] == best
                                 else _mark(scores[cid])),
                    }
                    for cid, rep in reps.items()
                }
                nodes_by_label.setdefault(node, {"node": node, "metrics": []})[
                    "metrics"].append({
                        "metric": metric,
                        "metric_def": metric_defs[metric],
                        "known": node in known,
                        "factor": factors.get(node) if node in known else None,
                        "cells": cells,
                    })
        if not nodes_by_label:
            continue
        out.append({
            "case": case_out["case"],
            "configs": [{"id": cid, "name": configs[cid]["name"]} for cid in cfg_ids],
            "nodes": [nodes_by_label[node] for node in sorted(nodes_by_label)],
        })
    return out


def build_pk_view(comp: dict, a_id: int, b_id: int) -> dict:
    """两配置跨 suite 的 case 级 PK：只统计双方都有数据且有共同指标的测试项。"""
    configs = comp["configs"]
    if a_id not in configs or b_id not in configs:
        return {"a": None, "b": None, "comparisons": [], "compared_count": 0,
                "coverage_a": [], "coverage_b": [], "same": False,
                "wins": 0, "losses": 0, "ties": 0}
    coverage_a: dict[str, int] = {}
    coverage_b: dict[str, int] = {}
    comparisons = []
    no_common = 0
    for suite_out in comp["suites"]:
        skey = suite_out["suite"]["key"]
        for case_out in suite_out["cases"]:
            case = case_out["case"]
            in_a = bool(case_out["cells"].get(a_id))
            in_b = bool(case_out["cells"].get(b_id))
            if in_a:
                coverage_a[skey] = coverage_a.get(skey, 0) + 1
            if in_b:
                coverage_b[skey] = coverage_b.get(skey, 0) + 1
            if not (in_a and in_b):
                continue
            pw = next((p for p in case_out.get("pairwise") or []
                       if {p["a"], p["b"]} == {a_id, b_id}), None)
            if pw is None:
                no_common += 1
                continue
            score_a = (pw["case_score"] if pw["a"] == a_id else pw["case_score_b"])
            score_b = (pw["case_score_b"] if pw["a"] == a_id else pw["case_score"])
            score = score_a
            if score_a > score_b + 1e-9:
                status = "win"
            elif score_a < score_b - 1e-9:
                status = "loss"
            else:
                status = "tie"
            comparisons.append({
                "suite": skey, "case_key": case["case_key"],
                "label": f"{skey}/{case['case_key']}", "case_id": case["id"],
                "detail_a": a_id, "detail_b": b_id,
                "score": score, "score_a": score_a, "score_b": score_b,
                "status": status,
            })
    wins = sum(1 for c in comparisons if c["status"] == "win")
    losses = sum(1 for c in comparisons if c["status"] == "loss")
    ties = sum(1 for c in comparisons if c["status"] == "tie")
    return {
        "a": configs[a_id], "b": configs[b_id],
        "comparisons": comparisons, "compared_count": len(comparisons),
        "no_common": no_common, "wins": wins, "losses": losses, "ties": ties,
        "coverage_a": sorted(coverage_a.items()), "coverage_b": sorted(coverage_b.items()),
        "same": a_id == b_id,
    }


def build_config_groups(comp: dict) -> list[dict]:
    """核心参数相同的配置聚合为一组；secondary 参数差异保留为变体。"""
    ids: list[int] = []
    for suite_out in comp["suites"]:
        for cid in suite_out["config_ids"]:
            if cid not in ids:
                ids.append(cid)
    return group_configs([comp["configs"][cid] for cid in ids])


def _case_weights(comp: dict) -> dict[int, float]:
    weights: dict[int, float] = {}
    for suite_out in comp["suites"]:
        for case_out in suite_out["cases"]:
            weight = case_out["case"]["weight"]
            weights[case_out["case"]["id"]] = float(1.0 if weight is None else weight)
    return weights


def build_group_inner(comp: dict, group: dict) -> dict:
    """组内变体两两 PK，选出代表该聚合配置参与跨组对比的 Top 变体。"""
    variants = group["configs"]
    weights = _case_weights(comp)
    stats = {
        v["id"]: {"weighted_sum": 0.0, "weight_sum": 0.0,
                  "wins": 0, "losses": 0, "ties": 0, "compared": 0,
                  "coverage": sum(
                      1 for suite_out in comp["suites"]
                      for case_out in suite_out["cases"]
                      if case_out["cells"].get(v["id"]))}
        for v in variants
    }
    per_case: dict[int, dict[int, list[float]]] = {v["id"]: {} for v in variants}
    pair_pks: dict[tuple[int, int], dict] = {}
    matrix_rows = []
    for i, va in enumerate(variants):
        cells = []
        for j, vb in enumerate(variants):
            if j < i:
                cells.append({"lower": True})
            elif j == i:
                cells.append({"self": True})
            else:
                pk = build_pk_view(comp, va["id"], vb["id"])
                pair_pks[(va["id"], vb["id"])] = pk
                for item in pk["comparisons"]:
                    per_case[va["id"]].setdefault(item["case_id"], []).append(item["score_a"])
                    per_case[vb["id"]].setdefault(item["case_id"], []).append(item["score_b"])
                for vid, wins, losses in (
                        (va["id"], pk["wins"], pk["losses"]),
                        (vb["id"], pk["losses"], pk["wins"])):
                    stats[vid]["wins"] += wins
                    stats[vid]["losses"] += losses
                    stats[vid]["ties"] += pk["ties"]
                    stats[vid]["compared"] += pk["compared_count"]
                cells.append({
                    "b": vb, "compared_count": pk["compared_count"],
                    "wins": pk["wins"], "losses": pk["losses"], "ties": pk["ties"],
                    "has_pk": pk["compared_count"] > 0,
                })
        matrix_rows.append({"variant": va, "cells": cells})

    for vid, cases in per_case.items():
        for case_id, scores in cases.items():
            weight = weights.get(case_id, 1.0)
            stats[vid]["weighted_sum"] += weight * (sum(scores) / len(scores))
            stats[vid]["weight_sum"] += weight
    for item in stats.values():
        item["score"] = (item["weighted_sum"] / item["weight_sum"]
                         if item["weight_sum"] else None)

    scored = [v for v in variants if stats[v["id"]]["score"] is not None]
    pool = scored or variants
    top = min(pool, key=lambda v: (
        -(stats[v["id"]]["score"] if stats[v["id"]]["score"] is not None else 0.0),
        -stats[v["id"]]["compared"], -stats[v["id"]]["coverage"], v["name"]))
    top_stats = stats[top["id"]]

    default_pk = None
    if pair_pks:
        default_pk = max(pair_pks.values(), key=lambda pk: pk["compared_count"])
    return {
        "group": group, "variants": variants, "matrix_rows": matrix_rows,
        "stats": stats, "top": top, "top_score": top_stats["score"],
        "top_stats": top_stats, "variant_pk": default_pk,
        "variant_pk_data": [
            {"label": c["label"], "score": c["score"], "status": c["status"]}
            for c in (default_pk["comparisons"] if default_pk else [])
        ],
    }


def build_group_pk(comp: dict, ga: dict, gb: dict,
                   inner_a: dict | None = None,
                   inner_b: dict | None = None) -> dict:
    """聚合配置 A vs B：各组先按组内 PK 选出 Top 变体，再由 Top 变体 PK。"""
    inner_a = inner_a or build_group_inner(comp, ga)
    inner_b = inner_b or build_group_inner(comp, gb)
    top_a, top_b = inner_a["top"], inner_b["top"]
    pk = build_pk_view(comp, top_a["id"], top_b["id"])
    return {
        "a": {"id": ga["id"], "name": ga["label"]},
        "b": {"id": gb["id"], "name": gb["label"]},
        "top_a": top_a, "top_b": top_b,
        "comparisons": pk["comparisons"], "compared_count": pk["compared_count"],
        "wins": pk["wins"], "losses": pk["losses"], "ties": pk["ties"],
        "no_common": pk["no_common"],
        "coverage_a": pk["coverage_a"], "coverage_b": pk["coverage_b"],
        "same": False,
        "variants_a": ga["configs"], "variants_b": gb["configs"],
    }


def build_group_matrix(comp: dict, groups: list[dict],
                       inners: dict[int, dict] | None = None) -> dict:
    if not inners:
        inners = {g["id"]: build_group_inner(comp, g) for g in groups}
    rows = []
    for i, ga in enumerate(groups):
        cells = []
        for j, gb in enumerate(groups):
            if i == j:
                cells.append({"self": True})
            elif j < i:
                cells.append({"lower": True})
            else:
                pk = build_group_pk(comp, ga, gb,
                                    inners.get(ga["id"]), inners.get(gb["id"]))
                cells.append({
                    "group_id": gb["id"], "compared_count": pk["compared_count"],
                    "wins": pk["wins"], "losses": pk["losses"], "ties": pk["ties"],
                    "has_pk": pk["compared_count"] > 0,
                    "top_a": pk["top_a"]["name"], "top_b": pk["top_b"]["name"],
                    "top_a_id": pk["top_a"]["id"], "top_b_id": pk["top_b"]["id"],
                })
        rows.append({"group": ga, "cells": cells})
    return {
        "groups": groups, "rows": rows,
        "top_names": {
            g["id"]: (inners.get(g["id"]) or build_group_inner(comp, g))["top"]["name"]
            for g in groups
        },
    }


def build_group_variant_rows(comp: dict, ga: dict, gb: dict) -> list[dict]:
    """跨组详情里的变体差异矩阵（仅参考，不参与跨组判定）。"""
    rows = []
    for va in ga["configs"]:
        cells = []
        for vb in gb["configs"]:
            pk = build_pk_view(comp, va["id"], vb["id"])
            cells.append({
                "b": vb, "compared_count": pk["compared_count"],
                "wins": pk["wins"], "losses": pk["losses"], "ties": pk["ties"],
                "has_pk": pk["compared_count"] > 0,
            })
        rows.append({"variant": va, "cells": cells})
    return rows


def build_pk_matrix(comp: dict) -> dict:
    """场景内全部配置两两 PK 概览（自动，按实际 pairwise case_score 聚合）。"""
    ids: list[int] = []
    for suite_out in comp["suites"]:
        for cid in suite_out["config_ids"]:
            if cid not in ids:
                ids.append(cid)
    configs = [comp["configs"][cid] for cid in ids]
    rows = []
    for a in ids:
        cells = []
        for b in ids:
            if a == b:
                cells.append({"self": True})
                continue
            pk = build_pk_view(comp, a, b)
            cells.append({
                "config_id": b, "compared_count": pk["compared_count"],
                "wins": pk["wins"], "losses": pk["losses"], "ties": pk["ties"],
                "has_pk": pk["compared_count"] > 0,
            })
        rows.append({"config": comp["configs"][a], "cells": cells})
    return {"configs": configs, "rows": rows}


def chart_payload(comp: dict, suite_out: dict) -> dict:
    """ECharts 数据：case → metric → 配置 → 值（best 与节点均值）。"""
    out = {}
    configs = comp["configs"]
    for case_out in suite_out["cases"]:
        case = case_out["case"]
        if not case_out["configs_with_data"]:
            continue
        metrics = {}
        for metric in case_out["metric_keys"]:
            series = []
            for cid in case_out["configs_with_data"]:
                cell = case_out["cells"].get(cid, {}).get(metric)
                if not cell:
                    continue
                node_reps = list(cell["same"].values())
                adjusted = [r["adjusted"] for r in node_reps
                            if r.get("adjusted") is not None]
                record = (case_out.get("best_records") or {}).get(cid)
                record_value = (record or {}).get("metrics", {}).get(metric)
                series.append({
                    "config_id": cid,
                    "name": configs[cid]["name"],
                    "best": (record_value if record_value is not None
                             else cell["best"]["value"]),
                    "node_mean": cell.get('rate_mean', sum(r["value"] for r in node_reps) / len(node_reps)),
                    "adjusted_mean": (sum(adjusted) / len(adjusted)) if adjusted else None,
                })
            metrics[metric] = series
        out[case["case_key"]] = {"case_id": case["id"], "metrics": metrics}
    return out


def _as_config_view(cfg: dict) -> dict:
    out = dict(cfg)
    if isinstance(out.get("params"), str):
        out["params"] = json.loads(out["params"])
    if isinstance(out.get("deploy"), str):
        out["deploy"] = json.loads(out["deploy"] or "{}")
    out.setdefault("deploy", {})
    return out


def best_config_view(scenario: dict, comp: dict, selected: dict | None,
                     recommended: dict | None) -> dict | None:
    """场景页展示的最佳配置：人工确认/改判优先，其次自动推荐，再次唯一配置。"""
    if (scenario.get("best_config")
            and scenario["best_config"].get("id") in comp["configs"]):
        status = scenario.get("best_status") or "confirmed"
        label = {"confirmed": "人工确认", "overridden": "人工改判",
                 "recommended": "推荐"}.get(status, status)
        return {"config": _as_config_view(scenario["best_config"]),
                "origin": status, "badge": status, "badge_text": label}
    if recommended:
        return {"config": _as_config_view(recommended), "origin": "recommended",
                "badge": "recommended", "badge_text": "自动推荐 · 未人工确认"}
    if selected and len(selected["config_ids"]) == 1:
        cfg = comp["configs"][selected["config_ids"][0]]
        return {"config": _as_config_view(cfg), "origin": "single",
                "badge": "recommended", "badge_text": "仅一套配置 · 待补充对比"}
    return None


def _record_best_cell(case_out: dict, cid: int, metric: str) -> dict:
    """综合最优完整记录在该指标上的取值；无记录时退回历史最优。"""
    cell = case_out["cells"].get(cid, {}).get(metric)
    if not cell:
        return {}
    record = (case_out.get("best_records") or {}).get(cid)
    value = (record or {}).get("metrics", {}).get(metric)
    if value is None:
        return cell["best"]
    best = dict(cell["best"])
    best["value"] = value
    best["run_ids"] = [record["run_id"]]
    best["node"] = record["node"]
    return best


def build_best_basis(comp: dict, focus_id: int) -> list[dict]:
    """为什么是最佳：focus 配置 vs 每个对手 × case × metric 的评分依据。"""
    w_same = float(comp["scoring"]["w_same"])
    w_adj = float(comp["scoring"]["w_adj"])
    w_best = float(comp["scoring"]["w_best"])
    out = []
    for suite_out in comp["suites"]:
        focus_rank = next((r for r in suite_out["ranking"]
                           if r["config_id"] == focus_id), None)
        opponents = []
        for other_id in suite_out["config_ids"]:
            if other_id == focus_id:
                continue
            cases = []
            weight_sum = 0.0
            score_sum = 0.0
            for case_out in suite_out["cases"]:
                pw = next((p for p in case_out["pairwise"]
                           if {p["a"], p["b"]} == {focus_id, other_id}), None)
                if pw is None:
                    continue
                focus_is_a = pw["a"] == focus_id
                metrics = []
                for mkey, detail in pw["metrics"].items():
                    wr_same = detail["win_rate_same"]
                    wr_adj = detail["win_rate_adj"]
                    wr_best = detail["win_rate_best"]
                    wr_best_raw = detail["win_rate_best_raw"]
                    node_mode = detail.get("node_mode")
                    node_conf = detail.get("node_confidence") or 0.0
                    if not focus_is_a:
                        wr_same = None if wr_same is None else 1.0 - wr_same
                        wr_adj = None if wr_adj is None else 1.0 - wr_adj
                        wr_best = 1.0 - wr_best
                        wr_best_raw = 1.0 - wr_best_raw
                    if node_mode == "same":
                        win_rate_node = wr_same
                        node_weight = w_same
                    elif node_mode == "adjusted":
                        win_rate_node = wr_adj
                        node_weight = w_adj * node_conf
                    else:
                        win_rate_node = None
                        node_weight = 0.0
                    metric_score = w_best * wr_best
                    if win_rate_node is not None:
                        metric_score += node_weight * win_rate_node
                    nodes = []
                    for nr in detail["node_results"]:
                        fv, ov = (nr["a"], nr["b"]) if focus_is_a else (nr["b"], nr["a"])
                        score = nr["score"] if focus_is_a else 1.0 - nr["score"]
                        nodes.append({"node": nr["node"], "focus": fv, "other": ov,
                                      "score": score, "mark": _mark(score)})
                    adj_nodes = []
                    for nr in detail.get("node_results_adj", []):
                        fv, ov = ((nr["a_adjusted"], nr["b_adjusted"]) if focus_is_a
                                  else (nr["b_adjusted"], nr["a_adjusted"]))
                        raw_f, raw_o = ((nr["a"], nr["b"]) if focus_is_a
                                        else (nr["b"], nr["a"]))
                        score = nr["score"] if focus_is_a else 1.0 - nr["score"]
                        adj_nodes.append({
                            "node_a": nr["node_a"], "node_b": nr["node_b"],
                            "focus": fv, "other": ov,
                            "raw_focus": raw_f, "raw_other": raw_o,
                            "confidence": nr["confidence"],
                            "score": score, "mark": _mark(score),
                        })
                    metrics.append({
                        "key": mkey, "def": comp["metric_defs"][mkey],
                        "win_rate_same": wr_same, "win_rate_adj": wr_adj,
                        "win_rate_node": win_rate_node,
                        "win_rate_best": wr_best, "win_rate_best_raw": wr_best_raw,
                        "node_mode": node_mode, "node_confidence": node_conf,
                        "node_weight": node_weight,
                        "metric_score": metric_score, "weight": detail["weight"],
                        "nodes": nodes, "adj_nodes": adj_nodes,
                        "best_mark": _mark(wr_best),
                        "focus_best": _record_best_cell(case_out, focus_id, mkey),
                        "other_best": _record_best_cell(case_out, other_id, mkey),
                    })
                case_score = pw["case_score"] if focus_is_a else pw["case_score_b"]
                case_weight = case_out["case"]["weight"]
                weight = float(1.0 if case_weight is None else case_weight)
                weight_sum += weight
                score_sum += weight * case_score
                cases.append({"case": case_out["case"], "case_score": case_score,
                              "mark": _mark(case_score), "metrics": metrics})
            if not cases:
                continue
            opponents.append({
                "config": comp["configs"][other_id],
                "avg_score": score_sum / weight_sum if weight_sum else None,
                "cases": cases,
            })
        out.append({"suite": suite_out["suite"], "focus_rank": focus_rank,
                    "opponents": opponents, "insufficient": suite_out["insufficient"],
                    "node_effects": suite_out.get("node_effects", {})})
    return out


@router.get("/")
def page_index(request: Request):
    with get_db() as conn:
        models = model_summaries(conn)
    return templates.TemplateResponse(request, "index.html", {"models": models})


def best_data_view(comp: dict, cfg_id: int) -> list[dict]:
    """最佳配置的当前最佳数据：逐 suite/case/metric 展示。

    每个 case 只取一条配置的「综合最优完整记录」的指标值，避免把不同运行/节点的单指标
    最优拼成一行；focus 配置缺该 case 时才整体回退到排名靠前的其他配置（同一条记录）。
    """
    out = []
    configs = comp["configs"]
    for suite_out in comp["suites"]:
        ranking = sorted(suite_out.get("ranking") or [], key=lambda r: r["rank"])
        order = [r["config_id"] for r in ranking]
        rank_by_id = {r["config_id"]: r["rank"] for r in ranking}
        has_focus = any(case_out["cells"].get(cfg_id) for case_out in suite_out["cases"])
        focus_id = cfg_id if has_focus else (
            suite_out.get("recommended_config_id") or (order[0] if order else cfg_id))
        suite_metric_keys = set()
        for case_out in suite_out["cases"]:
            suite_metric_keys.update(set(case_out.get("metric_keys") or []) - {ESTIMATE})
        preferred = [focus_id] + [cid for cid in order if cid != focus_id]
        cases = []
        for case_out in suite_out["cases"]:
            cells = case_out["cells"]
            records = case_out.get("best_records") or {}
            case_metric_keys = case_out["metric_keys"]
            # 优先选指标覆盖完整的记录；没有完整记录时退回覆盖最多的记录。
            with_record = [cid for cid in preferred if records.get(cid)]
            complete = [cid for cid in with_record
                         if all(key in records[cid]["metrics"] for key in case_metric_keys if key != ESTIMATE)]
            pool = complete or with_record
            source_id = pool[0] if pool else next(
                (cid for cid in preferred if cells.get(cid)), None)
            if source_id is None:
                continue
            record = records.get(source_id)
            metrics = []
            for key in case_metric_keys:
                cell = cells.get(source_id, {}).get(key)
                if not cell:
                    metrics.append({"key": key, "def": comp["metric_defs"][key],
                                    "missing": True})
                    continue
                best = dict(cell["best"])
                record_value = (record or {}).get("metrics", {}).get(key)
                if record_value is not None:
                    best["value"] = record_value
                    best["run_id"] = record["run_id"]
                    best["run_ids"] = [record["run_id"]]
                    best["node"] = record["node"]
                metrics.append({
                    "key": key, "def": comp["metric_defs"][key],
                    "best": best, "same": cell["same"],
                    "missing": False, "fallback": source_id != focus_id,
                    "record": record_value is not None,
                    "source_config_id": source_id,
                    "source_config_name": configs[source_id]["name"],
                    "source_rank": rank_by_id.get(source_id),
                })
            if (not metrics or any(metric.get("missing") for metric in metrics if metric['key'] != ESTIMATE)
                    or {metric["key"] for metric in metrics if metric['key'] != ESTIMATE} != suite_metric_keys):
                continue
            sources = []
            if source_id != focus_id:
                sources.append({"id": source_id, "name": configs[source_id]["name"],
                                "rank": rank_by_id.get(source_id)})
            repro = case_out.get("repro") or {}
            source_configs = ([{"id": source_id, "name": configs[source_id]["name"]}]
                              if source_id in configs else [])
            seen_repro = set()
            for metric in metrics:
                metric["repro"] = repro.get(source_id)
                if metric["repro"] and source_id not in seen_repro:
                    seen_repro.add(source_id)
                    metric["repro_show"] = True
            cases.append({"case": case_out["case"], "metrics": metrics,
                          "metric_map": {m["key"]: m for m in metrics},
                          "fallback_sources": sources,
                          "source_configs": source_configs,
                          "best_record": record,
                          "missing": not any(not m.get("missing") for m in metrics)})
        if not cases:
            continue
        keys: list[str] = []
        for case_view in cases:
            for metric in case_view["metrics"]:
                if metric["key"] not in keys:
                    keys.append(metric["key"])
        metric_keys = [{"key": key, "def": comp["metric_defs"][key]}
                       for key in comp["metric_defs"] if key in keys]
        out.append({
            "suite": suite_out["suite"], "cases": cases, "metric_keys": metric_keys,
            "focus_config": configs.get(focus_id),
            "focus_rank": rank_by_id.get(focus_id),
            "focus_is_global": focus_id == cfg_id,
        })
    return out


def _param_map(cfg: dict) -> tuple[dict, list[str]]:
    """配置声明参数 ∪ serve 命令解析参数（声明优先），返回 (map, 键顺序)。"""
    declared = cfg["params"] or {}
    declared = normalize_params(declared) if isinstance(declared, dict) else {}
    parsed: dict = {}
    serve_cmd = cfg["deploy"].get("serve_cmd")
    if isinstance(serve_cmd, str) and serve_cmd.strip():
        try:
            parsed = parse_serve_flags(serve_cmd)
        except ValueError:
            parsed = {}
        parsed.pop("_args", None)
    merged = dict(parsed)
    merged.update(declared)
    return merged, list(declared) + [k for k in parsed if k not in declared]


def deploy_compare_view(comp: dict, config_ids: list[int], diff: bool = True) -> dict:
    """参数对比（配置声明 + serve 命令 + docker 容器参数 + 环境变量）+ 部署信息（折叠）。

    diff=True 时仅保留所选配置间取值不同的参数行。
    """
    configs = [_as_config_view(comp["configs"][cid]) for cid in config_ids
               if cid in comp["configs"]]
    groups: list[tuple[str, dict[int, dict], list[str]]] = []
    param_maps: dict[int, dict] = {}
    param_order: list[str] = []
    docker_maps: dict[int, dict] = {}
    docker_order: list[str] = []
    env_maps: dict[int, dict] = {}
    env_order: list[str] = []
    for cfg in configs:
        merged, order = _param_map(cfg)
        param_maps[cfg["id"]] = merged
        for key in order:
            if key not in param_order:
                param_order.append(key)
        docker = docker_args(cfg["deploy"].get("docker_cmd") or "")
        docker.pop("label", None)
        if (cfg["params"] or {}).get("image"):
            docker.pop("image", None)
        docker_maps[cfg["id"]] = docker
        for key in DOCKER_KEY_ORDER + sorted(k for k in docker if k not in DOCKER_KEY_ORDER):
            if key in docker and key not in docker_order:
                docker_order.append(key)
        env = {k: v for k, v in (cfg["deploy"].get("env") or {}).items()
               if not str(k).upper().endswith("IFNAME")}
        env_maps[cfg["id"]] = env
        for key in env:
            if key not in env_order:
                env_order.append(key)
    groups = [("配置参数", param_maps, param_order),
              ("容器启动", docker_maps, docker_order),
              ("环境变量", env_maps, env_order)]

    def _sig(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)

    rows = []
    for source, maps, order in groups:
        for key in order:
            values = {c["id"]: maps[c["id"]].get(key) for c in configs}
            if diff and len(configs) > 1:
                if len({_sig(v) for v in values.values()}) <= 1:
                    continue
            rows.append({"key": key, "source": source, "val": values})
    return {
        "configs": configs,
        "params": rows,
        "diff": diff and len(configs) > 1,
        "has_extra_cmds": any(cfg["deploy"].get("extra_cmds") for cfg in configs),
    }


def _params_compare_view(conn, ctx: dict, configs, diff: bool) -> dict:
    """按所选配置构建参数/部署对比；PK 联动时只传该 PK 的双方配置。"""
    all_ids = ctx["scenario_config_ids"]
    requested = [cid for cid in (configs or []) if cid in all_ids]
    selected_ids = requested or all_ids
    drift = [c for c in deploy_audit(conn, selected_ids)["configs"]
             if any(item["evidence"] and not item["ok"] for item in c["runs"])]
    compare = deploy_compare_view(ctx["comp"], selected_ids, diff=diff)
    compare["selectable"] = ctx["selectable_configs"]
    compare["selected_ids"] = selected_ids
    compare["drift"] = drift
    return compare


def _suite_node_labels(suite_out: dict | None) -> list[str]:
    if not suite_out:
        return []
    seen: set[str] = set()
    for case_out in suite_out["cases"]:
        for cell in case_out["cells"].values():
            for metric_cell in cell.values():
                seen.update(metric_cell["same"].keys())
    return sorted(seen)


def _scenario_context(conn, scenario_id: int, suite: int | None,
                      mode: str, config_ids: list[int] | None = None,
                      node_labels: list[str] | None = None) -> dict:
    scenario = scenario_detail(conn, scenario_id)
    if not scenario:
        raise HTTPException(404, "场景不存在")
    full_comp = cached_comparison(conn, scenario_id, None)
    comp = (cached_comparison(conn, scenario_id, None, config_ids, node_labels)
            if config_ids or node_labels else full_comp)
    suites = comp["suites"]
    selected = next((s for s in suites if suite is not None and s["suite"]["id"] == suite),
                    suites[0] if suites else None)
    full_suites = full_comp["suites"]
    full_selected = next((s for s in full_suites
                          if suite is not None and s["suite"]["id"] == suite),
                         full_suites[0] if full_suites else None)
    option_ids = full_selected["config_ids"] if full_selected else []
    config_options = [{"id": cid, "name": full_comp["configs"][cid]["name"]}
                      for cid in option_ids if cid in full_comp["configs"]]
    selected_ids = selected["config_ids"] if selected else []
    node_options = _suite_node_labels(full_selected)
    selected_nodes = comp.get("node_filter") or node_options
    recommended = None
    if selected and selected["recommended_config_id"]:
        recommended = comp["configs"][selected["recommended_config_id"]]
    best_view = best_config_view(scenario, comp, selected, recommended)
    scenario_config_ids: list[int] = []
    for suite_out in suites:
        for cid in suite_out["config_ids"]:
            if cid not in scenario_config_ids:
                scenario_config_ids.append(cid)
    if best_view:
        candidate_id = best_view["config"]["id"]
        groups = build_config_groups(comp)
        candidate_group = next(
            (g for g in groups if any(c["id"] == candidate_id for c in g["configs"])),
            None)
        gaps = []
        if candidate_group:
            for group in groups:
                if group is candidate_group:
                    continue
                gp = build_group_pk(comp, candidate_group, group)
                if gp["compared_count"] == 0:
                    gaps.append({
                        "id": group["id"], "name": group["label"],
                        "coverage_a": gp["coverage_a"], "coverage_b": gp["coverage_b"],
                    })
        if gaps:
            best_view = dict(best_view)
            best_view.update({
                "undetermined": True, "pk_gaps": gaps,
                "badge": "pending",
                "badge_text": f"无法判定 · 未与 {len(gaps)} 个聚合配置 PK",
            })
    return {
        "scenario": scenario, "scenario_id": scenario_id, "comp": comp,
        "suites": suites, "selected": selected, "recommended": recommended,
        "best_view": best_view,
        "table": build_table(comp, selected, mode) if selected else [],
        "node_matrix": (build_node_matrix(comp, selected)
                        if selected and mode == "same-node" else []),
        "chart_data": chart_payload(comp, selected) if selected else {},
        "best_data": best_data_view(comp, best_view["config"]["id"]) if best_view else [],
        "scenario_config_ids": scenario_config_ids,
        "selectable_configs": [_as_config_view(comp["configs"][cid])
                               for cid in scenario_config_ids],
        "config_options": config_options,
        "selected_config_ids": selected_ids,
        "node_options": node_options,
        "selected_nodes": selected_nodes,
    }


CONSOLE_LOG_PREVIEW_LIMIT = 2_000_000
CASE_LOG_NAMES = {"console.log": 0, "stdout.log": 1, "stderr.log": 2, "benchmark.log": 3}
TEXT_PREVIEW_SUFFIXES = {
    ".txt", ".log", ".json", ".csv", ".yaml", ".yml", ".toml", ".ini",
    ".conf", ".sh", ".py", ".xml", ".out", ".err",
}


def _path_matches_case(rel_path: str, title: str | None, case_key: str) -> bool:
    text = f"{rel_path or ''}/{title or ''}".replace("\\", "/")
    parts = {part for part in re.split(r"[/\s]+", text.lower()) if part}
    return case_key.lower() in parts


def _run_case_logs(conn, run_id: int, case_keys: list[str]) -> dict[str, list[dict]]:
    """按 case 归档 run 下的 console.log/stdout.log/stderr.log，供 run 详情页展开。"""
    out: dict[str, list[dict]] = {}
    if not run_id or not case_keys:
        return out
    rows = conn.execute(
        "SELECT * FROM artifact WHERE run_id = ? AND kind = 'log' ORDER BY id",
        (run_id,)).fetchall()
    for row in rows:
        name = Path(row["title"] or row["rel_path"]).name.lower()
        if name not in CASE_LOG_NAMES:
            continue
        matched = [key for key in case_keys
                   if _path_matches_case(row["rel_path"], row["title"], key)]
        if not matched and len(case_keys) == 1:
            matched = list(case_keys)
        if not matched:
            continue
        entry = {
            "id": row["id"], "name": Path(row["title"] or row["rel_path"]).name,
            "rel_path": row["rel_path"], "title": row["title"],
            "run_id": row["run_id"],
        }
        path = artifact_path(row["rel_path"])
        if path is None or not path.is_file():
            entry["missing"] = True
        else:
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                entry["missing"] = True
            else:
                entry["truncated"] = len(content) > CONSOLE_LOG_PREVIEW_LIMIT
                preview = content[:CONSOLE_LOG_PREVIEW_LIMIT]
                entry["content"] = preview
                entry["content_html"], entry["has_ansi"] = render_ansi(preview)
        for key in matched:
            bucket = out.setdefault(key, [])
            if not any(x["rel_path"] == entry["rel_path"] for x in bucket):
                bucket.append(dict(entry))
    for bucket in out.values():
        bucket.sort(key=lambda x: CASE_LOG_NAMES.get(x["name"].lower(), 9))
    return out


def _artifacts_view(scenario: dict) -> tuple[list[dict], list[dict]]:
    artifacts_html = []
    for art in scenario["artifacts"]:
        path = artifact_path(art["rel_path"])
        if art["kind"] == "md" and path is not None and path.is_file():
            artifacts_html.append({
                "art": art,
                "html": render_markdown(path.read_text(encoding="utf-8"),
                                        scenario["artifacts"]),
            })
    other_artifacts = []
    for a in scenario["artifacts"]:
        if a["kind"] == "md":
            continue
        p = artifact_path(a["rel_path"])
        other_artifacts.append({"art": a, "exists": p is not None and p.is_file()})
    return artifacts_html, other_artifacts


@router.get("/models/{name:path}/scenarios/{scenario_id}/suites/{suite_id}")
def page_suite_compare(request: Request, name: str, scenario_id: int, suite_id: int,
                       mode: str = Query(default="same-node"),
                       configs: list[int] | None = Query(default=None),
                       nodes: list[str] | None = Query(default=None)):
    if mode not in ("same-node", "adjusted", "best"):
        mode = "same-node"
    with get_db() as conn:
        ctx = _scenario_context(conn, scenario_id, suite_id, mode, configs, nodes)
        model = model_detail(conn, name)
    ctx["mode"] = mode
    return templates.TemplateResponse(request, "suite_compare.html", {
        "model": model, **ctx,
    })


@router.get("/models/{name:path}/scenarios/{scenario_id}")
def page_scenario(request: Request, name: str, scenario_id: int):
    with get_db() as conn:
        ctx = _scenario_context(conn, scenario_id, None, "same-node")
        model = model_detail(conn, name)
    return templates.TemplateResponse(request, "scenario.html", {
        "model": model, **ctx,
    })


@router.get("/models/{name:path}/scenarios/{scenario_id}/compare")
def page_scenario_compare(request: Request, name: str, scenario_id: int,
                          suite: int | None = Query(default=None),
                          mode: str = Query(default="same-node"),
                          configs: list[int] | None = Query(default=None),
                          diff: int = Query(default=1),
                          pk_a: int | None = Query(default=None),
                          pk_b: int | None = Query(default=None)):
    if mode not in ("same-node", "adjusted", "best"):
        mode = "same-node"
    with get_db() as conn:
        ctx = _scenario_context(conn, scenario_id, suite, mode)
        model = model_detail(conn, name)
        ctx["mode"] = mode
        ctx["compare"] = _params_compare_view(conn, ctx, configs, bool(diff))

    groups = build_config_groups(ctx["comp"])
    inners = {g["id"]: build_group_inner(ctx["comp"], g) for g in groups}
    ctx["groups"] = groups
    ctx["group_tops"] = [inners[g["id"]] for g in groups]
    ctx["has_group_variants"] = any(len(g["configs"]) > 1 for g in groups)
    ctx["group_matrix"] = build_group_matrix(ctx["comp"], groups, inners)
    ctx["single_group_inner"] = (
        ctx["group_tops"][0] if len(groups) == 1 else None)
    best = None
    for i, ga in enumerate(groups):
        for gb in groups[i + 1:]:
            gp = build_group_pk(ctx["comp"], ga, gb,
                                inners[ga["id"]], inners[gb["id"]])
            if best is None or gp["compared_count"] > best["compared_count"]:
                best = gp
    ctx["group_pk"] = best
    ctx["group_pk_data"] = [
        {"label": c["label"], "score": c["score"], "status": c["status"]}
        for c in (best["comparisons"] if best else [])
    ]
    return templates.TemplateResponse(request, "compare.html", {
        "model": model, **ctx,
    })


@router.get("/models/{name:path}")
def page_model(request: Request, name: str):
    with get_db() as conn:
        model = model_detail(conn, name)
    if not model:
        raise HTTPException(404, "模型不存在")
    return templates.TemplateResponse(request, "model.html", {"model": model})


@router.get("/partials/scenarios/{scenario_id}/params")
def partial_params(request: Request, scenario_id: int,
                   configs: list[int] | None = Query(default=None),
                   diff: int = Query(default=1)):
    with get_db() as conn:
        ctx = _scenario_context(conn, scenario_id, None, "same-node")
        compare = _params_compare_view(conn, ctx, configs, bool(diff))
    return templates.TemplateResponse(request, "partials/params_compare.html", {
        "compare": compare,
    })


@router.get("/partials/scenarios/{scenario_id}/comparison")
def partial_comparison(request: Request, scenario_id: int,
                       suite: int | None = Query(default=None),
                       mode: str = Query(default="same-node"),
                       configs: list[int] | None = Query(default=None),
                       nodes: list[str] | None = Query(default=None)):
    if mode not in ("same-node", "adjusted", "best"):
        mode = "same-node"
    with get_db() as conn:
        full_comp = cached_comparison(conn, scenario_id, None)
        comp = (cached_comparison(conn, scenario_id, None, configs, nodes)
                if configs or nodes else full_comp)
    suites = comp["suites"]
    selected = next((s for s in suites if suite is not None and s["suite"]["id"] == suite),
                    suites[0] if suites else None)
    full_suites = full_comp["suites"]
    full_selected = next((s for s in full_suites
                          if suite is not None and s["suite"]["id"] == suite),
                         full_suites[0] if full_suites else None)
    option_ids = full_selected["config_ids"] if full_selected else []
    config_options = [{"id": cid, "name": full_comp["configs"][cid]["name"]}
                      for cid in option_ids if cid in full_comp["configs"]]
    node_options = _suite_node_labels(full_selected)
    table = build_table(comp, selected, mode) if selected else []
    return templates.TemplateResponse(request, "partials/comparison.html", {
        "comp": comp, "selected": selected, "mode": mode, "table": table,
        "node_matrix": (build_node_matrix(comp, selected)
                        if selected and mode == "same-node" else []),
        "scenario_id": scenario_id,
        "config_options": config_options,
        "selected_config_ids": selected["config_ids"] if selected else [],
        "node_options": node_options,
        "selected_nodes": comp.get("node_filter") or node_options,
        "chart_data": chart_payload(comp, selected) if selected else {},
    })


@router.get("/partials/scenarios/{scenario_id}/pk")
def partial_pk(request: Request, scenario_id: int,
               pk_a: int = Query(...), pk_b: int = Query(...)):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
    pk = build_pk_view(comp, pk_a, pk_b)
    pk_data = [
        {"label": c["label"], "score": c["score"], "status": c["status"]}
        for c in (pk["comparisons"] if pk else [])
    ]
    return templates.TemplateResponse(request, "partials/pk_detail.html", {
        "pk": pk, "pk_data": pk_data,
    })


@router.get("/partials/scenarios/{scenario_id}/pk_case")
def partial_pk_case(request: Request, scenario_id: int, case: int = Query(...),
                    pk_a: int = Query(...), pk_b: int = Query(...)):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
        case_row = conn.execute("SELECT * FROM test_case WHERE id = ?", (case,)).fetchone()
    case_out = next((c for s in comp["suites"] for c in s["cases"]
                     if c["case"]["id"] == case), None)
    metrics = []
    if case_out:
        cell_a = case_out["cells"].get(pk_a, {})
        cell_b = case_out["cells"].get(pk_b, {})
        pw = next((p for p in case_out.get("pairwise") or []
                   if {p["a"], p["b"]} == {pk_a, pk_b}), None)
        for key in case_out["metric_keys"]:
            ca, cb = cell_a.get(key), cell_b.get(key)
            records = case_out.get("best_records") or {}

            def rep(cell, cid):
                if not cell:
                    return None, None, None
                means = [r["value"] for r in cell["same"].values()]
                mean = cell.get('rate_mean', sum(means) / len(means) if means else None)
                record = records.get(cid)
                value = (record or {}).get("metrics", {}).get(key)
                if value is None:
                    return cell["best"]["value"], mean, None
                return value, mean, {"run_id": record["run_id"], "node": record["node"]}

            a_best, a_mean, a_record = rep(ca, pk_a)
            b_best, b_mean, b_record = rep(cb, pk_b)
            detail = (pw or {}).get("metrics", {}).get(key)
            score = None
            if detail:
                score = (detail.get("metric_score")
                         if pw["a"] == pk_a else detail.get("metric_score_b"))
            metrics.append({
                "key": key, "def": comp["metric_defs"][key],
                "a_best": a_best, "a_mean": a_mean, "a_record": a_record,
                "b_best": b_best, "b_mean": b_mean, "b_record": b_record,
                "score": score,
            })
    case_params = {}
    if case_row and case_row["params"]:
        try:
            case_params = json.loads(case_row["params"])
        except (TypeError, json.JSONDecodeError):
            case_params = {}
    repro = (case_out.get("repro") or {}) if case_out else {}
    return templates.TemplateResponse(request, "partials/pk_case_detail.html", {
        "case": dict(case_row) if case_row else None,
        "case_params": case_params,
        "a": comp["configs"].get(pk_a), "b": comp["configs"].get(pk_b),
        "repro_a": repro.get(pk_a), "repro_b": repro.get(pk_b),
        "metrics": metrics, "scenario_id": scenario_id,
    })


@router.get("/partials/scenarios/{scenario_id}/pk_variant")
def partial_pk_variant(request: Request, scenario_id: int,
                       pk_a: int = Query(...), pk_b: int = Query(...)):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
    pk = build_pk_view(comp, pk_a, pk_b)
    pk_data = [
        {"label": c["label"], "score": c["score"], "status": c["status"]}
        for c in (pk["comparisons"] if pk else [])
    ]
    return templates.TemplateResponse(request, "partials/pk_detail_body.html", {
        "pk": pk, "pk_data": pk_data,
    })


@router.get("/partials/scenarios/{scenario_id}/pk_group_inner")
def partial_pk_group_inner(request: Request, scenario_id: int, g: int = Query(...)):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
    groups = build_config_groups(comp)
    group = next((grp for grp in groups if grp["id"] == g), None)
    if not group:
        return templates.TemplateResponse(request, "partials/pk_group_inner.html", {
            "group": None, "matrix_rows": [], "variant_pk": None,
            "variant_pk_data": [], "scenario_id": scenario_id,
        })
    inner = build_group_inner(comp, group)
    return templates.TemplateResponse(request, "partials/pk_group_inner.html", {
        "group": group, "matrix_rows": inner["matrix_rows"],
        "top": inner["top"], "top_score": inner["top_score"],
        "top_stats": inner["top_stats"],
        "variant_pk": inner["variant_pk"],
        "variant_pk_data": inner["variant_pk_data"], "scenario_id": scenario_id,
    })


@router.get("/partials/scenarios/{scenario_id}/pk_group")
def partial_pk_group(request: Request, scenario_id: int,
                     ga: int = Query(...), gb: int = Query(...)):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
    groups = build_config_groups(comp)
    group_a = next((g for g in groups if g["id"] == ga), None)
    group_b = next((g for g in groups if g["id"] == gb), None)
    if not group_a or not group_b:
        return templates.TemplateResponse(request, "partials/pk_group_detail.html", {
            "pk": None, "variant_rows": [], "variant_pk": None,
            "variant_pk_data": [], "scenario_id": scenario_id,
        })
    gp = build_group_pk(comp, group_a, group_b)
    variant_rows = build_group_variant_rows(comp, group_a, group_b)
    pk_data = [
        {"label": c["label"], "score": c["score"], "status": c["status"]}
        for c in gp["comparisons"]
    ]
    return templates.TemplateResponse(request, "partials/pk_group_detail.html", {
        "pk": gp, "pk_data": pk_data, "variant_rows": variant_rows,
        "scenario_id": scenario_id,
    })


@router.get("/partials/scenarios/{scenario_id}/drilldown")
def partial_drilldown(request: Request, scenario_id: int,
                      case: int = Query(...), metric: str = Query(...),
                      config: int = Query(...), mode: str = Query(default="same-node")):
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
        scope_ids = effective_scenario_ids(conn, scenario_id)
        scope_ph = ",".join("?" * len(scope_ids))
        case_row = conn.execute("SELECT * FROM test_case WHERE id = ?", (case,)).fetchone()
        cfg_row = conn.execute("SELECT * FROM config_set WHERE id = ?", (config,)).fetchone()
        runs = conn.execute(
            "SELECT r.*, n.label AS node_label, cr.metrics, cr.n_measured, cr.err_count"
            " FROM run r JOIN node n ON n.id = r.node_id"
            " JOIN case_result cr ON cr.run_id = r.id"
            " WHERE r.config_id = ? AND cr.case_id = ?"
            f" AND r.scenario_id IN ({scope_ph}) ORDER BY r.id",
            (config, case, *scope_ids)).fetchall()
        model_row = conn.execute(
            "SELECT name FROM model WHERE id = ?",
            (cfg_row["model_id"],)).fetchone() if cfg_row else None
    model_name = model_row["name"] if model_row else ""
    run_items = []
    for r in runs:
        metrics = json.loads(r["metrics"])
        manifest = json.loads(r["manifest"] or "{}")
        run_items.append({
            "id": r["id"], "node": r["node_label"], "value": metrics.get(metric),
            "n_measured": r["n_measured"], "valid": bool(r["valid"]),
            "excluded": bool(r["excluded"]), "started_at": r["started_at"],
            "worker_label": r["worker_label"],
            "repro_cmd": resolve_repro(
                model_name, dict(cfg_row) if cfg_row else {},
                {"manifest": manifest, "backend": r["backend"],
                 "node_label": r["node_label"]},
                dict(case_row) if case_row else {}),
        })
    cell = None
    for s in comp["suites"]:
        for c in s["cases"]:
            if c["case"]["id"] == case:
                cell = c["cells"].get(config, {}).get(metric)
    return templates.TemplateResponse(request, "partials/drilldown.html", {
        "case": dict(case_row) if case_row else None,
        "config": dict(cfg_row) if cfg_row else None,
        "metric": metric, "metric_def": comp["metric_defs"].get(metric),
        "mode": mode, "cell": cell, "runs": run_items,
    })


@router.get("/partials/scenarios/{scenario_id}/case_runs")
def partial_case_runs(request: Request, scenario_id: int, case: int = Query(...),
                      config: list[int] | None = Query(default=None)):
    """某个 case 的分节点执行数据；同一节点多条记录可展开查看。"""
    with get_db() as conn:
        comp = cached_comparison(conn, scenario_id, None)
        scope_ids = effective_scenario_ids(conn, scenario_id)
        scope_ph = ",".join("?" * len(scope_ids))
        case_row = conn.execute("SELECT * FROM test_case WHERE id = ?", (case,)).fetchone()
        sql = ("SELECT r.*, n.label AS node_label, cs.name AS config_name,"
               " cr.metrics, cr.n_measured, cr.err_count"
               " FROM run r JOIN node n ON n.id = r.node_id"
               " JOIN case_result cr ON cr.run_id = r.id"
               " JOIN config_set cs ON cs.id = r.config_id"
               f" WHERE cr.case_id = ? AND r.scenario_id IN ({scope_ph})")
        params: list = [case, *scope_ids]
        if config:
            sql += f" AND r.config_id IN ({','.join('?' * len(config))})"
            params.extend(config)
        runs = conn.execute(sql + " ORDER BY r.config_id, n.label, r.id", params).fetchall()

    metric_defs = comp["metric_defs"]
    run_items = []
    for r in runs:
        try:
            metrics = json.loads(r["metrics"] or "{}")
        except (TypeError, json.JSONDecodeError):
            metrics = {}
        run_items.append({
            "id": r["id"], "config_id": r["config_id"], "config_name": r["config_name"],
            "node": r["node_label"], "metrics": metrics,
            "n_measured": r["n_measured"], "err_count": r["err_count"],
            "valid": bool(r["valid"]), "excluded": bool(r["excluded"]),
            "started_at": r["started_at"], "worker_label": r["worker_label"],
        })

    metric_keys: list[str] = []
    for item in run_items:
        for key in item["metrics"]:
            if key in metric_defs and key not in metric_keys:
                metric_keys.append(key)
    metric_keys = [k for k in metric_defs if k in metric_keys]

    config_order: list[int] = []
    if config:
        for cid in config:
            if cid not in config_order:
                config_order.append(cid)
    for item in run_items:
        if item["config_id"] not in config_order:
            config_order.append(item["config_id"])

    by_config: dict[int, list[dict]] = {}
    for item in run_items:
        by_config.setdefault(item["config_id"], []).append(item)

    configs_view = []
    for cid in config_order:
        items = by_config.get(cid)
        if not items:
            continue
        by_node: dict[str, list[dict]] = {}
        for item in items:
            by_node.setdefault(item["node"], []).append(item)
        nodes = []
        for label in sorted(by_node):
            records = sorted(by_node[label], key=lambda r: r["id"])
            valid_records = [r for r in records if r["valid"] and not r["excluded"]]
            means = {}
            for key in metric_keys:
                values = [r["metrics"].get(key) for r in valid_records
                          if r["metrics"].get(key) is not None]
                means[key] = (rate_mean(r['metrics'] for r in valid_records) if key == RATE
                              else (sum(values) / len(values)) if values else None)
            nodes.append({
                "label": label, "records": records,
                "valid_count": len(valid_records), "means": means,
            })
        cfg = comp["configs"].get(cid) or {"id": cid, "name": items[0]["config_name"]}
        configs_view.append({"config": cfg, "nodes": nodes})

    return templates.TemplateResponse(request, "partials/case_runs.html", {
        "case": dict(case_row) if case_row else None,
        "configs": configs_view, "metric_keys": metric_keys,
        "metric_defs": metric_defs,
    })


RUNS_PAGE_SIZE = 200


@router.get("/runs")
def page_runs(request: Request, page: int = Query(default=1, ge=1),
              node: str | None = Query(default=None),
              execution_group: str | None = Query(default=None),
              config: str | None = Query(default=None)):
    offset = (page - 1) * RUNS_PAGE_SIZE
    with get_db() as conn:
        node_options = [dict(r) for r in conn.execute(
            "SELECT id, label, description FROM node ORDER BY label").fetchall()]
        if node == "":
            node = None
        if node and not any(n["label"] == node for n in node_options):
            raise HTTPException(404, "节点不存在")
        config_sql = (
            "SELECT DISTINCT cfg.name FROM run r "
            "JOIN config_set cfg ON cfg.id = r.config_id"
        )
        config_params = []
        if node:
            config_sql += " JOIN node n ON n.id = r.node_id WHERE n.label = ?"
            config_params.append(node)
        config_sql += " ORDER BY cfg.name"
        config_options = [r["name"] for r in conn.execute(
            config_sql, config_params).fetchall()]
        if config == "":
            config = None
        if config and config not in config_options:
            config = None
        groups = execution_groups(conn, node_label=node, config_name=config)
        if execution_group == "":
            execution_group = None
        if execution_group and execution_group not in groups:
            raise HTTPException(404, "执行归组不存在")
        data = runs_by_node(conn, limit=RUNS_PAGE_SIZE, offset=offset,
                            node_label=node, execution_group=execution_group,
                            config_name=config)
    total = data["total"]
    pages = max(1, (total + RUNS_PAGE_SIZE - 1) // RUNS_PAGE_SIZE)
    shown = sum(len(n["runs"]) for n in data["nodes"])
    return templates.TemplateResponse(request, "runs.html", {
        "nodes": data["nodes"], "total": total, "page": page, "pages": pages,
        "page_size": RUNS_PAGE_SIZE, "start": offset + 1 if shown else 0,
        "end": offset + shown, "node_options": node_options, "selected_node": node,
        "execution_groups": groups, "selected_execution_group": execution_group,
        "config_options": config_options, "selected_config": config,
    })


@router.get("/runs/compare")
def page_run_compare(request: Request, a: int = Query(...), b: int = Query(...)):
    if a == b:
        raise HTTPException(400, "请选择两条不同的运行记录")
    with get_db() as conn:
        comparison = run_comparison(conn, a, b)
    if not comparison:
        raise HTTPException(404, "运行记录不存在")
    config_map = {}
    for label, run in (("A", comparison["a"]), ("B", comparison["b"])):
        cfg = run.get("config")
        if not cfg:
            continue
        config_map.setdefault(cfg["id"], {
            "id": cfg["id"], "name": cfg.get("name"), "label": label,
            "params": cfg.get("params") or {}, "deploy": cfg.get("deploy") or {},
            "fingerprint": cfg.get("fingerprint"),
        })
    if len(config_map) > 1:
        comparison["param_diff"] = deploy_compare_view(
            {"configs": config_map}, list(config_map), diff=True)
    return templates.TemplateResponse(request, "run_compare.html", {
        "cmp": comparison,
    })


@router.get("/runs/groups")
def page_run_groups(request: Request, node: str | None = Query(default=None),
                    config: str | None = Query(default=None)):
    with get_db() as conn:
        node_options = [dict(r) for r in conn.execute(
            "SELECT id, label, description FROM node ORDER BY label").fetchall()]
        if node == "":
            node = None
        if node and not any(n["label"] == node for n in node_options):
            raise HTTPException(404, "节点不存在")
        config_sql = "SELECT DISTINCT cfg.name FROM run r JOIN config_set cfg ON cfg.id=r.config_id"
        args = []
        if node:
            config_sql += " JOIN node n ON n.id=r.node_id WHERE n.label=?"
            args.append(node)
        config_options = [r["name"] for r in conn.execute(
            config_sql + " ORDER BY cfg.name", args).fetchall()]
        if config == "":
            config = None
        if config and config not in config_options:
            config = None
        groups = grouped_runs(conn, node, config)
        groups_by_node = grouped_runs_by_node(conn, node, config)
    return templates.TemplateResponse(request, "run_groups.html", {
        "groups": groups, "node_options": node_options, "config_options": config_options,
        "groups_by_node": groups_by_node,
        "selected_node": node, "selected_config": config,
    })


@router.get("/runs/groups/compare")
def page_run_groups_compare(request: Request, group: list[str] = Query(default=[]),
                            node: str | None = Query(default=None),
                            config: str | None = Query(default=None),
                            base: str | None = Query(default=None)):
    selections = []
    for item in dict.fromkeys(group):
        if "::" not in item:
            continue
        item_node, name = item.split("::", 1)
        selections.append((item_node, name))
    if len(selections) < 2:
        raise HTTPException(400, "至少选择两个归组")
    if base is not None and base not in [f"{n}::{g}" for n, g in selections]:
        raise HTTPException(400, "基线归组必须在所选归组中")
    with get_db() as conn:
        comparison = grouped_comparison(conn, selections, node, config, base)
        if not comparison:
            raise HTTPException(404, "归组不存在或不匹配当前筛选条件")
        config_ids = list(dict.fromkeys(cid for col in comparison["configs"] for cid in col["config_ids"]))
        config_rows = conn.execute(
            "SELECT * FROM config_set WHERE id IN ({})".format(
                ",".join("?" * len(config_ids))), config_ids).fetchall()
    config_map = {}
    for row in config_rows:
        item = dict(row)
        item["params"] = json.loads(item.get("params") or "{}")
        item["deploy"] = json.loads(item.get("deploy") or "{}")
        config_map[item["id"]] = item
    comparison["param_diff"] = deploy_compare_view(
        {"configs": config_map}, config_ids, diff=True) if len(config_ids) > 1 else None
    comparison["anchor"] = "run-group-compare"
    return templates.TemplateResponse(request, "run_groups_compare.html", {
        "cmp": comparison, "filters": {k: v for k, v in (("node", node), ("config", config)) if v},
    })


@router.get("/runs/configs")
def page_node_configs(request: Request, node: str | None = Query(default=None),
                      config: str | None = Query(default=None)):
    with get_db() as conn:
        nodes = [dict(r) for r in conn.execute(
            "SELECT id, label, description FROM node ORDER BY label").fetchall()]
        data = node_configs(conn, node) if node else None
        all_configs = all_node_configs(conn) if not node else []
        config_options = [r["name"] for r in conn.execute(
            "SELECT DISTINCT name FROM config_set ORDER BY name").fetchall()]
    if config and config not in config_options:
        config = None
    configs = data["configs"] if data else all_configs
    if config:
        configs = [item for item in configs if item["config_name"] == config]
    configs_by_node = []
    by_node = {}
    for item in configs:
        label = item.get("node_label") or (data["node"]["label"] if data else "")
        by_node.setdefault(label, []).append(item)
    for label, items in sorted(by_node.items()):
        configs_by_node.append({"label": label, "configs": items})
    if node and not data:
        raise HTTPException(404, "节点不存在")
    return templates.TemplateResponse(request, "node_configs.html", {
        "nodes": nodes, "node": data["node"] if data else None,
        "configs": configs, "config_options": config_options, "selected_config": config,
        "configs_by_node": configs_by_node,
        "scenarios": data["scenarios"] if data else [],
        "selected_node": node,
    })


@router.get("/runs/configs/compare-cross")
def page_cross_node_config_compare(request: Request,
                                   target: list[str] = Query(default=[]),
                                   base: str | None = Query(default=None)):
    targets = []
    for value in dict.fromkeys(target):
        if "::" not in value:
            continue
        node, config_id = value.rsplit("::", 1)
        try:
            targets.append((node, int(config_id)))
        except ValueError:
            continue
    with get_db() as conn:
        try:
            comparison = cross_node_config_comparison(conn, targets, base)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    config_map = {c["config_id"]: {"id": c["config_id"], "name": c["config_name"],
                                   "label": c["label"], "params": c["params"],
                                   "deploy": c["deploy"], "fingerprint": c["fingerprint"]}
                  for c in comparison["configs"]}
    comparison["param_diff"] = deploy_compare_view({"configs": config_map},
                                                    list(config_map), diff=True)
    comparison["anchor"] = "cross-node-config-compare"
    comparison["cross_node"] = True
    return templates.TemplateResponse(request, "node_config_compare.html", {"cmp": comparison,
                                                                              "cross_node": True})


def _legacy_node_redirect(request: Request) -> RedirectResponse:
    node = request.query_params.get("node")
    target = "/runs/configs" + (f"?node={quote(node)}" if node else "")
    return RedirectResponse(target, status_code=307)


@router.get("/runs/scenarios")
def legacy_node_scenarios(request: Request):
    return _legacy_node_redirect(request)


def _node_config_compare_view(request: Request, node: str,
                              config: list[int] | None,
                              base: int | None = None):
    ids = config or []
    if len(set(ids)) < 2:
        raise HTTPException(400, "至少选择两个配置")
    with get_db() as conn:
        try:
            comparison = node_config_comparison(conn, node, ids, base)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    if not comparison:
        raise HTTPException(404, "节点不存在")
    config_map = {
        cfg["config_id"]: {
            "id": cfg["config_id"], "name": cfg["config_name"],
            "label": cfg.get("label"),
            "params": cfg.get("params") or {}, "deploy": cfg.get("deploy") or {},
            "fingerprint": cfg.get("fingerprint"),
        }
        for cfg in comparison["configs"]
    }
    comparison["param_diff"] = deploy_compare_view(
        {"configs": config_map},
        [cfg["config_id"] for cfg in comparison["configs"]], diff=True)
    comparison["anchor"] = "node-config-compare-" + "-".join(
        str(cfg["config_id"]) for cfg in comparison["configs"])
    return templates.TemplateResponse(request, "node_config_compare.html", {
        "cmp": comparison,
    })


@router.get("/runs/configs/compare")
def page_node_config_compare(
        request: Request, node: str = Query(...),
        config: list[int] | None = Query(default=None),
        base: int | None = Query(default=None)):
    return _node_config_compare_view(request, node, config, base)


@router.get("/runs/scenarios/compare")
def legacy_node_scenario_compare(request: Request):
    return _legacy_node_redirect(request)


# Keep the static /runs/groups routes above this dynamic route. FastAPI matches
# routes in declaration order and otherwise treats "groups" as a run_id.
@router.get("/runs/{run_id}")
def page_run(request: Request, run_id: int):
    with get_db() as conn:
        run = run_detail(conn, run_id)
        if not run:
            raise HTTPException(404, "run 不存在")
        metric_defs = {r["key"]: dict(r) for r in
                       conn.execute("SELECT * FROM metric_def").fetchall()}
        primary = ('ttft_mean_s', 'tpot_mean_ms', 'out_tps', TOTAL, RATE, ESTIMATE)
        metric_defs = {k: metric_defs[k] for k in dict.fromkeys((*primary, *metric_defs))
                       if k in metric_defs and (k not in (*COUNTS, LENGTH) or any(
                           cr['metrics'].get(k) is not None for cr in run['case_results']))}
        logs_by_case = _run_case_logs(
            conn, run_id, [cr["case_key"] for cr in run["case_results"]])
        for cr in run["case_results"]:
            cr["logs"] = logs_by_case.get(cr["case_key"], [])
    artifacts_render = []
    for art in run["artifacts"]:
        path = artifact_path(art["rel_path"])
        exists = path is not None and path.is_file()
        item = {"art": art, "exists": exists}
        if art["kind"] == "md" and exists:
            item["html"] = render_markdown(path.read_text(encoding="utf-8"), run["artifacts"])
        elif (art["kind"] in {"log", "json", "csv"} and exists
              and Path(art["rel_path"]).suffix.lower() in TEXT_PREVIEW_SUFFIXES):
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                item["missing"] = True
            else:
                if art["kind"] == "json":
                    try:
                        content = json.dumps(
                            json.loads(content), ensure_ascii=False, indent=2)
                    except json.JSONDecodeError:
                        pass
                item["truncated"] = len(content) > CONSOLE_LOG_PREVIEW_LIMIT
                preview = content[:CONSOLE_LOG_PREVIEW_LIMIT]
                item["text"] = preview
                item["text_html"], item["has_ansi"] = render_ansi(preview)
        artifacts_render.append(item)
    manifest_pretty = json.dumps(run["manifest"], ensure_ascii=False, indent=2)
    repro_items = []
    model_name = (run.get("model") or {}).get("name") or ""
    suite_key = (run.get("suite") or {}).get("key") or ""
    for cr in run["case_results"]:
        repro_items.append({
            "case_key": cr["case_key"],
            "cmd": resolve_repro(model_name, run.get("config") or {}, run, cr, suite_key),
        })
    return templates.TemplateResponse(request, "run.html", {
        "run": run, "metric_defs": metric_defs, "artifacts_render": artifacts_render,
        "manifest_pretty": manifest_pretty, "repro_items": repro_items,
        "preview_limit_kb": CONSOLE_LOG_PREVIEW_LIMIT // 1000,
    })


@router.get("/catalog")
def page_catalog(request: Request):
    with get_db() as conn:
        models = [dict(r) for r in conn.execute("SELECT * FROM model ORDER BY name").fetchall()]
        for m in models:
            m["aliases"] = json.loads(m["aliases"])
        suites = [dict(r) for r in conn.execute("SELECT * FROM suite ORDER BY key").fetchall()]
        for s in suites:
            s["cases"] = [dict(r) for r in conn.execute(
                "SELECT * FROM test_case WHERE suite_id = ? ORDER BY sort_order, id",
                (s["id"],)).fetchall()]
            for c in s["cases"]:
                c["params"] = json.loads(c["params"])
        scenarios = [dict(r) for r in conn.execute(
            "SELECT * FROM scenario ORDER BY model_id, id").fetchall()]
        for s in scenarios:
            s["suite_keys"] = [r["key"] for r in conn.execute(
                "SELECT su.key FROM suite su JOIN scenario_suite ss ON ss.suite_id = su.id"
                " WHERE ss.scenario_id = ?", (s["id"],)).fetchall()]
            s["scoring"] = json.loads(s["scoring"] or "{}")
            s["source_scenario_ids"] = parse_source_scenario_ids(
                s.get("source_scenario_ids"))
            s["config_ids"] = parse_config_ids(s.get("config_ids"))
        configs = [dict(r) for r in conn.execute(
            "SELECT * FROM config_set ORDER BY model_id, id").fetchall()]
        model_names = {m["id"]: m["name"] for m in models}
        for c in configs:
            c["params"] = json.loads(c["params"])
            c["deploy"] = json.loads(c.get("deploy") or "{}")
            c["model_name"] = model_names.get(c["model_id"])
        metric_defs = [dict(r) for r in conn.execute(
            "SELECT * FROM metric_def ORDER BY rowid").fetchall()]
        nodes = [dict(r) for r in conn.execute("SELECT * FROM node ORDER BY label").fetchall()]
    return templates.TemplateResponse(request, "catalog.html", {
        "models": models, "suites": suites, "scenarios": scenarios, "configs": configs,
        "metric_defs": metric_defs, "nodes": nodes,
    })
