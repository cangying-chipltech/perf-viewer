"""generic-json：直接符合 NormalizedRun schema 的 JSON。

接受单个对象或对象数组，字段：
model_name/model{name,aliases}, config_name/config{name,params}, node_label/node,
suite_key, cases[{case_key,metrics,n_measured,err_count,in_tok,out_tok,params,
console_log,stdout_log,stderr_log}],
valid, started_at, ended_at, worker_label。
"""

import json
import sys
from pathlib import Path

from ..normalize import (ACCEPTED, COUNTS, DRAFT, LENGTH, RATE, RATES, TOTAL,
                         NormalizedCase, NormalizedRun)
from .base import AdapterError


def _is_normalized(data) -> bool:
    if isinstance(data, list):
        return bool(data) and all(_is_normalized(item) for item in data)
    if not isinstance(data, dict):
        return False
    has_model = "model_name" in data or isinstance(data.get("model"), dict)
    has_config = "config_name" in data or isinstance(data.get("config"), dict)
    return isinstance(data.get("cases"), list) and (
        (has_model and has_config) or data.get("backend") == "generic-json")


def _count(value):
    return type(value) is int and value >= 0


def _node_rows(nodes):
    if isinstance(nodes, list):
        return nodes
    if not isinstance(nodes, dict):
        raise AdapterError('spec_decode.nodes 必须是数组或以节点地址为键的对象')
    rows = []
    for name, values in sorted(nodes.items()):
        if not isinstance(values, dict) or values.get('node', name) != name:
            raise AdapterError('spec_decode.nodes 节点明细无效或名称不一致')
        row = dict(values, node=name)
        for alias, key in (('accepted', 'accepted_tokens'), ('draft', 'draft_tokens'),
                           ('rate', 'acceptance_rate')):
            if alias in row:
                if key in row and row[key] != row[alias]:
                    raise AdapterError(f'spec_decode.nodes 的 {alias} 与 {key} 不一致')
                row[key] = row.pop(alias)
            value = row.get(key)
            if key != 'acceptance_rate' and isinstance(value, float) and value.is_integer():
                row[key] = int(value)
        rows.append(row)
    return rows


def _spec_decode(spec, metrics):
    if not isinstance(spec, dict) or spec.get('status') not in (
            'complete', 'incomplete', 'no_targets', 'no_drafts'):
        raise AdapterError('spec_decode.status 无效')
    source = spec.get('source', '')
    if not isinstance(source, str) or 'evalscope' in source.lower() or 'estimat' in source.lower():
        raise AdapterError('spec_decode 仅接受实测数据，不能使用 EvalScope 估算值')
    nodes = _node_rows(spec.get('nodes', []))
    if 'nodes' in spec:
        spec['nodes'] = nodes
    seen = set()
    accepted = drafts = collected = 0
    for row in nodes:
        name = row.get('node') if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise AdapterError('spec_decode 节点名称为空或重复')
        seen.add(name)
        a, d = row.get('accepted_tokens'), row.get('draft_tokens')
        rate = row.get('acceptance_rate')
        if rate is not None and (type(rate) not in (float, int) or not 0 <= rate <= 1):
            raise AdapterError('节点 acceptance_rate 必须在 0 到 1 之间')
        if (row.get('status', 'complete') not in ('complete', 'ok', 'no_drafts')
                or not _count(a) or not _count(d) or a > d):
            if not _count(a):
                row['accepted_tokens'] = None
            if not _count(d):
                row['draft_tokens'] = None
            row.update(status='incomplete', acceptance_rate=None)
            continue
        row.update(status='complete' if d else 'no_drafts', acceptance_rate=a / d if d else None)
        accepted += a
        drafts += d
        collected += 1
    expected = spec.setdefault('expected_nodes', len(nodes))
    reported = spec.setdefault('collected_nodes', collected)
    if not _count(expected) or not _count(reported):
        raise AdapterError('节点数必须是非负整数')
    if spec['status'] == 'complete':
        if (reported != expected or (nodes and (collected != expected or collected != len(nodes)))
                or (not nodes and 'nodes' in spec and expected)):
            spec['status'] = 'incomplete'
        elif nodes:
            if any(metrics.get(k) not in (None, v) for k, v in zip(COUNTS, (accepted, drafts))):
                raise AdapterError('spec_decode 节点计数与汇总不一致')
            metrics.update({ACCEPTED: accepted, DRAFT: drafts})
        if nodes:
            spec['collected_nodes'] = collected
    if spec['status'] != 'complete':
        for key in (RATE, LENGTH, *COUNTS):
            metrics.pop(key, None)


