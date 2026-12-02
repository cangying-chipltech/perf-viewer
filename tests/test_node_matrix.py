import math

import pytest

from app.db import get_db
from app.scoring import load_comparison
from app.web import build_node_matrix
from conftest import make_catalog, make_run, make_scenario


def m(ttft):
    return {"ttft_mean_s": ttft}


def _seed(conn):
    model, suite, cases = make_catalog(conn, case_keys=("c1", "c2"))
    sid = make_scenario(conn, model, suite)
    c1, c2 = cases
    # 配置 C 在 c2 上跨节点运行，为本 suite 提供节点倍率证据。
    make_run(conn, model, suite, [c2], "C", {"v": 3}, "n1", [m(10)])
    make_run(conn, model, suite, [c2], "C", {"v": 3}, "n2", [m(20)])
    # 配置 A/B 在 c1 的同一节点上对比。
    make_run(conn, model, suite, [c1], "A", {"v": 1}, "n1", [m(10)])
    make_run(conn, model, suite, [c1], "B", {"v": 2}, "n1", [m(20)])
    return sid, suite


def test_node_matrix_lists_shared_node_with_adjusted_values(conn):
    sid, suite = _seed(conn)
    comp = load_comparison(conn, sid)
    suite_out = comp["suites"][0]
    matrix = build_node_matrix(comp, suite_out)

    assert len(matrix) == 1
    nc = matrix[0]
    assert nc["case"]["case_key"] == "c1"
    assert len(nc["nodes"]) == 1
    node = nc["nodes"][0]
    assert node["node"] == "n1"
    assert {c["name"] for c in nc["configs"]} == {"A", "B"}

    metric = next(m for m in node["metrics"] if m["metric"] == "ttft_mean_s")
    assert metric["known"] is True

    offset = suite_out["node_effects"]["ttft_mean_s"]["offset"]["n1"]
    assert metric["factor"] == pytest.approx(math.exp(offset))
    by_name = {c["name"]: c["id"] for c in nc["configs"]}
    a = metric["cells"][by_name["A"]]
    b = metric["cells"][by_name["B"]]
    assert a["value"] == 10
    assert a["adjusted"] == pytest.approx(10 * math.exp(-offset))
    assert a["mark"] == "win"
    assert b["value"] == 20
    assert b["mark"] == "loss"


def test_node_matrix_skips_nodes_without_two_configs(conn):
    model, suite, cases = make_catalog(conn, case_keys=("c1",))
    sid = make_scenario(conn, model, suite)
    make_run(conn, model, suite, [cases[0]], "A", {"v": 1}, "n1", [m(10)])
    make_run(conn, model, suite, [cases[0]], "B", {"v": 2}, "n2", [m(20)])
    comp = load_comparison(conn, sid)
    assert build_node_matrix(comp, comp["suites"][0]) == []


def test_suite_page_renders_node_matrix_only_in_same_node_mode(client):
    with get_db() as conn:
        sid, suite = _seed(conn)
    url = f"/models/test/model/scenarios/{sid}/suites/{suite['id']}"
    html = client.get(url).text
    assert "同节点逐配置明细" in html
    assert "对比配置：" in html
    assert "n1" in html
    assert "校正后" in html
    adjusted_html = client.get(url + "?mode=adjusted").text
    assert "同节点逐配置明细" not in adjusted_html
    compare_html = client.get(f"/models/test/model/scenarios/{sid}/compare").text
    assert f"/scenarios/{sid}/suites/{suite['id']}" in compare_html