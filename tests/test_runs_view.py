from app.db import get_db
from conftest import make_catalog, make_run, make_scenario


def _seed(conn):
    model, suite, cases = make_catalog(conn, case_keys=("c1", "c2"))
    make_scenario(conn, model, suite, name="节点视角场景")
    c1 = cases[0]
    r1, _ = make_run(conn, model, suite, [c1], "cfg-a", {"v": 1}, "node-A",
                     [{"ttft_mean_s": 10.0, "out_tps": 5.0}],
                     started_at="2026-01-01T00:00:00Z")
    r2, _ = make_run(conn, model, suite, [c1], "cfg-b", {"v": 2}, "node-B",
                     [{"ttft_mean_s": 20.0, "out_tps": 10.0}],
                     started_at="2026-01-02T00:00:00Z")
    r3, _ = make_run(conn, model, suite, [c1], "cfg-b", {"v": 2}, "node-A",
                     [{"ttft_mean_s": 5.0, "out_tps": 3.0}], valid=False)
    return r1, r2, r3


def test_runs_page_groups_all_runs_by_node(client):
    with get_db() as conn:
        r1, r2, r3 = _seed(conn)
    html = client.get("/runs").text
    assert "运行结果（按节点）" in html
    assert "node-A" in html
    assert "node-B" in html
    assert f'value="{r1}"' in html
    assert f'value="{r2}"' in html
    assert f'value="{r3}"' in html
    assert "对比所选" in html


def test_runs_page_filters_by_node_then_paginates(client, monkeypatch):
    import app.web as web
    with get_db() as conn:
        model, suite, cases = make_catalog(conn, case_keys=("c1",))
        make_scenario(conn, model, suite)
        b_ids = [
            make_run(conn, model, suite, [cases[0]], f"cfg-b{i}", {"v": i},
                     "node-B", [{"ttft_mean_s": 10.0 + i}])[0]
            for i in range(3)
        ]
        a_id, _ = make_run(conn, model, suite, [cases[0]], "cfg-a", {"v": 9},
                           "node-A", [{"ttft_mean_s": 99.0}])
    monkeypatch.setattr(web, "RUNS_PAGE_SIZE", 2)
    first = client.get("/runs?node=node-B").text
    assert '节点 <span class="mono">node-B</span>' in first
    assert "共 3 条运行记录" in first
    assert "第 1/2 页" in first
    assert "node=node-B" in first
    assert f'value="{a_id}"' not in first
    assert f'value="{b_ids[2]}"' in first
    assert f'value="{b_ids[0]}"' not in first
    second = client.get(f"/runs?node=node-B&page=2").text
    assert "第 2/2 页" in second
    assert f'value="{b_ids[0]}"' in second
    assert f'value="{a_id}"' not in second
    assert client.get("/runs?node=nope").status_code == 404


def test_runs_page_config_options_follow_node(client):
    with get_db() as conn:
        _seed(conn)
    html = client.get("/runs?node=node-A").text
    assert 'value="cfg-a"' in html
    assert 'value="cfg-b"' in html


def test_group_page_keeps_filters_and_allows_group_compare(client):
    with get_db() as conn:
        r1, r2, _ = _seed(conn)
        conn.execute("UPDATE run SET execution_name = ? WHERE id = ?", ("group-a", r1))
        conn.execute("UPDATE run SET execution_name = ? WHERE id = ?", ("group-b", r2))
    html = client.get("/runs/groups?node=node-A&config=cfg-a").text
    assert html.count('data-group-pick') == 1
    assert 'value="node-A::group-a"' in html
    assert 'value="node-A::group-b"' not in html
    compare = client.get(
        "/runs/groups/compare?node=node-A&config=cfg-a&group=node-A%3A%3Agroup-a&group=node-A%3A%3Agroup-b"
    )
    assert compare.status_code == 404
    compare = client.get(
        "/runs/groups/compare?group=node-A%3A%3Agroup-a&group=node-B%3A%3Agroup-b"
    )
    assert compare.status_code == 200
    assert "归组对比" in compare.text