def _from_dict(data: dict, manifest: dict) -> NormalizedRun:
    model = data.get("model") or manifest.get("model") or {}
    if isinstance(model, str):
        model = {"name": model}
    config = data.get("config") or manifest.get("config") or {}
    cases = []
    for item in data["cases"]:
        if not isinstance(item, dict) or not isinstance(item.get('case_key'), str):
            raise AdapterError('generic-json 缺少 case_key')
        metrics = item.get("metrics", {})
        if not isinstance(metrics, dict):
            raise AdapterError("metrics 必须是数值对象")
        metrics = metrics.copy()
        for key, value in metrics.items():
            if value is None:
                continue
            if key in COUNTS and not _count(value):
                raise AdapterError(f"{key} 必须是非负整数")
            if type(value) not in (int, float) or not abs(value) <= sys.float_info.max:
                raise AdapterError(f"{key} 必须是有限数值")
            if key in RATES and not 0 <= value <= 1:
                raise AdapterError(f"{key} 必须在 0 到 1 之间")
            if key in (TOTAL, LENGTH) and value < 0:
                raise AdapterError(f"{key} 不能为负数")
        if not isinstance(item.get('meta') or {}, dict):
            raise AdapterError('case.meta 必须是对象')
        meta = dict(item.get('meta') or {})
        spec = item.get('spec_decode', meta.get('spec_decode'))
        if spec is not None:
            _spec_decode(spec, metrics)
            meta['spec_decode'] = spec
        a, d = metrics.get(ACCEPTED), metrics.get(DRAFT)
        if a is not None and d is not None:
            if a > d:
                raise AdapterError('accepted_tokens 不能超过 draft_tokens')
            if d:
                metrics[RATE] = a / d
        if d == 0:
            metrics.pop(RATE, None)
            metrics.pop(LENGTH, None)
            meta.setdefault('spec_decode', {})['status'] = 'no_drafts'
        cases.append(NormalizedCase(
            case_key=item["case_key"],
            metrics=metrics,
            n_measured=item.get("n_measured"),
            err_count=item.get("err_count"),
            in_tok=item.get("in_tok"),
            out_tok=item.get("out_tok"),
            params=item.get("params") or {},
            description=item.get("description", ""),
            repro_cmd=item.get("repro_cmd") or item.get("repro"),
            console_log=item.get("console_log"),
            stdout_log=item.get("stdout_log"),
            stderr_log=item.get("stderr_log"),
            meta=meta,
        ))
    run = NormalizedRun(
        model_name=data.get("model_name") or model.get("name") or "",
        model_aliases=data.get("model_aliases") or model.get("aliases") or [],
        config_name=data.get("config_name") or config.get("name") or "",
        config_params=data.get("config_params") if data.get("config_params") is not None
        else config.get("params") or {},
        node_label=data.get("node_label") or data.get("node") or manifest.get("node", ""),
        suite_key=data.get("suite_key") or manifest.get("suite_key", ""),
        backend="generic-json",
        cases=cases,
        valid=bool(data.get("valid", True)),
        started_at=data.get("started_at"),
        ended_at=data.get("ended_at"),
        worker_label=data.get("worker_label"),
        repro_cmd=data.get("repro_cmd") or data.get("repro"),
        meta=data.get("meta") or {},
    )
    if not run.config_name or run.config_params is None:
        raise AdapterError("generic-json 缺少 config{name,params}：未声明配置的导入拒绝入库")
    if not run.node_label:
        raise AdapterError("generic-json 缺少 node_label")
    if not run.suite_key:
        raise AdapterError("generic-json 缺少 suite_key")
    run.clean_metrics()
    return run


class GenericJsonAdapter:
    name = "generic-json"

    def _normalized_files(self, files: list[Path]) -> list[tuple[Path, object]]:
        out = []
        for path in files:
            if path.suffix.lower() != ".json":
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if _is_normalized(data):
                out.append((path, data))
        return out

    def detect(self, files: list[Path], manifest: dict) -> bool:
        return bool(self._normalized_files(files))

    def parse(self, root: Path, manifest: dict) -> list[NormalizedRun]:
        found = self._normalized_files([p for p in sorted(root.rglob("*")) if p.is_file()])
        if not found:
            raise AdapterError("未找到符合 NormalizedRun schema 的 JSON")
        runs = []
        for _path, data in found:
            items = data if isinstance(data, list) else [data]
            for item in items:
                runs.append(_from_dict(item, manifest))
        return runs
