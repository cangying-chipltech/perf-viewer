"""归一化 schema：metric_def 种子 + NormalizedRun 数据结构。"""

from dataclasses import dataclass, field
from typing import Any, Optional

RATE = "spec_decode_acceptance_rate"
ESTIMATE = "spec_decode_acceptance_rate_estimated"
RATES = (RATE, ESTIMATE)
TOTAL = "total_tokens_per_second"
ACCEPTED = "spec_decode_accepted_tokens"
DRAFT = "spec_decode_draft_tokens"
LENGTH = "spec_decode_acceptance_length"
COUNTS = (ACCEPTED, DRAFT)

METRIC_SEED = [
    ("e2e_mean_s", "E2E 均值", "s", "lower"),
    ("e2e_p99_s", "E2E P99", "s", "lower"),
    ("ttft_mean_s", "TTFT 均值", "s", "lower"),
    ("ttft_p99_s", "TTFT P99", "s", "lower"),
    ("tpot_mean_ms", "TPOT 均值", "ms", "lower"),
    ("tpot_p99_ms", "TPOT P99", "ms", "lower"),
    ("itl_mean_ms", "ITL 均值", "ms", "lower"),
    ("itl_p99_ms", "ITL P99", "ms", "lower"),
    ("out_tps", "输出吞吐", "tok/s", "higher"),
    (TOTAL, "总吞吐", "tok/s", "higher"),
    (RATE, "实际接受率", "%", "higher"),
    (ESTIMATE, "预估接受率", "%", "stat"),
    (LENGTH, "平均接受长度", "tokens", "higher"),
    (ACCEPTED, "接受 Token 数", "tokens", "stat"),
    (DRAFT, "草稿 Token 数", "tokens", "stat"),
    ("cache_hit_rate", "前缀缓存命中率", "ratio", "higher"),
]

METRIC_KEYS = [m[0] for m in METRIC_SEED]

KIND_BY_SUFFIX = {
    ".md": "md", ".png": "png", ".jpg": "png", ".jpeg": "png", ".gif": "png", ".svg": "png",
    ".csv": "csv", ".tsv": "csv", ".log": "log", ".txt": "log", ".prom": "log", ".json": "json",
}


def kind_of_suffix(suffix: str) -> str:
    return KIND_BY_SUFFIX.get(suffix.lower(), "log")


@dataclass
class NormalizedCase:
    case_key: str
    metrics: dict[str, Optional[float]] = field(default_factory=dict)
    n_measured: Optional[int] = None
    err_count: Optional[int] = None
    in_tok: Optional[int] = None
    out_tok: Optional[int] = None
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    repro_cmd: Optional[str] = None
    console_log: Optional[str] = None
    stdout_log: Optional[str] = None
    stderr_log: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class NormalizedArtifact:
    kind: str
    path: str
    title: str = ""


@dataclass
class NormalizedRun:
    model_name: str = ""
    model_aliases: list[str] = field(default_factory=list)
    config_name: str = ""
    config_params: dict[str, Any] = field(default_factory=dict)
    node_label: str = ""
    suite_key: str = ""
    backend: str = ""
    cases: list[NormalizedCase] = field(default_factory=list)
    valid: bool = True
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    worker_label: Optional[str] = None
    repro_cmd: Optional[str] = None
    artifacts: list[NormalizedArtifact] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def clean_metrics(self) -> None:
        for case in self.cases:
            unknown = sorted(case.metrics.keys() - set(METRIC_KEYS))
            if unknown:
                self.warnings.append(f"{case.case_key}: 忽略未注册指标 {', '.join(unknown)}")
            case.metrics = {
                k: (v if v is None or k in COUNTS else float(v))
                for k, v in case.metrics.items()
                if k in METRIC_KEYS
            }


def rate_mean(rows):
    measured = [r for r in rows if r.get(RATE) is not None]
    if not measured:
        return None
    if all(r.get(DRAFT) and r.get(ACCEPTED) is not None for r in measured):
        return sum(r[ACCEPTED] for r in measured) / sum(r[DRAFT] for r in measured)
    return sum(r[RATE] for r in measured) / len(measured)


def empty_metrics() -> dict[str, Optional[float]]:
    # Optional estimates must not change the signatures of older adapter outputs.
    return {k: None for k in METRIC_KEYS if k != ESTIMATE}
