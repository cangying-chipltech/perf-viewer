import json
import sqlite3
from contextlib import closing

from app.backfill import backfill, infer_metrics
from app.db import get_db
from app.importer import import_runs, refresh_run_signatures
from app.normalize import ACCEPTED, DRAFT, ESTIMATE, LENGTH, RATE, TOTAL


SUMMARY = '''│ Output Throughput (tok/s) │ 117.55 │
│ Total Throughput (tok/s) │ 233.73 │
│ Spec. Accept Rate │ 0.66 │
│ Completion tok/s │ 117.56 │'''
DETAIL = '''│ Spec. Accept Rate │ 66.4% │
│ Completion tok/s │ 117.56 │'''


def test_automatic_and_historical_recovery(client, tmp_path):
    root = tmp_path / 'upload'
    root.mkdir()
    manifest = {'model': {'name': 'm'}, 'suite_key': 's', 'config': {'name': 'a', 'params': {'tp': 1}}}
    payload = {'backend': 'generic-json', 'node_label': 'lb', 'cases': [
        {'case_key': 'a', 'metrics': {'out_tps': 117.5538, RATE: .9, TOTAL: None},
         'stdout_log': 'a/out.log', 'stderr_log': 'a/err.log'}]}
    (root / 'normalized.json').write_text(json.dumps(payload))
    (root / 'a').mkdir()
    (root / 'a/out.log').write_text(DETAIL)
    (root / 'a/err.log').write_text(SUMMARY)
    assert import_runs(root, manifest, dry_run=True)['runs'][0]['status'] == 'would-import'
    entry = import_runs(root, manifest)['runs'][0]
    assert entry['status'] == 'imported'
    assert entry['recovered']['a'][ESTIMATE]['value'] == .664
    page = client.get('/runs/1').text
    assert '90.00%' in page and '66.40%' in page and '233.73' in page
    assert 'EvalScope 估算' in page
    with get_db() as conn:
        assert refresh_run_signatures(conn) == 0
        conn.execute('UPDATE case_result SET metrics=?', (json.dumps(payload['cases'][0]['metrics']),))
        conn.execute("UPDATE run SET manifest=json_remove(manifest,'$.metric_sources')")
    assert backfill()['metrics'] == {TOTAL: 1, ESTIMATE: 1}
    report = backfill(1, apply=True)
    assert report['metrics'] == {TOTAL: 1, ESTIMATE: 1}
    with closing(sqlite3.connect(report['backup'])) as backup:
        assert json.loads(backup.execute('SELECT metrics FROM case_result').fetchone()[0])[TOTAL] is None
    assert backfill()['cases'] == 0
    assert import_runs(root, manifest)['runs'][0]['status'] == 'duplicate'
    with get_db() as conn:
        assert refresh_run_signatures(conn) == 0


def test_no_overwrite_or_mismatched_logs(tmp_path):
    (tmp_path / 'a').write_text(SUMMARY + '\n' + DETAIL)
    logs = [('a', 1)]
    assert not infer_metrics({'out_tps': 13}, logs, tmp_path)
    assert not infer_metrics({'out_tps': 117.55, TOTAL: 500, ESTIMATE: 0}, logs, tmp_path)
    (tmp_path / 'b').write_text(SUMMARY.replace('233.73', '250') + '\n' + DETAIL.replace('66.4', '67.1'))
    assert not infer_metrics({'out_tps': 117.55}, logs + [('b', 2)], tmp_path)


def test_guidellm(tmp_path):
    (tmp_path / 'a').write_text('Server Throughput Statistics (All Requests)\n'
                                '| Total Tokens | Per Sec |\n| concurrent | 1 | 1 | 0.1 | 37.6 | 36.7 | 74.3 |')
    result = infer_metrics({'out_tps': 36.726987}, [('a', 2)], tmp_path)
    assert set(result) == {TOTAL} and result[TOTAL]['value'] == 74.3


def test_prometheus_delta(tmp_path):
    (tmp_path / 'before.prom').write_text(
        'vllm:spec_decode_num_drafts_total 10\n'
        'vllm:spec_decode_num_draft_tokens_total 100\n'
        'vllm:spec_decode_num_accepted_tokens_total 60\n')
    (tmp_path / 'after.prom').write_text(
        'vllm:spec_decode_num_drafts_total 30\n'
        'vllm:spec_decode_num_draft_tokens_total 300\n'
        'vllm:spec_decode_num_accepted_tokens_total 180\n')
    from app.backfill import infer_prom_metrics
    values = infer_prom_metrics({}, [('before', 'before.prom', 1), ('after', 'after.prom', 2)], tmp_path)
    assert values[RATE]['value'] == .6
    assert values[ACCEPTED]['value'] == 120
    assert values[DRAFT]['value'] == 200
    assert values[LENGTH]['value'] == 6
