"""T25 因子库同簇审查（计划_评价口径可配置化_v2.md §8 / §9 T25）。

一句话：**只读默认，apply 只打标签，绝不删除因子。**

为什么需要它：因子库里同一族的镜像（ρ≈-1）和不同窗口的变体（ρ≈+1）会被当成不同因子
反复研究、反复评估，看起来"库很丰富"，实际是同簇证据。本工具把这种重复**显式标注**出来，
让人来决定留哪个 —— 工具自己不做任何删除。

口径：
1. GET /api/v1/factors 拿全量因子；
2. POST /api/v1/factor-correlation（后端上限 10 个/次，见 CorrelationRequest）算两两 IC 秩相关；
   用 `label=<factor id>` 传标签，返回的 labels 就是 id，映射不靠表达式；
3. |ρ| >= threshold 归簇；**同族不同窗口**（表达式抹掉数字后签名相同）也归同簇 —— 计划 §8；
4. 每簇保留者：`LS > 0` 方向优先，其次子区间同号率高者，再次 |LS| 大者，最后按 id 定序；
5. 其余成员打 tags：`mirror_of:<保留者 id>` / `variant_of:<保留者表达式>` / `cluster_of:<保留者 id>`；
   既有 tags 原样保留，本工具自己的前缀标签整体重写（重复跑不会越长越多）；
6. 产出 `reports/因子库同簇审查_<date>.md`：簇表、保留者、标签清单、未归簇因子。

跑法：
    .venv/Scripts/python.exe scripts/ops/factor_library_dedupe.py                 # 默认 dry-run
    .venv/Scripts/python.exe scripts/ops/factor_library_dedupe.py --apply-tags
    .venv/Scripts/python.exe scripts/ops/factor_library_dedupe.py --threshold 0.9 \
        --report reports/因子库同簇审查_manual.md --base-url http://127.0.0.1:8003

只读边界：dry-run 一次 PATCH 都不发；apply 模式的 PATCH body 只有 {"tags": [...]}；
任何模式都不发 DELETE（CLI 也不接受 --delete）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

DEFAULT_BASE = "http://127.0.0.1:8003"
DEFAULT_THRESHOLD = 0.85
DEFAULT_UNIVERSE = "hs300"
DEFAULT_START_DATE = "2023-01-01"
DEFAULT_END_DATE = "2025-12-31"
#: 后端 CorrelationRequest 的硬约束：min_length=2, max_length=10
MAX_CORRELATION_FACTORS = 10

TAG_MIRROR = "mirror_of"
TAG_VARIANT = "variant_of"
TAG_CLUSTER = "cluster_of"
DEDUPE_TAG_PREFIXES = (f"{TAG_MIRROR}:", f"{TAG_VARIANT}:", f"{TAG_CLUSTER}:")

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 子区间同号率的取数顺序：先找真实的子区间一致性，最后才拿 IC 胜率当代理。
SIGN_RATE_PATHS: tuple[tuple[str, ...], ...] = (
    ("backtest_summary", "anti_overfit", "ic_stability", "consistency"),
    ("backtest_summary", "anti_overfit", "regime_stability", "consistency"),
    ("backtest_summary", "anti_overfit", "subsample_stability", "consistency"),
    ("backtest_summary", "walk_forward", "consistency"),
    ("backtest_summary", "rolling_validation", "consistency"),
    ("params", "anti_overfit", "ic_stability", "consistency"),
    ("backtest_summary", "ic_sign_consistency"),
    ("backtest_summary", "sign_consistency"),
    ("metrics", "ic_sign_consistency"),
    ("backtest_summary", "ic_win_rate"),
)


class ApiError(RuntimeError):
    """API 不可用（4xx/5xx、超时、非 JSON）。调用方必须降级，不能崩。"""


Transport = Callable[[str, str, "dict | None"], object]


def _urllib_transport(timeout: float) -> Transport:
    def call(method: str, url: str, payload: dict | None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise ApiError(f"{method} {url} → {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(f"{method} {url} 不可达: {exc}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(f"{url} 不是 JSON: {raw[:200]}") from exc

    return call


class ApiClient:
    """因子库/相关性接口的最小客户端；transport 可注入（单测用假 API）。"""

    def __init__(self, base_url: str = DEFAULT_BASE, *, transport: Transport | None = None,
                 timeout: float = 120.0) -> None:
        self.base_url = str(base_url).rstrip("/")
        self._transport = transport or _urllib_transport(timeout)

    def _call(self, method: str, path: str, payload: dict | None = None):
        url = f"{self.base_url}{path}"
        try:
            return self._transport(method, url, payload)
        except ApiError:
            raise
        except Exception as exc:  # 任何意外都降级成 ApiError，让上层能出「降级」报告
            raise ApiError(f"{method} {url} 失败: {exc}") from exc

    def list_factors(self) -> list[dict]:
        payload = self._call("GET", "/api/v1/factors")
        if not isinstance(payload, dict) or not isinstance(payload.get("factors"), list):
            raise ApiError("因子库列表缺少 factors 字段")
        return [f for f in payload["factors"] if isinstance(f, dict) and f.get("id")]

    def correlation(self, factors: list[dict], universe: str, start_date: str, end_date: str) -> dict:
        items = [{"expression": str(f["expression"]), "weight": 1.0, "label": str(f["id"])} for f in factors]
        body = {"factors": items, "universe": universe, "start_date": start_date, "end_date": end_date}
        payload = self._call("POST", "/api/v1/factor-correlation", body)
        if not isinstance(payload, dict):
            raise ApiError("factor-correlation 返回不是对象")
        return payload

    def patch_tags(self, factor_id: str, tags: list[str]) -> dict:
        """只 PATCH tags —— name/note/category 等字段一律不发，后端按「未提供即不改」处理。"""
        payload = self._call("PATCH", f"/api/v1/factors/{factor_id}", {"tags": list(tags)})
        if not isinstance(payload, dict):
            raise ApiError(f"PATCH 因子 {factor_id} 返回不是对象")
        return payload


# ---------------------------------------------------------------------- 表达式同族


def family_signature(expression: str) -> str:
    """把表达式里的数字（窗口、系数）抹平成 #，得到「同族」签名。

    rank(ts_mean(close, 60)) 与 rank(ts_mean(close,5)) → 同一个签名（同族不同窗口）；
    rank(ts_mean(close,60)) 与 rank(ts_stddev(close,60)) → 不同签名（不同族）。
    """
    normalized = re.sub(r"\s+", "", str(expression or "").lower())
    return re.sub(r"\d+(?:\.\d+)?", "#", normalized)


def same_family(a: dict, b: dict) -> bool:
    if a.get("id") == b.get("id"):
        return False
    expr_a = str(a.get("expression") or "")
    expr_b = str(b.get("expression") or "")
    if expr_a == expr_b:
        return False
    sig = family_signature(expr_a)
    return bool(sig) and sig == family_signature(expr_b)


def tag_of_kind(tags: list[str], kind: str) -> str | None:
    """从 tags 里取出本工具某类标签（mirror_of/variant_of/cluster_of）。"""
    prefix = f"{kind}:"
    for tag in tags:
        if str(tag).startswith(prefix):
            return str(tag)
    return None


def merge_tags(existing: list, additions: list[str]) -> list[str]:
    """保留用户的既有标签，只重写本工具自己的前缀标签（重复跑幂等，不会堆积）。"""
    kept: list[str] = []
    for tag in existing or []:
        text = str(tag)
        if text.startswith(DEDUPE_TAG_PREFIXES) or text in kept:
            continue
        kept.append(text)
    for tag in additions:
        if tag not in kept:
            kept.append(tag)
    return kept


# ---------------------------------------------------------------------- 指标读取


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _dig(obj, path: tuple[str, ...]):
    cursor = obj
    for key in path:
        if not isinstance(cursor, dict):
            return None
        cursor = cursor.get(key)
    return cursor


def ls_sharpe(factor: dict) -> float | None:
    summary = factor.get("backtest_summary") if isinstance(factor.get("backtest_summary"), dict) else {}
    metrics = factor.get("metrics") if isinstance(factor.get("metrics"), dict) else {}
    for source in (summary, metrics):
        for key in ("long_short_sharpe", "ls_sharpe"):
            value = _num(source.get(key))
            if value is not None:
                return value
    return None


def sub_period_sign_rate(factor: dict) -> tuple[float | None, str]:
    """子区间同号率：优先取真实的子区间/分年度一致性，取不到才用 IC 胜率当代理。"""
    for path in SIGN_RATE_PATHS:
        value = _num(_dig(factor, path))
        if value is None:
            continue
        if not 0.0 <= value <= 1.0:  # 有的字段是百分制，换算一次
            if 0.0 <= value <= 100.0:
                value = value / 100.0
            else:
                continue
        return value, ".".join(path)
    return None, "无证据"


@dataclass(frozen=True)
class FactorScore:
    factor_id: str
    ls_value: float | None
    ls_positive: bool
    sign_rate: float | None
    sign_source: str

    @property
    def sort_key(self) -> tuple:
        """先 LS>0 方向，再子区间同号率，再 |LS| 强度，最后 id —— 完全确定。"""
        rate = self.sign_rate if self.sign_rate is not None else -1.0
        return (0 if self.ls_positive else 1, -rate, -abs(self.ls_value or 0.0), self.factor_id)


def score_factor(factor: dict) -> FactorScore:
    factor_id = str(factor["id"])
    value = ls_sharpe(factor)
    rate, source = sub_period_sign_rate(factor)
    return FactorScore(factor_id, value, bool(value is not None and value > 0), rate, source)


# ---------------------------------------------------------------------- 相关性取数


def correlation_batches(factors: list[dict], max_factors: int = MAX_CORRELATION_FACTORS) -> list[list[dict]]:
    """把两两相关切成后端能收的批次（每批 2..max_factors），并保证每一对被覆盖。

    对每个 i 都把 (i, j>i) 分批带上：N <= max_factors 时恰好一批（一次请求拿满矩阵）。
    """
    if max_factors < 2:
        raise ValueError("max_factors 至少为 2")
    pairs_per_call = max_factors - 1
    batches: list[list[dict]] = []
    for index, anchor in enumerate(factors):
        partners = factors[index + 1:]
        for offset in range(0, len(partners), pairs_per_call):
            chunk = partners[offset:offset + pairs_per_call]
            if chunk:
                batches.append([anchor, *chunk])
    return batches


def correlation_pairs(result: dict, ids: list[str]) -> dict[tuple[str, str], float]:
    """把 {"labels": [...], "matrix": [[...]]} 摊平成 {(小 id, 大 id): ρ}。

    labels 是我们请求时传的 factor id；万一后端换了 label，退回按请求顺序的位置映射。
    """
    matrix = result.get("matrix")
    if not isinstance(matrix, list):
        raise ApiError("factor-correlation 缺少 matrix")
    labels = result.get("labels")
    if isinstance(labels, list) and len(labels) == len(ids):
        position = {str(label): i for i, label in enumerate(labels)}
    else:
        position = {factor_id: i for i, factor_id in enumerate(ids)}
    known = [factor_id for factor_id in ids if factor_id in position]
    pairs: dict[tuple[str, str], float] = {}
    for i, a in enumerate(known):
        row = matrix[position[a]] if position[a] < len(matrix) else None
        if not isinstance(row, list):
            continue
        for b in known[i + 1:]:
            column = position[b]
            if column >= len(row):
                continue
            value = _num(row[column])
            if value is None:
                continue
            pairs[(a, b) if a <= b else (b, a)] = value
    return pairs


def collect_correlations(client: ApiClient, factors: list[dict], window: dict) -> tuple[dict, list[dict]]:
    """全量两两相关；单个批次失败不中止 —— 失败的对被记进 degraded，不参与归簇。"""
    pairs: dict[tuple[str, str], float] = {}
    degraded: list[dict] = []
    if len(factors) < 2:
        return pairs, degraded
    for batch in correlation_batches(factors):
        ids = [str(f["id"]) for f in batch]
        try:
            result = client.correlation(batch, window["universe"], window["start_date"], window["end_date"])
            found = correlation_pairs(result, ids)
        except ApiError as exc:
            degraded.append({"ids": ids, "error": str(exc), "window": dict(window)})
            continue
        if len(found) < len(ids) * (len(ids) - 1) // 2:
            degraded.append({"ids": ids, "error": "相关性矩阵不完整", "window": dict(window)})
        pairs.update(found)
    return pairs, degraded


# ---------------------------------------------------------------------- 归簇与选保留者


def build_edges(factors: list[dict], pairs: dict[tuple[str, str], float],
                threshold: float) -> list[tuple[str, str, str, float | None]]:
    """归簇的两种边：|ρ| >= threshold（相关边，ρ<0 即镜像），以及同族不同窗口（族边）。"""
    edges: list[tuple[str, str, str, float | None]] = []
    ordered = sorted(str(f["id"]) for f in factors)
    by_id = {str(f["id"]): f for f in factors}
    for (a, b), rho in sorted(pairs.items()):
        if abs(rho) >= threshold:
            edges.append((a, b, "mirror" if rho < 0 else "correlation", rho))
    for i, a_id in enumerate(ordered):
        for b_id in ordered[i + 1:]:
            if same_family(by_id[a_id], by_id[b_id]):
                edges.append((a_id, b_id, "family", pairs.get((a_id, b_id))))
    return edges


def build_clusters(ids: list[str], edges: list[tuple[str, str, str, float | None]]) -> list[list[str]]:
    parent = {i: i for i in ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, _kind, _rho in edges:
        if a not in parent or b not in parent:
            continue
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            parent[max(root_a, root_b)] = min(root_a, root_b)

    groups: dict[str, list[str]] = defaultdict(list)
    for factor_id in ids:
        groups[find(factor_id)].append(factor_id)
    clusters = sorted((sorted(members) for members in groups.values() if len(members) > 1),
                      key=lambda members: members[0])
    return clusters


def choose_keeper(members: list[str], by_id: dict[str, dict]) -> FactorScore:
    scores = [score_factor(by_id[member]) for member in members]
    return min(scores, key=lambda score: score.sort_key)


@dataclass
class TagAction:
    factor_id: str
    kind: str
    new_tags: list[str]
    reason: str
    expression: str = ""
    keeper_id: str = ""


def plan_cluster_tags(cluster: list[str], keeper_id: str, by_id: dict[str, dict],
                     pairs: dict[tuple[str, str], float], threshold: float) -> list[TagAction]:
    """给同簇的非保留者定标签：镜像 → mirror_of:id；同族不同窗口 → variant_of:表达式；其余 → cluster_of:id。"""
    keeper = by_id[keeper_id]
    actions: list[TagAction] = []
    for member_id in sorted(m for m in cluster if m != keeper_id):
        member = by_id[member_id]
        rho = pairs.get((keeper_id, member_id) if keeper_id <= member_id else (member_id, keeper_id))
        if rho is not None and rho <= -threshold:
            tag = f"{TAG_MIRROR}:{keeper_id}"
            actions.append(TagAction(member_id, TAG_MIRROR, [tag], f"ρ={rho:.4f} ≤ -{threshold}",
                                    str(member.get("expression") or ""), keeper_id))
            continue
        if same_family(keeper, member):
            tag = f"{TAG_VARIANT}:{_tag_value(str(keeper.get('expression') or ''))}"
            actions.append(TagAction(member_id, TAG_VARIANT, [tag],
                                    "同族不同窗口（表达式签名相同）" if rho is None
                                    else f"同族不同窗口，ρ={rho:.4f}",
                                    str(member.get("expression") or ""), keeper_id))
            continue
        tag = f"{TAG_CLUSTER}:{keeper_id}"
        reason = f"|ρ|={abs(rho):.4f} ≥ {threshold}" if rho is not None else "同簇（族边可达，无直接相关值）"
        actions.append(TagAction(member_id, TAG_CLUSTER, [tag], reason,
                                str(member.get("expression") or ""), keeper_id))
    return actions


def _tag_value(expression: str) -> str:
    """标签必须是单个 token：把表达式里的空白压成一个空格再放进 variant_of:。"""
    return " ".join(str(expression or "").split())


@dataclass
class Analysis:
    factors: list[dict] = field(default_factory=list)
    clusters: list[list[str]] = field(default_factory=list)
    keepers: list[FactorScore] = field(default_factory=list)
    actions: list[TagAction] = field(default_factory=list)
    unclustered: list[str] = field(default_factory=list)
    pairs: dict[tuple[str, str], float] = field(default_factory=dict)
    degraded: list[dict] = field(default_factory=list)
    edges: list[tuple[str, str, str, "float | None"]] = field(default_factory=list)

    @property
    def by_id(self) -> dict[str, dict]:
        return {str(f["id"]): f for f in self.factors}


def analyze(factors: list[dict], pairs: dict[tuple[str, str], float],
           degraded: list[dict], threshold: float) -> Analysis:
    ids = sorted(str(f["id"]) for f in factors)
    by_id = {str(f["id"]): f for f in factors}
    edges = build_edges(factors, pairs, threshold)
    clusters = build_clusters(ids, edges)
    analysis = Analysis(factors=list(factors), clusters=clusters, pairs=dict(pairs),
                       degraded=list(degraded), edges=edges)
    clustered: set[str] = set()
    for cluster in clusters:
        keeper = choose_keeper(cluster, by_id)
        analysis.keepers.append(keeper)
        analysis.actions.extend(plan_cluster_tags(cluster, keeper.factor_id, by_id, pairs, threshold))
        clustered.update(cluster)
    analysis.unclustered = [factor_id for factor_id in ids if factor_id not in clustered]
    analysis.actions.sort(key=lambda action: action.factor_id)
    return analysis


# ---------------------------------------------------------------------- 配置与窗口


@dataclass
class Config:
    base_url: str = DEFAULT_BASE
    apply_tags: bool = False
    threshold: float = DEFAULT_THRESHOLD
    report_path: str | None = None
    universe: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    today: dt.date | None = None
    timeout: float = 120.0


def default_report_path(today: dt.date | None = None) -> str:
    date_text = (today or dt.date.today()).isoformat()
    return str(REPO_ROOT / "reports" / f"因子库同簇审查_{date_text}.md")


def resolve_window(cfg: Config, factors: list[dict]) -> dict:
    """相关性计算的窗口：显式参数优先，否则沿因子自己 params 里的共同窗口。"""
    window = {"universe": cfg.universe, "start_date": cfg.start_date, "end_date": cfg.end_date}
    source = "命令行参数"
    if cfg.universe is None and cfg.start_date is None and cfg.end_date is None:
        seen = set()
        for factor in factors:
            params = factor.get("params") if isinstance(factor.get("params"), dict) else {}
            seen.add((params.get("universe"), params.get("start_date"), params.get("end_date")))
        if len(seen) == 1:
            candidate = next(iter(seen))
            if all(candidate):
                window = {"universe": candidate[0], "start_date": candidate[1], "end_date": candidate[2]}
                source = "因子 params（一致窗口）"
            else:
                source = "内置默认（因子 params 不一致或缺窗口）"
        else:
            source = "内置默认（各因子 params 窗口不一致）"
    if window["universe"] is None:
        window["universe"] = DEFAULT_UNIVERSE
    if window["start_date"] is None:
        window["start_date"] = DEFAULT_START_DATE
    if window["end_date"] is None:
        window["end_date"] = DEFAULT_END_DATE
    window["source"] = source
    return window


# ---------------------------------------------------------------------- 报告


def _md(text) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _short(text, limit: int = 70) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 1] + "…"


def render_report(analysis: Analysis, cfg: Config, window: dict, mode: str,
                  applied: list[str], failed: list[str]) -> str:
    today = cfg.today or dt.date.today()
    total = len(analysis.factors)
    by_id = analysis.by_id
    lines: list[str] = []
    lines.append(f"# 因子库同簇审查_{today.isoformat()}")
    lines.append("")
    lines.append(f"- 模式：**{mode}**（`--dry-run` 默认只读；`--apply-tags` 只写 tags；本工具不提供删除模式）")
    lines.append(f"- 服务：`{cfg.base_url}`")
    lines.append(f"- 归簇阈值：`|ρ| >= {cfg.threshold}`；镜像判定：`ρ <= -{cfg.threshold}`")
    lines.append(f"- 相关性窗口：{window['universe']} {window['start_date']} ~ {window['end_date']}"
                 f"（{window['source']}）")
    lines.append(f"- 因子总数：{total}；同簇数：{len(analysis.clusters)}；"
                 f"同簇因子数：{total - len(analysis.unclustered)}；未归簇：{len(analysis.unclustered)}")
    lines.append(f"- 计划写入标签：{len(analysis.actions)} 条；实际写入：{len(applied)}；失败：{len(failed)}")
    lines.append("")

    if total == 0:
        lines.append("## 结论：无同簇")
        lines.append("")
        lines.append("因子库为空（0 条），没有任何可比较的因子：**无同簇**，也没有任何标签需要写。")
        lines.append("")
        lines.append("_只读声明：本次运行没有发出任何 PATCH/DELETE，库内容逐字不变。_")
        lines.append("")
        return "\n".join(lines)

    if not analysis.clusters:
        lines.append("## 结论：无同簇")
        lines.append("")
        lines.append(f"库内 {total} 条因子两两相关均未达到 `|ρ| >= {cfg.threshold}`，"
                     "且不存在同族不同窗口的表达式：**无同簇**，不写任何标签。")
        lines.append("")

    lines.append("## 1. 相关性明细（|ρ| 降序，前 20 对）")
    lines.append("")
    ordered_pairs = sorted(analysis.pairs.items(), key=lambda item: (-abs(item[1]), item[0]))
    if ordered_pairs:
        shown = min(len(ordered_pairs), 20)
        lines.append(f"可比较的对共 {len(ordered_pairs)} 个；下面是 |ρ| 最高的 {shown} 个 —— "
                     "阈值是否合适要由人看着这张表判断（近阈值 = |ρ| ≥ 阈值−0.10）。")
        lines.append("")
        lines.append("| 因子 A | 因子 B | ρ | 判定 |")
        lines.append("|---|---|---|---|")
        for (a, b), rho in ordered_pairs[:20]:
            if rho <= -cfg.threshold:
                verdict = "镜像同簇（ρ ≤ -阈值）"
            elif abs(rho) >= cfg.threshold:
                verdict = "同簇（|ρ| ≥ 阈值）"
            elif abs(rho) >= cfg.threshold - 0.10:
                verdict = "近阈值（建议人工复核）"
            else:
                verdict = "不同簇"
            if a in by_id and b in by_id and same_family(by_id[a], by_id[b]):
                verdict += " / 同族不同窗口"
            lines.append(f"| `{a}` | `{b}` | {rho:+.4f} | {verdict} |")
    else:
        lines.append("（没有可比较的因子对：因子数 < 2，或相关性取数全部降级）")
    lines.append("")

    lines.append("## 2. 簇表")
    lines.append("")
    if analysis.clusters:
        lines.append("| 簇 | 保留者 | 成员 | 两两 ρ | 归簇依据 |")
        lines.append("|---|---|---|---|---|")
        for index, (cluster, keeper) in enumerate(zip(analysis.clusters, analysis.keepers), start=1):
            member_set = set(cluster)
            rho_text = []
            for member in cluster:
                if member == keeper.factor_id:
                    continue
                key = (keeper.factor_id, member) if keeper.factor_id <= member else (member, keeper.factor_id)
                rho = analysis.pairs.get(key)
                rho_text.append(f"{member}:{'n/a（族边）' if rho is None else f'{rho:.4f}'}")
            basis: list[str] = []
            for _a, _b, kind, _rho in analysis.edges:
                if _a in member_set and _b in member_set:
                    basis.append({"mirror": "镜像（ρ≤-阈值）", "correlation": "|ρ|≥阈值",
                                  "family": "同族不同窗口"}[kind])
            basis = sorted(set(basis))
            lines.append(f"| C{index} | `{keeper.factor_id}` | {', '.join('`' + m + '`' for m in cluster)} "
                         f"| {'; '.join(rho_text) or '仅族边'} | {' / '.join(basis)} |")
    else:
        lines.append("（无簇）")
    lines.append("")

    lines.append("## 3. 每簇保留者（按 LS 方向 + 子区间同号率）")
    lines.append("")
    if analysis.keepers:
        lines.append("| 保留者 | 表达式 | LS Sharpe | LS>0 | 子区间同号率 | 依据字段 |")
        lines.append("|---|---|---|---|---|---|")
        for keeper in analysis.keepers:
            lines.append(
                f"| `{keeper.factor_id}` | `{_md(_short(by_id[keeper.factor_id].get('expression')))}` "
                f"| {_md('n/a' if keeper.ls_value is None else f'{keeper.ls_value:.4f}')} "
                f"| {'是' if keeper.ls_positive else '否'} "
                f"| {_md('n/a' if keeper.sign_rate is None else f'{keeper.sign_rate:.4f}')} "
                f"| {_md(keeper.sign_source)} |")
    else:
        lines.append("（无簇 → 无保留者）")
    lines.append("")

    lines.append("## 4. 标签清单（只有 `--apply-tags` 才会真正写入）")
    lines.append("")
    if analysis.actions:
        lines.append("| 因子 | 表达式 | 追加标签 | 判定理由 | 写入状态 |")
        lines.append("|---|---|---|---|---|")
        for action in analysis.actions:
            if action.factor_id in applied:
                status = "已写入"
            elif action.factor_id in failed:
                status = "写入失败"
            else:
                status = "dry-run 未写入"
            lines.append(f"| `{action.factor_id}` | `{_md(_short(action.expression))}` "
                         f"| {' '.join(f'`{t}`' for t in action.new_tags)} | {_md(action.reason)} | {status} |")
    else:
        lines.append("（无需打标签）")
    lines.append("")

    if failed:
        lines.append("### 写入失败的因子")
        lines.append("")
        for factor_id in failed:
            lines.append(f"- `{factor_id}`（可重跑 `--apply-tags`，不改其他字段）")
        lines.append("")

    lines.append("## 5. 未归簇因子")
    lines.append("")
    if analysis.unclustered:
        lines.append("| 因子 | 表达式 | 分类 |")
        lines.append("|---|---|---|")
        for factor_id in analysis.unclustered:
            factor = by_id[factor_id]
            lines.append(f"| `{factor_id}` | `{_md(_short(factor.get('expression')))}` | {_md(factor.get('category'))} |")
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("## 6. 相关性取数降级")
    lines.append("")
    if analysis.degraded:
        lines.append(f"以下批次调 `POST /api/v1/factor-correlation` 失败，其内部两两对被**跳过**（不当成同簇，也不当成不同簇的证据）：")
        lines.append("")
        for item in analysis.degraded:
            lines.append(f"- 因子 {', '.join(f'`{i}`' for i in item['ids'])} → {_md(item['error'])}")
    else:
        lines.append("无降级：所有批次的相关性都取到了。")
    lines.append("")

    lines.append("## 7. 只读声明")
    lines.append("")
    lines.append("- 本工具**不删除任何因子**：CLI 没有 `--delete`，脚本任何路径都不发 DELETE。")
    lines.append("- dry-run：一次 PATCH 都不发，库内容逐字不变。")
    lines.append('- apply-tags：PATCH body 只有 `{"tags": [...]}` —— name/note/category/metrics 等字段原样不动。')
    lines.append(f"- 既有标签保留，本工具前缀（{', '.join(DEDUPE_TAG_PREFIXES)}）整体重写：重复跑幂等。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------- 主流程


def run(cfg: Config, client: ApiClient | None = None) -> dict:
    """一次完整审查。返回可断言的摘要（计数 + 报告路径 + 退出码）。"""
    api = client or ApiClient(cfg.base_url, timeout=cfg.timeout)
    factors = api.list_factors()
    window = resolve_window(cfg, factors)
    pairs, degraded = collect_correlations(api, factors, window)
    analysis = analyze(factors, pairs, degraded, cfg.threshold)

    mode = "apply-tags" if cfg.apply_tags else "dry-run"
    applied: list[str] = []
    failed: list[str] = []
    if cfg.apply_tags:
        by_id = analysis.by_id
        for action in analysis.actions:
            current = by_id[action.factor_id].get("tags") or []
            merged = merge_tags(current, action.new_tags)
            try:
                api.patch_tags(action.factor_id, merged)
            except ApiError as exc:
                failed.append(action.factor_id)
                print(f"  [写入失败] {action.factor_id}: {exc}", flush=True)
                continue
            applied.append(action.factor_id)
            print(f"  [已打标签] {action.factor_id} → {' '.join(action.new_tags)}", flush=True)

    report_path = cfg.report_path or default_report_path(cfg.today)
    Path(report_path).parent.mkdir(parents=True, exist_ok=True)
    Path(report_path).write_text(render_report(analysis, cfg, window, mode, applied, failed), encoding="utf-8")

    summary = {
        "mode": mode,
        "factor_count": len(analysis.factors),
        "cluster_count": len(analysis.clusters),
        "action_count": len(analysis.actions),
        "keeper_ids": [keeper.factor_id for keeper in analysis.keepers],
        "actions": [{"factor_id": a.factor_id, "kind": a.kind, "tags": list(a.new_tags),
                     "reason": a.reason, "keeper_id": a.keeper_id} for a in analysis.actions],
        "unclustered": len(analysis.unclustered),
        "degraded_batches": len(analysis.degraded),
        "applied": len(applied),
        "failed": failed,
        "report_path": str(report_path),
        "exit_code": 0,
    }
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factor_library_dedupe.py",
        description="因子库同簇审查：默认 dry-run 只出报告；--apply-tags 只打标签"
                    "（mirror_of/variant_of/cluster_of）。不提供删除模式，绝不删除因子。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog="硬约束：只打标签不删除；不改因子的其他字段；重复跑幂等。",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读（默认）：不发任何 PATCH")
    mode.add_argument("--apply-tags", action="store_true", help="把标签写进 tags（PATCH body 只有 tags）")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                        help="归簇阈值：|ρ| >= 该值；ρ <= -该值判镜像")
    parser.add_argument("--report", default=None, help="报告输出路径（默认 reports/因子库同簇审查_<date>.md）")
    parser.add_argument("--base-url", default=DEFAULT_BASE, help="QuantGPT 服务地址")
    parser.add_argument("--universe", default=None, help="相关性股票池（默认沿因子 params 的一致窗口）")
    parser.add_argument("--start-date", default=None, help="相关性起始日期 YYYY-MM-DD")
    parser.add_argument("--end-date", default=None, help="相关性结束日期 YYYY-MM-DD")
    parser.add_argument("--timeout", type=float, default=120.0, help="单次 HTTP 超时（秒）")
    return parser


def main(argv: list[str] | None = None, *, client: ApiClient | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 0.0 < args.threshold <= 1.0:
        print(f"threshold 必须在 (0, 1] 之间：{args.threshold}", flush=True)
        return 2
    cfg = Config(
        base_url=args.base_url,
        apply_tags=bool(args.apply_tags),
        threshold=args.threshold,
        report_path=args.report,
        universe=args.universe,
        start_date=args.start_date,
        end_date=args.end_date,
        timeout=args.timeout,
    )
    print(f"因子库同簇审查：mode={'apply-tags' if cfg.apply_tags else 'dry-run（只读）'} "
          f"threshold={cfg.threshold} base={cfg.base_url}", flush=True)
    try:
        summary = run(cfg, client)
    except ApiError as exc:
        print(f"因子库列表不可用，审查中止：{exc}", flush=True)
        return 2

    print(f"因子 {summary['factor_count']} 条 | 同簇 {summary['cluster_count']} 簇 | "
          f"待打标签 {summary['action_count']} 条 | 未归簇 {summary['unclustered']} 条 | "
          f"降级批次 {summary['degraded_batches']}", flush=True)
    if summary["cluster_count"] == 0:
        print("结论：无同簇（没有任何标签要写）。", flush=True)
    if summary["mode"] == "apply-tags":
        print(f"已写入 {summary['applied']} 条标签；失败 {len(summary['failed'])} 条。", flush=True)
    else:
        print("dry-run：没有发出任何 PATCH，库内容未改动。", flush=True)
    print(f"报告：{summary['report_path']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
