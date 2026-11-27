import json
from pathlib import Path

from app.import_config import (
    _auto_config_name,
    _case_groups,
    _copy_client_log,
    _default_worker,
    _image_from_docker,
    _log_times,
    _merge_parts,
    _parse_deploy_dir,
    _parse_serve_params,
    _read_client_command,
    _resolve_times,
    _vllm_bench_times,
)

SERVE = (
    "nohup vllm serve /data/models/GLM-5.3-MTP-Mix --served-model-name cltech/glm53 "
    "--host 0.0.0.0 --port 8000 -tp 8 -dcp 8 --enable-prefix-caching "
    "--max-model-len 1048576 --block-size 256 --max-num-seqs 4 "
    "--max-num-batched-tokens 4096 --moe-ep-size 2 "
    '--speculative-config \'{"num_speculative_tokens":5,"method":"deepseek_mtp"}\' &'
)
DOCKER = (
    "docker run -itd --name workflow_vllm_glm53_stage --net=host "
    "--shm-size 256G -v /data:/data "
    "hangzhou-office-harbor.infraai.top/qingting/vllm_glm:20261111_base1102"
)


def test_parse_serve_params():
    params = _parse_serve_params(SERVE)
    assert params["tensor_parallel_size"] == 8
    assert params["decode_context_parallel_size"] == 8
    assert params["block_size"] == 256
    assert params["max_num_seqs"] == 4
    assert params["max_num_batched_tokens"] == 4096
    assert params["moe_ep_size"] == 2
    assert params["num_speculative_tokens"] == 5
    assert params["speculative_method"] == "deepseek_mtp"
    assert params["enable_prefix_caching"] is True
    assert "host" not in params and "port" not in params


def test_image_and_config_name():
    params = _parse_serve_params(SERVE)
    assert _image_from_docker(DOCKER) == "hangzhou-office-harbor.infraai.top/qingting/vllm_glm:20261111_base1102"
    assert _auto_config_name("cltech/glm53", DOCKER, params, "evalscope") == "glm53-tp8-dcp8-mtp5-stage"


def test_parse_deploy_dir(tmp_path):
    commands = tmp_path / "commands"
    commands.mkdir()
    (tmp_path / "env.sh").write_text("export VLLM_USE_V2_MODEL_RUNNER=1\n", encoding="utf-8")
    (commands / "01-docker.sh").write_text(DOCKER + "\n", encoding="utf-8")
    (commands / "02-vllm.sh").write_text(SERVE + "\n", encoding="utf-8")
    (commands / "03-ray.sh").write_text(
        "docker exec x ray start --head --port=6379\n", encoding="utf-8"
    )
    deploy = _parse_deploy_dir(tmp_path)
    assert deploy["docker_cmd"] == DOCKER
    assert "vllm serve" in deploy["serve_cmd"]
    assert deploy["env"]["VLLM_USE_V2_MODEL_RUNNER"] == "1"
    assert deploy["extra_cmds"][0]["title"] == "Ray head"


def test_case_groups_skip_warmup(tmp_path):
    (tmp_path / "case1").mkdir()
    (tmp_path / "case1" / "benchmark_summary.json").write_text("{}", encoding="utf-8")
    (tmp_path / "warmup").mkdir()
    (tmp_path / "warmup" / "benchmark_summary.json").write_text("{}", encoding="utf-8")
    groups = _case_groups({"tool": "evalscope"}, tmp_path)
    assert [g["case_key"] for g in groups] == ["case1"]