def test_group_page_expands_by_node(client):
    with get_db() as conn:
        _seed(conn)
        conn.execute("UPDATE run SET execution_name = ? WHERE id IN (1, 3)", ("group-a",))
        conn.execute("UPDATE run SET execution_name = ? WHERE id = 2", ("group-b",))
    html = client.get("/runs/groups").text
    assert html.count("class=\"node-block\"") == 2
    assert "node-A" in html
    assert "node-B" in html


def test_group_compare_shows_config_diff(client):
    with get_db() as conn:
        r1, r2, _ = _seed(conn)
        conn.execute("UPDATE run SET execution_name = ? WHERE id = ?", ("group-a", r1))
        conn.execute("UPDATE run SET execution_name = ? WHERE id = ?", ("group-b", r2))
    response = client.get(
        "/runs/groups/compare?group=node-A%3A%3Agroup-a&group=node-B%3A%3Agroup-b"
    )
    assert response.status_code == 200
    assert "配置差异" in response.text
    assert '<th class="mono">v</th>' in response.text
    html = client.get("/runs?node=node-B").text
    assert 'value="cfg-a"' not in html
    assert 'value="cfg-b"' in html


def test_run_compare_marks_better_metric(client):
    with get_db() as conn:
        r1, r2, _ = _seed(conn)
    html = client.get(f"/runs/compare?a={r1}&b={r2}").text
    assert "逐 case 指标对比" in html
    assert "TTFT 均值" in html
    assert "输出吞吐" in html
    assert "A 更优" in html


def test_run_compare_shows_config_diff(client):
    with get_db() as conn:
        r1, r2, _ = _seed(conn)
    html = client.get(f"/runs/compare?a={r1}&b={r2}").text
    assert "A/B 配置差异" in html
    assert "A · cfg-a" in html
    assert "B · cfg-b" in html
    assert '<th class="mono">v</th>' in html
    assert "B 更优" in html
    assert html.count("value-cell better") >= 2


def test_run_compare_rejects_same_or_missing_run(client):
    with get_db() as conn:
        r1, _, _ = _seed(conn)
    assert client.get(f"/runs/compare?a={r1}&b={r1}").status_code == 400
    assert client.get(f"/runs/compare?a={r1}&b=999999").status_code == 404


def test_runs_page_paginates(client, monkeypatch):
    import app.web as web
    with get_db() as conn:
        _seed(conn)
    monkeypatch.setattr(web, "RUNS_PAGE_SIZE", 2)
    first = client.get("/runs").text
    assert "第 1/2 页" in first
    assert "下一页" in first
    second = client.get("/runs?page=2").text
    assert "第 2/2 页" in second
    assert "上一页" in second
    assert "下一页" not in second


def test_run_compare_epsilon_ties_and_mismatched_params(client):
    import json
    from app.db import get_db
    with get_db() as conn:
        model, suite, cases = make_catalog(conn, case_keys=("c1",))
        make_scenario(conn, model, suite)
        r1, _ = make_run(conn, model, suite, [cases[0]], "cfg-a", {"v": 1}, "node-A",
                         [{"ttft_mean_s": 10.0}])
        r2, _ = make_run(conn, model, suite, [cases[0]], "cfg-b", {"v": 2}, "node-B",
                         [{"ttft_mean_s": 10.05}])

        model2, suite2, cases2 = make_catalog(conn, suite_key="s2", case_keys=("c1",))
        conn.execute("UPDATE test_case SET params = ? WHERE id = ?",
                     (json.dumps({"prompt": 4096}), cases2[0]["id"]))
        r3, _ = make_run(conn, model2, suite2, [cases2[0]], "cfg-c", {"v": 3}, "node-A",
                         [{"ttft_mean_s": 10.0}])
    cmp = client.get(f"/runs/compare?a={r1}&b={r2}").text
    assert "持平" in cmp
    assert "ε=0.01" in cmp
    html = client.get(f"/runs/compare?a={r1}&b={r3}").text
    assert "参数不一致" in html
    assert "个同 key 的 case 参数不一致" in html


