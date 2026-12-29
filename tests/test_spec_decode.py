import json

import pytest

from app.db import get_db
from app.importer import refresh_run_signatures
from app.normalize import ACCEPTED, DRAFT, ESTIMATE, LENGTH, RATE, TOTAL
from app.scoring import load_comparison
from conftest import make_catalog, make_run, make_scenario


def upload(client, case, dry=True):
    manifest = {'model': {'name': 'm'}, 'suite_key': 'bench',
                'config': {'name': 'tp8', 'params': {'tp': 8}}}
    data = {'backend': 'generic-json', 'node_label': 'lb', 'suite_key': 'bench',
            'cases': [{'case_key': '64k-256-c8', **case}]}
    return client.post('/api/import', data={'dry_run': str(dry).lower()}, files={
        'manifest': ('manifest.json', json.dumps(manifest)),
        'files': ('normalized.json', json.dumps(data)),
    }, headers={'Authorization': 'Bearer test-token'})


def test_metrics_only(client):
    metrics = {TOTAL: 12580.32, RATE: .9286}
    case = {'metrics': metrics}
    assert upload(client, case).json()['runs'][0]['status'] == 'would-import'
    assert upload(client, case, False).status_code == 200
    assert client.get('/api/runs/1').json()['case_results'][0]['metrics'] == metrics
    assert '92.86%' in client.get('/runs/1').text


def test_estimates_rejected(client):
    assert upload(client, {'metrics': {RATE: .9}, 'spec_decode': {
        'status': 'complete', 'source': 'evalscope_estimate'}}).status_code == 400


def test_endpoint_map_round_trip(client):
    endpoint = 'http://127.0.0.1:8000/v1'
    case = {'metrics': {RATE: 6861 / 10134, TOTAL: 66.5608}, 'spec_decode': {
        'scope': 'cluster', 'status': 'complete', 'nodes': {
            endpoint: {'accepted': 6861.0, 'draft': 10134.0, 'rate': 6861 / 10134}}}}
    assert upload(client, case).json()['runs'][0]['status'] == 'would-import'
    assert upload(client, case, False).json()['runs'][0]['status'] == 'imported'
    row = client.get('/api/runs/1').json()['case_results'][0]
    assert row['metrics'][RATE] == 6861 / 10134
    assert type(row['metrics'][ACCEPTED]) is int and type(row['metrics'][DRAFT]) is int
    assert row['spec_decode']['nodes'] == [{'node': endpoint, 'accepted_tokens': 6861,
        'draft_tokens': 10134, 'acceptance_rate': 6861 / 10134, 'status': 'complete'}]
    assert endpoint in client.get('/runs/1').text
    assert upload(client, case).json()['runs'][0]['status'] == 'duplicate'


def test_endpoint_map_partial_counts(client):
    case = {'metrics': {RATE: .8}, 'spec_decode': {'status': 'complete', 'nodes': {
        'a': {'accepted': 8., 'draft': 10.}, 'b': {'accepted': 1.5, 'draft': 3.}}}}
    assert upload(client, case, False).status_code == 200
    row = client.get('/api/runs/1').json()['case_results'][0]
    assert row['spec_decode']['status'] == 'incomplete'
    assert RATE not in row['metrics']


def test_cluster_round_trip(client):
    case = {'metrics': {TOTAL: 12580.32, RATE: .8653, LENGTH: 2.4, 'other': 1},
            'spec_decode': {'source': 'prometheus_delta', 'scope': 'cluster',
                            'status': 'complete', 'expected_nodes': 3, 'nodes': [
                {'node': 'n1', 'accepted_tokens': 87200, 'draft_tokens': 100000},
                {'node': 'n2', 'accepted_tokens': 42800, 'draft_tokens': 50000},
                {'node': 'n3', 'accepted_tokens': 129600, 'draft_tokens': 150000}]}}
    report = upload(client, case).json()
    assert report['runs'][0]['status'] == 'would-import'
    assert 'other' in report['warnings'][0]
    assert client.get('/api/runs/1').status_code == 404
    assert upload(client, case, False).status_code == 200
    row = client.get('/api/runs/1').json()['case_results'][0]
    assert row['metrics'] == {TOTAL: 12580.32, RATE: 259600 / 300000, LENGTH: 2.4,
                              ACCEPTED: 259600, DRAFT: 300000}
    assert type(row['metrics'][DRAFT]) is int
    assert row['spec_decode']['nodes'][1]['acceptance_rate'] == .856
    page = client.get('/runs/1').text
    for value in ('12,580.32', '86.53%', '85.60%', '3/3', '300,000'):
        assert value in page
    with get_db() as conn:
        assert refresh_run_signatures(conn) == 0
    assert upload(client, case).json()['runs'][0]['status'] == 'duplicate'


@pytest.mark.parametrize('metrics', [{RATE: 92.86}, {RATE: -1}, {RATE: True}, {TOTAL: -2},
                                     {DRAFT: 1.5}, {ACCEPTED: 10, DRAFT: 9}, {'nested': {}}])
def test_invalid_metrics(client, metrics):
    for dry in (True, False):
        assert upload(client, {'metrics': metrics}, dry).status_code == 400


@pytest.mark.parametrize('status,label', [('incomplete', '采集不完整'), ('no_targets', '未配置'),
                                         ('no_drafts', '无投机数据'), ('complete', '采集不完整')])
def test_missing_cluster_rate(client, status, label):
    case = {'metrics': {RATE: .99, TOTAL: 200}, 'spec_decode': {
        'status': status, 'expected_nodes': 3, 'collected_nodes': 1}}
    assert upload(client, case, False).status_code == 200
    assert client.get('/api/runs/1').json()['case_results'][0]['metrics'] == {TOTAL: 200}
    assert label in client.get('/runs/1').text


def test_pk_weighted_mean(client):
    with get_db() as conn:
        model, suite, cases = make_catalog(conn, case_keys=['c1'])
        sid = make_scenario(conn, model, suite)
        for a, d, total in [(80, 100, 100), (10, 10, 200)]:
            _, cfg = make_run(conn, model, suite, cases, 'a', {'tp': 1}, 'lb',
                              [{RATE: a / d, ACCEPTED: a, DRAFT: d, TOTAL: total, ESTIMATE: .5}])
        _, other = make_run(conn, model, suite, cases, 'b', {'tp': 2}, 'lb',
                            [{RATE: .9286, TOTAL: 300, ESTIMATE: .4}])
        case = load_comparison(conn, sid)['suites'][0]['cases'][0]
        assert set(case['metric_keys']) == {RATE, TOTAL, ESTIMATE}
        assert ESTIMATE not in case['pairwise'][0]['metrics']
        cells = case['cells'][cfg['id']]
        assert cells[RATE]['same']['lb']['value'] == 90 / 110
        assert cells[TOTAL]['same']['lb']['value'] == 150
    page = client.get(f'/partials/scenarios/{sid}/pk_case', params={
        'case': cases[0]['id'], 'pk_a': cfg['id'], 'pk_b': other['id']}).text
    assert '81.82%' in page and '92.86%' in page and '+11.04 pp' in page
    assert '预估接受率' in page and '-10.00 pp' in page