def _part(root: Path, case_key: str, started: str, ended: str) -> dict:
    part = root / case_key
    part.mkdir(parents=True)
    normalized = {
        "model": {"name": "cltech/glm53"},
        "config": {"name": "glm53-tp8", "params": {}},
        "suite_key": "evalscope",
        "node_label": "192.168.80.10",
        "backend": "generic-json",
        "valid": True,
        "started_at": started,
        "ended_at": ended,
        "cases": [{"case_key": case_key, "metrics": {"out_tps": 1.0}}],
    }
    manifest = {
        "model": {"name": "cltech/glm53"},
        "config": {"name": "glm53-tp8", "params": {}},
        "suite_key": "evalscope",
        "backend": "generic-json",
        "node": "192.168.80.10",
    }
    (part / "normalized.json").write_text(json.dumps(normalized), encoding="utf-8")
    (part / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    raw = part / "raw-results"
    raw.mkdir()
    (raw / "benchmark_summary.json").write_text("{}", encoding="utf-8")
    return {"case_key": case_key, "input": f"/raw/{case_key}", "out": str(part)}


def test_merge_parts(tmp_path):
    parts = [
        _part(tmp_path / "parts", "case1", "2026-11-26T10:00:00+08:00", "2026-11-26T10:05:00+08:00"),
        _part(tmp_path / "parts", "case2", "2026-11-26T10:06:00+08:00", "2026-11-26T10:10:00+08:00"),
    ]
    warmup = tmp_path / "warmup.json"
    warmup.write_text("{}", encoding="utf-8")
    parts[0]["warmup"] = str(warmup)
    parts[0]["warmup_command"] = "evalscope perf --warmup-num 1"
    out = tmp_path / "out"
    manifest, normalized = _merge_parts(parts, out, {}, "evalscope")
    assert [c["case_key"] for c in normalized["cases"]] == ["case1", "case2"]
    assert normalized["started_at"] == "2026-11-26T10:00:00+08:00"
    assert normalized["ended_at"] == "2026-11-26T10:10:00+08:00"
    assert (out / "raw-results" / "case1" / "benchmark_summary.json").is_file()
    assert (out / "raw-results" / "case2" / "benchmark_summary.json").is_file()
    assert normalized["cases"][0]["warmup_log"] == "case-logs/case1/warmup.json"
    assert manifest["config"]["deploy"]["extra_cmds"][0]["title"] == "case1 · warmup"

def test_copy_client_log(tmp_path):
    result = tmp_path / "result" / "case1" / "nested"
    result.mkdir(parents=True)
    (result / "benchmark_summary.json").write_text("{}", encoding="utf-8")
    (result / "benchmark.log").write_text("client log", encoding="utf-8")
    (result / "benchmark_data.db").write_bytes(b"binary")
    part = tmp_path / "part"
    _copy_client_log(
        part,
        str(result / "benchmark_summary.json"),
        tmp_path / "result",
        "case1",
    )
    copied = part / "raw-results" / "benchmark.log"
    assert copied.read_text(encoding="utf-8") == "client log"
    assert not (part / "raw-results" / "benchmark_data.db").exists()

def test_log_times_and_worker(tmp_path):
    log = tmp_path / "benchmark.log"
    log.write_text(
        "2026-11-26 06:02:42 - evalscope - INFO: start\n"
        "noise\n"
        "2026-11-26 06:05:34 - evalscope - INFO: end\n",
        encoding="utf-8",
    )
    started, ended = _log_times(log, "+00:00")
    assert started == "2026-11-26T06:02:42+00:00"
    assert ended == "2026-11-26T06:05:34+00:00"
    assert _default_worker({}, DOCKER, "192.168.80.10") == "192.168.80.10"
    assert _default_worker({"worker_label": "w1"}, DOCKER, "n1") == "w1"


def test_client_command_dir(tmp_path):
    command_dir = tmp_path / "client-commands"
    command_dir.mkdir()
    (command_dir / "case1.sh").write_text(
        "evalscope perf --model cltech/glm53 --parallel 2\n", encoding="utf-8"
    )
    assert _read_client_command(command_dir, "case1") == (
        "evalscope perf --model cltech/glm53 --parallel 2"
    )
    assert _read_client_command(command_dir, "missing") == ""


def test_vllm_bench_times_from_result_and_stdout(tmp_path):
    case = tmp_path / "case1"
    case.mkdir()
    result = case / "result.json"
    result.write_text(json.dumps({"date": "20261126-015727", "duration": 262.1}), encoding="utf-8")
    (case / "stdout.log").write_text("INFO 11-26 01:52:33 [x] start\n", encoding="utf-8")

    start, end = _vllm_bench_times(str(result), "-08:00")
    assert start == "2026-11-26T09:52:33+00:00"
    assert end == "2026-11-26T09:57:27+00:00"

    assert _resolve_times({}, str(result), None, "case1", {}, {}, "-08:00") == (start, end)
    explicit = {"started_at": "A", "ended_at": "B"}
    assert _resolve_times(explicit, str(result), None, "case1", {}, {}, "-08:00") == ("A", "B")


def test_vllm_bench_times_duration_fallback(tmp_path):
    case = tmp_path / "case1"
    case.mkdir()
    result = case / "result.json"
    result.write_text(json.dumps({"date": "20261126-015727", "duration": 100}), encoding="utf-8")

    start, end = _vllm_bench_times(str(result), "-08:00")
    assert end == "2026-11-26T09:57:27+00:00"
    assert start == "2026-11-26T09:55:47+00:00"


def test_copy_client_log_falls_back_to_stdout_stderr(tmp_path):
    result = tmp_path / "result" / "case1"
    result.mkdir(parents=True)
    (result / "result.json").write_text("{}", encoding="utf-8")
    (result / "stdout.log").write_text("out", encoding="utf-8")
    (result / "stderr.log").write_text("err", encoding="utf-8")
    part = tmp_path / "part"
    _copy_client_log(part, str(result / "result.json"), tmp_path / "result", "case1")
    assert (part / "raw-results" / "stdout.log").read_text(encoding="utf-8") == "out"
    assert (part / "raw-results" / "stderr.log").read_text(encoding="utf-8") == "err"
    assert not (part / "raw-results" / "benchmark.log").exists()


def test_copy_client_log_declared_skips_stdout_fallback(tmp_path):
    result = tmp_path / "result" / "case1"
    result.mkdir(parents=True)
    (result / "result.json").write_text("{}", encoding="utf-8")
    (result / "stdout.log").write_text("out", encoding="utf-8")
    part = tmp_path / "part"
    _copy_client_log(part, str(result / "result.json"), tmp_path / "result", "case1", True)
    assert not (part / "raw-results").exists()


def test_copy_client_log_keeps_benchmark_log_when_declared(tmp_path):
    result = tmp_path / "result" / "case1"
    result.mkdir(parents=True)
    (result / "result.json").write_text("{}", encoding="utf-8")
    (result / "benchmark.log").write_text("bench", encoding="utf-8")
    part = tmp_path / "part"
    _copy_client_log(part, str(result / "result.json"), tmp_path / "result", "case1", True)
    assert (part / "raw-results" / "benchmark.log").read_text(encoding="utf-8") == "bench"


def test_read_client_command_includes_warmup(tmp_path):
    cmds = tmp_path / "cmds"
    cmds.mkdir()
    (cmds / "case1.sh").write_text("main --number 4\n", encoding="utf-8")
    (cmds / "case1.warmup.sh").write_text("main --number 1\n", encoding="utf-8")
    cmd = _read_client_command(cmds, "case1")
    assert cmd.startswith("# warmup")
    assert cmd.index("--number 1") < cmd.index("--number 4")
    assert "# measured" in cmd


def test_read_client_command_uses_config_warmup(tmp_path):
    cmds = tmp_path / "cmds"
    cmds.mkdir()
    (cmds / "case1.sh").write_text("main\n", encoding="utf-8")
    cmd = _read_client_command(cmds, "case1", "warm --number 1")
    assert "# warmup" in cmd
    assert cmd.index("warm --number 1") < cmd.index("main")


def test_read_client_command_without_warmup(tmp_path):
    cmds = tmp_path / "cmds"
    cmds.mkdir()
    (cmds / "case1.sh").write_text("main\n", encoding="utf-8")
    assert _read_client_command(cmds, "case1") == "main"