def test_cached_comparison_normalizes_unknown_node_labels(conn):
    from app import cache
    from app.scoring import cached_comparison
    model, suite, cases = make_catalog(conn, case_keys=("c1",))
    sid = make_scenario(conn, model, suite)
    make_run(conn, model, suite, [cases[0]], "cfg-a", {"v": 1}, "node-A",
             [{"ttft_mean_s": 10.0}])
    cache.bump_generation()
    with_unknown = cached_comparison(conn, sid, node_labels=["not-a-node"])
    unfiltered = cached_comparison(conn, sid)
    assert with_unknown is unfiltered


def test_cache_evicts_beyond_max_entries(monkeypatch):
    from app import cache
    monkeypatch.setattr(cache, "_MAX_ENTRIES", 2)
    for i in range(3):
        cache.cache_set(("k", i), i)
    assert len(cache._cache) == 2


def test_node_filter_ranking_counts_only_contributing_runs(conn):
    from app.scoring import load_comparison
    model, suite, cases = make_catalog(conn, case_keys=("c1",))
    sid = make_scenario(conn, model, suite)
    c1 = cases[0]
    make_run(conn, model, suite, [c1], "cfg-a", {"v": 1}, "node-A",
             [{"ttft_mean_s": 10.0}])
    make_run(conn, model, suite, [c1], "cfg-a", {"v": 1}, "node-B",
             [{"ttft_mean_s": 20.0}])
    make_run(conn, model, suite, [c1], "cfg-b", {"v": 2}, "node-A",
             [{"ttft_mean_s": 30.0}])
    make_run(conn, model, suite, [c1], "cfg-b", {"v": 2}, "node-B",
             [{"ttft_mean_s": 40.0}])
    comp = load_comparison(conn, sid, node_labels=["node-A"])
    ranking = comp["suites"][0]["ranking"]
    assert ranking
    assert all(item["n_runs"] == 1 for item in ranking)


def _node_config_seed(conn):
    model, suite, cases = make_catalog(conn, case_keys=("c1", "c2"))
    s1 = make_scenario(conn, model, suite, name="场景一")
    s2 = make_scenario(conn, model, suite, name="场景二")
    c1 = cases[0]
    _, cfg_a = make_run(conn, model, suite, [c1], "cfg-a", {"v": 1}, "node-A",
                        [{"ttft_mean_s": 10.0, "out_tps": 5.0}], scenario_id=s1)
    _, cfg_b = make_run(conn, model, suite, [c1], "cfg-b", {"v": 2}, "node-A",
                        [{"ttft_mean_s": 20.0, "out_tps": 10.0}], scenario_id=s2)
    make_run(conn, model, suite, [c1], "cfg-a", {"v": 1}, "node-B",
             [{"ttft_mean_s": 5.0}], scenario_id=s1)
    return s1, s2, cfg_a["id"], cfg_b["id"]


def test_node_configs_lists_covered_configs(client):
    with get_db() as conn:
        s1, s2, cfg_a, cfg_b = _node_config_seed(conn)
    html = client.get("/runs/configs?node=node-A").text
    assert "节点覆盖配置" in html
    assert "场景一" in html and "场景二" in html
    assert "覆盖 2 个场景、2 个配置" in html
    assert f'data-config-pick value="{cfg_a}"' in html
    assert f'data-config-pick value="{cfg_b}"' in html
    html_b = client.get("/runs/configs?node=node-B").text
    assert f'data-config-pick value="{cfg_a}"' in html_b
    assert f'data-config-pick value="{cfg_b}"' not in html_b


