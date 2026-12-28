"""Recover missing metrics only from case logs validated against output throughput."""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import config
from .db import get_db
from .entities import seed_metric_defs
from .normalize import ESTIMATE, TOTAL


_NUMBER = r'(\d{1,15}(?:\.\d{1,12})?)'
_EVAL = re.compile(r'Output Throughput \(tok/s\)\s*│\s*' + _NUMBER +
                   r'\s*│\s*│\s*Total Throughput \(tok/s\)\s*│\s*' + _NUMBER + r'\s*│')
_ACCEPT = re.compile(r'Spec\. Accept Rate\s*│\s*' + _NUMBER + r'%')
_COMPLETION = re.compile(r'Completion tok/s\s*│\s*' + _NUMBER + r'\s*│')
_RATIO = re.compile(r'Spec\. Accept Rate\s*│\s*' + _NUMBER + r'\s*│')
_GUIDE = re.compile(r'\| [a-zA-Z_-]+\s*\|(?:[^|\n]+\|){4}\s*' + _NUMBER +
                    r'\s*\|\s*' + _NUMBER + r'\s*\|')


def _extract(text, out, verified):
    pairs = set(_EVAL.findall(text))
    if len(pairs) == 1:
        output, total = map(float, next(iter(pairs)))
        if abs(output - out) <= .005001 and total >= output:
            yield TOTAL, total, 'EvalScope'
            completion = set(_COMPLETION.findall(text))
            ratios = set(_RATIO.findall(text))
            if len(completion) == len(ratios) == 1:
                verified.add((completion.pop(), float(ratios.pop())))
            rates = {float(x) for x in _ACCEPT.findall(text)}
            if len(rates) == 1 and max(rates) <= 100:
                yield ESTIMATE, rates.pop() / 100, 'EvalScope'
    for section in text.split('Server Throughput Statistics (All Requests)')[1:]:
        table = section[:900].split('\n\n', 1)[0]
        if 'Total Tokens' not in table or 'Per Sec' not in table:
            continue
        for o, t in _GUIDE.findall(table):
            if abs(float(o) - out) <= .050001 and float(t) >= float(o):
                yield TOTAL, float(t), 'GuideLLM'


def infer_metrics(metrics, logs, root):
    out = metrics.get('out_tps')
    if out is None or all(metrics.get(k) is not None for k in (TOTAL, ESTIMATE)):
        return {}
    candidates = defaultdict(dict)
    verified = set()
    summaries = []
    root = root.resolve()
    for rel, artifact_id in logs:
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        try:
            with path.open('rb') as f:
                # Summary tables are at the end, after potentially large progress logs.
                f.seek(max(0, path.stat().st_size - 2**20))
                text = f.read(2**20).decode(errors='replace')
        except OSError:
            continue
        text = re.sub(r'\x1b\[[0-9;]*m', '', text)
        if not _EVAL.search(text) and metrics.get(ESTIMATE) is None:
            completion = set(_COMPLETION.findall(text))
            rates = set(_ACCEPT.findall(text))
            if len(completion) == len(rates) == 1:
                summaries.append((completion.pop(), float(rates.pop()) / 100, rel, artifact_id))
        for key, value, tool in _extract(text, out, verified):
            if metrics.get(key) is None:
                candidates[key][value] = dict(value=value, tool=tool, path=rel,
                                              artifact_id=artifact_id, was_null=key in metrics)
    # Split EvalScope stdout/stderr: join by the common completion rate and rounded ratio.
    for completion, rate, rel, artifact_id in summaries:
        if rate <= 1 and any(c == completion and abs(r - rate) <= .005001 for c, r in verified):
            candidates[ESTIMATE][rate] = dict(value=rate, tool='EvalScope', path=rel,
                                              artifact_id=artifact_id, was_null=ESTIMATE in metrics)
    return {key: next(iter(values.values())) for key, values in candidates.items()
            if len(values) == 1}


def original_metrics(metrics, sources):
    # Duplicate checks must use the original upload, even after a signature rebuild.
    for key in (TOTAL, ESTIMATE):
        if key in sources:
            if sources[key]['was_null']:
                metrics[key] = None
            else:
                metrics.pop(key, None)
    return metrics


def enrich_run(conn, run_id, apply):
    logs = defaultdict(list)
    for art in conn.execute("SELECT id, rel_path, title FROM artifact WHERE run_id=? AND kind='log'",
                            (run_id,)):
        path = Path(art['rel_path'])
        title = Path(art['title'] or '')
        names = ('console.log', 'stdout.log', 'stderr.log')
        if title.name in names and title.parent.name:
            case = str(title.parent)
        elif path.name in names:
            case = path.parent.name
        elif path.parent.parent.name == 'console-logs' and path.suffix == '.log':
            case = path.stem
        else:
            continue
        logs[case].append((art['rel_path'], art['id']))
    changes = {}
    for row in conn.execute('SELECT case_id, case_key, metrics FROM case_result cr '
                            'JOIN test_case tc ON tc.id=cr.case_id WHERE run_id=?', (run_id,)):
        key = row['case_key']
        metrics = json.loads(row['metrics'])
        sources = infer_metrics(metrics, logs[key], config.ARTIFACTS_DIR)
        if not sources:
            continue
        changes[key] = sources
        if apply:
            metrics.update({k: s['value'] for k, s in sources.items()})
            conn.execute('UPDATE case_result SET metrics=? WHERE run_id=? AND case_id=?',
                         (json.dumps(metrics), run_id, row['case_id']))
    if changes and apply:
        manifest = json.loads(conn.execute('SELECT manifest FROM run WHERE id=?', (run_id,)).fetchone()[0])
        sources = manifest.setdefault('metric_sources', {})
        for key, values in changes.items():
            sources.setdefault(key, {}).update(values)
        conn.execute('UPDATE run SET manifest=? WHERE id=?', (json.dumps(manifest, ensure_ascii=False), run_id))
    return changes


def backfill(run_id=None, apply=False):
    counts = Counter()
    report = dict(dry_run=not apply, runs=0, cases=0, metrics=counts)
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        ids = [r[0] for r in conn.execute('SELECT id FROM run WHERE ? IS NULL OR id=?', (run_id, run_id))]
        if apply:
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            backup = Path(f'{config.DB_PATH}.bak-{stamp}-metrics')
            backup.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(config.DB_PATH)) as src, closing(sqlite3.connect(backup)) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('SQLite backup verification failed')
            report['backup'] = str(backup)
            seed_metric_defs(conn)
        for rid in ids:
            changes = enrich_run(conn, rid, apply)
            report['runs'] += bool(changes)
            report['cases'] += len(changes)
            for values in changes.values():
                counts.update(values.keys())
        if apply and counts:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('backfill_revision',?)", (stamp,))
    return report