def test_node_configs_sorted_by_latest_run(client):
    with get_db() as conn:
        model, suite, cases = make_catalog(conn, case_keys=("c1",))
        s1 = make_scenario(conn, model, suite)
        c1 = cases[0]
        make_run(conn, model, suite, [c1], "cfg-old", {"v": 1}, "node-A",
                 [{"ttft_mean_s": 10.0}], started_at="2026-01-01T00:00:00Z",
                 scenario_id=s1)
        make_run(conn, model, suite, [c1], "cfg-new", {"v": 2}, "node-A",
                 [{"ttft_mean_s": 20.0}], started_at="2026-03-01T00:00:00Z",
                 scenario_id=s1)
        make_run(conn, model, suite, [c1], "cfg-mid", {"v": 3}, "node-A",
                 [{"ttft_mean_s": 30.0}], started_at="2026-02-01T00:00:00Z",
                 scenario_id=s1)
    html = client.get("/runs/configs?node=node-A").text
    assert html.index("cfg-new") < html.index("cfg-mid") < html.index("cfg-old")


def test_node_config_compare_renders_config_winners(client):
    with get_db() as conn:
        s1, s2, cfg_a, cfg_b = _node_config_seed(conn)
    html = client.get(
        f"/runs/configs/compare?node=node-A&config={cfg_a}&config={cfg_b}").text
    assert "逐 case 配置对比" in html
    assert "TTFT 均值" in html
    assert "输出吞吐" in html
    assert "cfg-a" in html
    assert "cfg-b" in html
    assert '<span class="mono">C1</span> 更优 1' in html
    assert '<span class="mono">C2</span> 更优 1' in html
    assert '<span class="mono">C1</span> = cfg-a' in html
    assert '<span class="mono">C2</span> = cfg-b' in html
    assert "C1 · cfg-a" in html
    assert "C2 · cfg-b" in html
    assert '<div class="mono small">cfg-a</div>' not in html
    assert "case 过滤" in html
    assert f'id="node-config-compare-{cfg_a}-{cfg_b}"' in html
    assert 'data-case-key="1"' in html
    assert "ε=0.01" in html
    assert '<details class="config-diff" open>' in html
    assert '<th class="mono">v</th>' in html
    assert "部署信息对比" in html
    assert "+100.0% vs C1" in html
    assert '<div class="muted small">基准</div>' in html
    assert 'name="base"' in html
    assert '<span class="badge">基线</span>' in html


def test_node_config_compare_supports_baseline_selection(client):
    with get_db() as conn:
        s1, s2, cfg_a, cfg_b = _node_config_seed(conn)
    html = client.get(
        "/runs/configs/compare?node=node-A"
        f"&config={cfg_a}&config={cfg_b}&base={cfg_b}").text
    assert "-50.0% vs C2" in html
    assert '<div class="muted small">基准</div>' in html
    assert f'<option value="{cfg_b}" selected>C2 · cfg-b</option>' in html
    assert "-50.0% vs C1" not in html
    bad = client.get(
        "/runs/configs/compare?node=node-A"
        f"&config={cfg_a}&config={cfg_b}&base=999999")
    assert bad.status_code == 400
    assert "基线配置必须在所选配置中" in bad.json()["detail"]


def test_node_config_compare_validates_selection(client):
    with get_db() as conn:
        s1, s2, cfg_a, cfg_b = _node_config_seed(conn)
        model2, suite2, cases2 = make_catalog(
            conn, model_name="other/model", suite_key="s9", case_keys=("c1",))
        s3 = make_scenario(conn, model2, suite2, name="其他模型场景")
        _, cfg_x = make_run(conn, model2, suite2, [cases2[0]], "cfg-x", {"v": 9},
                            "node-A", [{"ttft_mean_s": 1.0}], scenario_id=s3)
    assert client.get("/runs/configs?node=nope").status_code == 404
    assert client.get(
        f"/runs/configs/compare?node=node-A&config={cfg_a}").status_code == 400
    legacy = client.get("/runs/scenarios?node=node-A", follow_redirects=False)
    assert legacy.status_code == 307
    assert "/runs/configs" in legacy.headers["location"]
    legacy_cmp = client.get(
        f"/runs/scenarios/compare?node=node-A&scenario={s1}&scenario={s2}",
        follow_redirects=False)
    assert legacy_cmp.status_code == 307
    resp = client.get(
        f"/runs/configs/compare?node=node-A&config={cfg_a}&config={cfg_x['id']}")
    assert resp.status_code == 400
    assert "同一模型" in resp.json()["detail"]
