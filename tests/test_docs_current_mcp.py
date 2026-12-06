"""T37：文档 ↔ 当前 MCP/API 契约的一致性测试。

目的不是把数字硬编码进测试，而是**从真源代码里读出契约，再要求文档与之一致**：
以后加了工具、改了默认日期、扩了 PIT 指标，只要文档没跟上，这个测试就会红。

真源（只读，不改）：
- `quantgpt/mcp_server.py`            —— MCP 工具名单、参数默认值
- `quantgpt/evolution_service.py`     —— 多轮进化的参数边界与 stop_reason 词表（T40）
- `quantgpt/expression_parser.py`     —— 算子集合（本地可计算 / 仅 WQ 远程 / 别名）
- `quantgpt/schemas.py`               —— 研究日期下限、股票池与基准合法值
- `quantgpt/fundamental_history.py`   —— PIT 指标清单（32 个）
- `quantgpt/pit_catalog.py`           —— PIT 四分类

历史叙述（changelog、旧运行记录、明确标注「遗留/历史」的说明）通过 LEGACY_ALLOWLIST 显式放行，
不掺进当前契约。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

DOC_NAMES = (
    "README.md",
    "docs/QUICKSTART.md",
    "docs/MCP_GUIDE.md",
    "docs/API_DOC.md",
    "docs/FACTOR_MINING.md",
    "docs/ARCHITECTURE.md",
    "docs/DEPLOYMENT.md",
)

# 这些串只允许出现在被明确标注为「历史 / 遗留 / 已废弃」的行里
LEGACY_MARKERS = ("遗留", "历史", "旧", "已废弃", "deprecated", "当时", "早前", "不构成", "示例")

_doc_cache: dict[str, str] = {}


def _doc(name: str) -> str:
    if name not in _doc_cache:
        path = ROOT / name
        assert path.exists(), f"缺少文档：{name}"
        _doc_cache[name] = path.read_text(encoding="utf-8")
    return _doc_cache[name]


def _docs() -> dict[str, str]:
    return {name: _doc(name) for name in DOC_NAMES}


def _lines_with(text: str, needle: str) -> list[str]:
    return [ln for ln in text.splitlines() if needle in ln]


def _ast_of(rel_path: str) -> ast.Module:
    return ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))


def _module_binding(tree: ast.AST, name: str) -> ast.AST | None:
    """取模块/类里的 `NAME = <value>` 或 `NAME: type = <value>` 右值。"""
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for t in targets:
            if isinstance(t, ast.Name) and t.id == name and getattr(node, "value", None) is not None:
                return node.value
    return None


def _literal_names(value: ast.AST | None) -> set[str]:
    if isinstance(value, ast.Dict):
        return {k.value for k in value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    if isinstance(value, (ast.Set, ast.Tuple, ast.List)):
        return {e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return set()


# ── 从源码读契约 ──────────────────────────────────────────────────────────────

def mcp_tool_names() -> list[str]:
    """AST 里被 `@mcp.tool()` 装饰的函数 —— 与运行时注册的工具一一对应。"""
    tree = _ast_of("quantgpt/mcp_server.py")
    tools: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            func = dec.func if isinstance(dec, ast.Call) else dec
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "tool":
                tools.append(node.name)
    return tools


def mcp_tool_defaults(tool: str) -> dict[str, ast.expr | None]:
    tree = _ast_of("quantgpt/mcp_server.py")
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == tool:
            args = node.args
            names = [a.arg for a in args.args + args.kwonlyargs]
            defaults = list(args.defaults) + list(args.kw_defaults)
            padded: list[ast.expr | None] = [None] * (len(names) - len(defaults)) + defaults
            return dict(zip(names, padded))
    raise AssertionError(f"mcp_server.py 里没有工具 {tool}")


def _int_default(tool: str, param: str):
    default = mcp_tool_defaults(tool).get(param)
    assert isinstance(default, ast.Constant), f"{tool}.{param} 的字面默认值不见了"
    return default.value


def parser_op_names() -> tuple[set[str], set[str], set[str]]:
    """(本地可计算算子, 仅 WQ 远程算子, 别名)。"""
    tree = _ast_of("quantgpt/expression_parser.py")
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))

    dict_ops: set[str] = set()
    for node in ast.walk(cls):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for t in targets:
            # 只收本地分派表；_WQ_* 前缀是仅 WQ 远程的那一份，单独统计
            if isinstance(t, ast.Name) and t.id.endswith("_OPS") and not t.id.startswith("_WQ_"):
                dict_ops |= _literal_names(node.value)

    branch_ops: set[str] = set()
    for node in ast.walk(cls):
        if not isinstance(node, ast.Compare) or not node.comparators:
            continue
        left = node.left
        is_func_name = (isinstance(left, ast.Name) and left.id == "func_name") or (
            isinstance(left, ast.Attribute) and left.attr == "func_name"
        )
        if not is_func_name:
            continue
        comp = node.comparators[0]
        if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
            branch_ops.add(comp.value)
        elif isinstance(comp, (ast.Set, ast.Tuple, ast.List)):
            branch_ops |= {e.value for e in comp.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}

    local = dict_ops | branch_ops
    wq_only = _literal_names(_module_binding(tree, "_WQ_REMOTE_ONLY_OPS"))
    aliases = _literal_names(_module_binding(tree, "_OPERATOR_ALIASES"))
    return local, wq_only, aliases


def pit_indicator_names() -> set[str]:
    return _literal_names(_module_binding(_ast_of("quantgpt/fundamental_history.py"), "INDICATORS"))


def pit_category_ids() -> set[str]:
    return _literal_names(_module_binding(_ast_of("quantgpt/pit_catalog.py"), "CATEGORY_IDS"))


def research_min_date() -> str:
    value = _module_binding(_ast_of("quantgpt/schemas.py"), "FACTOR_RESEARCH_MIN_DATE")
    assert isinstance(value, ast.Constant) and isinstance(value.value, str), "FACTOR_RESEARCH_MIN_DATE 读不到"
    return value.value


def valid_universes() -> set[str]:
    return _literal_names(_module_binding(_ast_of("quantgpt/schemas.py"), "VALID_UNIVERSES"))


# ── 1. MCP 工具名单 ──────────────────────────────────────────────────────────

def test_source_registers_18_mcp_tools():
    tools = mcp_tool_names()
    assert len(tools) == 18, f"MCP 工具数量变了：{len(tools)} → {tools}"
    assert "run_batch" in tools and "score_factor" in tools and "compute_factor_values" in tools
    assert "iterate_factor" in tools  # T39：迭代入口进 MCP
    assert "evolve_factors" in tools  # T40：多轮进化进 MCP


def test_evolve_factors_defaults_and_bounds_are_documented():
    """工具默认值与边界只有一份真源（evolution_service），文档写的数必须与它一致。"""
    import quantgpt.evolution_service as ev

    assert _int_default("evolve_factors", "rounds") == ev.ROUNDS_MAX - 1
    assert _int_default("evolve_factors", "candidates_per_round") == 3
    assert _int_default("evolve_factors", "max_backtests") == 12
    target = mcp_tool_defaults("evolve_factors")["target_score"]
    assert isinstance(target, ast.Constant) and target.value == 80.0
    assert (ev.ROUNDS_MIN, ev.ROUNDS_MAX) == (1, 3)
    assert (ev.CANDIDATES_MIN, ev.CANDIDATES_MAX) == (1, 5)
    assert (ev.MAX_BACKTESTS_MIN, ev.MAX_BACKTESTS_MAX) == (1, 20)

    for name in ("docs/MCP_GUIDE.md", "docs/API_DOC.md", "docs/FACTOR_MINING.md"):
        text = _doc(name)
        assert "evolve_factors" in text, f"{name} 缺 evolve_factors"
        for param in ("rounds", "candidates_per_round", "max_backtests", "target_score"):
            assert param in text, f"{name} 没写 evolve_factors 的 {param}"
        assert "lineage" in text, f"{name} 没写 evolve_factors 的跨轮谱系"
    guide = _doc("docs/MCP_GUIDE.md")
    for bound in ("1–3", "1–5", "1–20"):
        assert bound in guide, f"MCP_GUIDE 没写参数边界 {bound}"
    for reason in ("target_reached", "no_new_candidates", "plateau", "budget_exhausted", "rounds_exhausted"):
        assert reason in guide, f"MCP_GUIDE 缺停止原因 {reason}"
    mining = _doc("docs/FACTOR_MINING.md")
    assert "lineage.jsonl" in mining, "FACTOR_MINING 没写谱系文件"
    assert set(ev.STOP_REASONS) == {
        "target_reached", "no_new_candidates", "plateau", "budget_exhausted", "rounds_exhausted", "error",
    }  # 词表只有这六个；文档与实现必须同时改


def test_docs_declare_current_tool_count():
    expected = f"{len(mcp_tool_names())} 个"
    for name in ("README.md", "docs/MCP_GUIDE.md", "docs/API_DOC.md", "docs/QUICKSTART.md", "docs/ARCHITECTURE.md"):
        text = _doc(name)
        assert re.search(rf"{expected}[^\n]{{0,20}}工具|{expected}[^\n]{{0,20}}MCP", text), (
            f"{name} 没有写出当前工具数量（应为 {expected}工具）"
        )


def test_every_mcp_tool_is_documented():
    for tool in mcp_tool_names():
        for name in ("docs/MCP_GUIDE.md", "docs/API_DOC.md"):
            assert tool in _doc(name), f"{name} 缺工具 {tool} 的说明"


def test_no_stale_tool_counts_in_docs():
    pattern = re.compile(r"1[0-5]\s*个[^。\n]{0,12}工具|\b(?:8|10|14|15)\s+tools")
    for name, text in _docs().items():
        hits = [ln.strip() for ln in text.splitlines() if pattern.search(ln)]
        hits = [h for h in hits if "本地" not in h and "WQ" not in h]
        assert not hits, f"{name} 仍在声明旧的 MCP 工具数量：{hits}"


# ── 2. run_batch / score_factor / 报告三态 ───────────────────────────────────

def test_run_batch_async_report_defaults_to_true_in_source():
    assert _int_default("run_batch", "async_report") is True
    assert _int_default("run_batch", "include_report") is False
    assert _int_default("run_batch", "retry_transient") == 1


def test_docs_document_run_batch_async_report_default():
    guide = _doc("docs/MCP_GUIDE.md")
    assert "async_report" in guide
    assert re.search(r"async_report[^\n]{0,40}(默认|default)[^\n]{0,20}(默认 )?`?true`?", guide, re.I) or re.search(
        r"async_report[^\n]{0,12}= ?`?true`?[^\n]{0,30}默认", guide
    ), "MCP_GUIDE 没有写清 async_report 默认 true"
    assert "async_report" in _doc("docs/FACTOR_MINING.md")
    assert "async_report" in _doc("docs/QUICKSTART.md")


def test_docs_document_score_only_marker_and_report_states():
    for name in ("docs/MCP_GUIDE.md", "docs/API_DOC.md", "README.md"):
        text = _doc(name)
        assert "score_only" in text, f"{name} 没提 score_factor 的 score_only 标记"
        assert "report_status" in text, f"{name} 没提 report_status"
    guide = _doc("docs/MCP_GUIDE.md")
    for state in ("ready", "generating", "skipped"):
        assert f'"{state}"' in guide or state in guide, f"MCP_GUIDE 缺报告状态 {state}"
    assert "score_only" in _doc("docs/ARCHITECTURE.md")


def test_error_envelope_documented_with_source_error_codes():
    src = (ROOT / "quantgpt" / "mcp_errors.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'"(validation|data_unavailable|memory|worker_crash|timeout|internal)"', src))
    assert {"validation", "data_unavailable", "memory", "worker_crash", "timeout", "internal"} <= codes
    for name in ("docs/MCP_GUIDE.md", "docs/API_DOC.md"):
        text = _doc(name)
        assert "error_code" in text and "retryable" in text, f"{name} 没写错误信封"
        for code in ("validation", "data_unavailable", "worker_crash", "timeout"):
            assert code in text, f"{name} 缺错误码 {code}"


# ── 3. 日期口径与基准 ────────────────────────────────────────────────────────

def test_source_date_floor_is_documented():
    floor = research_min_date()
    assert floor == "2014-01-01"
    for name in ("docs/API_DOC.md", "docs/QUICKSTART.md", "docs/MCP_GUIDE.md", "docs/DEPLOYMENT.md"):
        assert floor in _doc(name), f"{name} 没写研究日期下限 {floor}"


def test_no_undocumented_legacy_default_date_claims():
    """旧默认窗口 2023-01-01 / 2025-12-31 已统一为 2014-01-01→最新，文档不得再出现。"""
    offenders: list[str] = []
    for name, text in _docs().items():
        for ln in _lines_with(text, "2023-01-01") + _lines_with(text, "2025-12-31"):
            offenders.append(f"{name}: {ln.strip()[:120]}")
    assert not offenders, f"文档仍残留旧默认日期：{offenders}"


def test_auto_benchmark_policy_documented():
    for name in ("docs/API_DOC.md", "docs/MCP_GUIDE.md", "docs/QUICKSTART.md"):
        text = _doc(name)
        assert re.search(r"benchmark[^\n]{0,40}`?auto`?", text), f"{name} 没写 benchmark 默认 auto"
    guide = _doc("docs/MCP_GUIDE.md")
    assert "hs300→hs300" in guide or "hs300\": \"hs300" in guide, "MCP_GUIDE 缺基准配对口径"
    assert "reference_only" in guide and "sh000001" in guide, "MCP_GUIDE 没说明 sh000001 只是对照基准"


def test_universe_values_match_schema_and_no_invented_universe():
    universes = valid_universes()
    assert {"hs300", "csi500", "zz500", "csi1000", "csi2000", "sz50", "small_scale"} == universes
    api_doc = _doc("docs/API_DOC.md")
    for uni in sorted(universes):
        assert re.search(rf"`{uni}`", api_doc), f"API_DOC 缺股票池 {uni}"
    for name, text in _docs().items():
        for invented in ("full_market", "kcb100", "000985"):
            assert invented not in text, f"{name} 提到不存在的池/指数 {invented}"


# ── 4. 算子与字段规模 ────────────────────────────────────────────────────────

def test_parser_operator_sets_are_46_local_plus_30_wq_only():
    local, wq_only, aliases = parser_op_names()
    # 46 个本地分派名里：pow 是 power 的别名（不单独计数）、indneutralize 只过语法
    assert len(local) == 47, f"本地分派表规模变了：{len(local)}"
    distinct_local = {n for n in local if n != "pow"}
    assert len(distinct_local) == 46, f"去别名后的本地算子名数量变了：{len(distinct_local)}"
    truly_local = distinct_local - {"indneutralize"}
    assert len(truly_local) == 45, f"真正本地可算的算子数量变了：{len(truly_local)}"
    assert "indneutralize" in distinct_local and "indneutralize" not in wq_only
    assert len(wq_only) == 30, f"WQ-only 算子数变了：{len(wq_only)}"
    assert not (distinct_local & wq_only), "本地与 WQ-only 算子集合不应重叠"
    assert len(distinct_local) + len(wq_only) == 76
    assert len(aliases) >= 14
    for op in ("rank", "zscore", "ts_mean", "group_rank", "trade_when", "where"):
        assert op in truly_local


def test_parser_market_columns_are_nine():
    tree = _ast_of("quantgpt/expression_parser.py")
    columns = _literal_names(_module_binding(tree, "_PRICE_COLUMNS"))
    assert columns == {"open", "high", "low", "close", "volume", "amount", "pct_change", "market_cap", "shares"}
    for name in ("docs/FACTOR_MINING.md",):
        assert "9" in _doc(name) and "_PRICE_COLUMNS" in _doc(name), f"{name} 没写 9 列行情的真源"


def test_pit_category_assignment_covers_exactly_the_panel():
    tree = _ast_of("quantgpt/pit_catalog.py")
    assignment = _module_binding(tree, "CATEGORY_ASSIGNMENT")
    assert isinstance(assignment, ast.Dict), "CATEGORY_ASSIGNMENT 读不到"
    names = {k.value for k in assignment.keys if isinstance(k, ast.Constant)}
    assert len(names) == 32 and names == pit_indicator_names(), "PIT 目录与面板指标清单不一致"


def test_docs_state_current_operator_scale():
    for name in ("docs/API_DOC.md", "docs/FACTOR_MINING.md", "docs/ARCHITECTURE.md"):
        text = _doc(name)
        assert re.search(r"76\s*个算子名?", text), f"{name} 没写出 76 个算子名"
        assert re.search(r"46", text) and re.search(r"30", text), f"{name} 没拆本地/WQ-only 数量"
        assert re.search(r"45", text), f"{name} 没说明真正本地可算的是 45 个"
        assert "14 个" in text and "别名" in text, f"{name} 没写别名数量"
    for name, text in _docs().items():
        assert "60+ 算子" not in text and "60+ operators" not in text and "50+ available" not in text, (
            f"{name} 还在用旧的算子数量口径"
        )


def _states_pit_scale(text: str) -> bool:
    """某行同时出现 32 与 PIT/指标 ⇒ 该文档写明了面板规模。"""
    return any("32" in ln and ("PIT" in ln or "pit" in ln or "指标" in ln) for ln in text.splitlines())


def test_pit_panel_scale_is_documented():
    indicators = pit_indicator_names()
    assert len(indicators) == 32, f"PIT 指标数变了：{len(indicators)}"
    assert pit_category_ids() == {"profitability", "growth", "quality", "valuation"}
    for name in ("docs/API_DOC.md", "docs/FACTOR_MINING.md", "docs/ARCHITECTURE.md", "README.md"):
        text = _doc(name)
        assert _states_pit_scale(text), f"{name} 没写 PIT 32 个指标"
        assert "pit/catalog" in text, f"{name} 没写 PIT 目录端点"
    api_doc = _doc("docs/API_DOC.md")
    assert "NaN" in api_doc and "usable" in api_doc, "API_DOC 没写 PIT 的缺失语义"


def test_requestable_fundamental_fields_are_48_and_documented():
    fundamental_data = pytest.importorskip("quantgpt.fundamental_data")
    requestable = set(fundamental_data.ALL_REQUESTABLE_FUNDAMENTAL_NAMES)
    assert len(requestable) == 48, f"可请求基本面字段数变了：{len(requestable)}"
    assert pit_indicator_names() <= requestable, "PIT 指标应当都能出现在表达式里"
    for name in ("docs/API_DOC.md", "docs/FACTOR_MINING.md"):
        text = _doc(name)
        assert any("48" in ln and ("基本面" in ln or "字段" in ln) for ln in text.splitlines()), (
            f"{name} 没写可请求基本面字段 48 个"
        )


# ── 5. 陈旧口径与示例正确性 ──────────────────────────────────────────────────

def test_no_removed_auth_flow_in_docs():
    for name, text in _docs().items():
        assert not re.search(r"/api/v1/auth/(send-code|verify-code|refresh|me)", text), (
            f"{name} 还在写已删除的 /api/v1/auth/* 流程"
        )
        assert "Bearer <token>" not in text, f"{name} 的示例仍要求 Bearer 认证（当前版本无认证）"
    assert "AUTH_DISABLED=true" not in _doc("docs/API_DOC.md")
    assert "不启用认证" in _doc("docs/API_DOC.md")


def test_auto_backtest_examples_use_prompt_not_expression():
    """HTTP 面的必填字段是 prompt；`{"expression": ...}` 是旧文档的写法。"""
    block_re = re.compile(r"```[a-zA-Z]*\n(.*?)```", re.S)
    body_markers = ("-d '", '-d "', "requests.post", "json=", '"universe"', "AutoBacktestRequest")
    for name in ("README.md", "docs/QUICKSTART.md", "docs/API_DOC.md", "docs/MCP_GUIDE.md"):
        for block in block_re.findall(_doc(name)):
            if "auto_backtest" not in block or not any(m in block for m in body_markers):
                continue
            assert '"prompt"' in block, f"{name} 的 auto_backtest 示例没有 prompt 字段：{block[:160]}"
            assert '"expression"' not in block, f"{name} 的 auto_backtest 示例还在用 expression 字段"


def test_http_examples_are_async_tasks_not_sync_results():
    quickstart = _doc("docs/QUICKSTART.md")
    assert re.search(r"202[^\n]{0,40}task_id|task_id[^\n]{0,40}pending", quickstart), (
        "QUICKSTART 没说明 auto_backtest 返回 202 + task_id（异步契约）"
    )


def test_no_stale_capability_numbers():
    banned = {
        "370+": "旧的累计任务数",
        "PolarDB (recommended)": "旧的推荐数据源",
        "akshare (free)": "已废弃的旧数据源描述",
        "PaperTrading": "前端不存在该组件",
        "14 个 MCP": "旧工具数",
        "small_scale`：5 只蓝筹（静态": "旧的股票池描述",
    }
    for name, text in _docs().items():
        for token, why in banned.items():
            if token in text and not any(m in ln for ln in _lines_with(text, token) for m in LEGACY_MARKERS):
                pytest.fail(f"{name} 含陈旧串 {token!r}（{why}）")


def test_docs_point_at_source_of_truth():
    """每份主文档都要指明真源文件，否则下一轮又会漂。"""
    for name in ("docs/MCP_GUIDE.md", "docs/API_DOC.md", "docs/FACTOR_MINING.md", "docs/ARCHITECTURE.md"):
        text = _doc(name)
        assert "真源" in text or "mcp_server.py" in text or "expression_parser.py" in text, (
            f"{name} 没指明真源"
        )


def test_wq_claims_stay_optional_and_unqualified():
    for name, text in _docs().items():
        if "WQ BRAIN" not in text:
            continue
        assert re.search(r"可选|optional|自备账号|不是本项目的必需件", text), (
            f"{name} 把 WQ BRAIN 写成了必需能力"
        )
    readme = _doc("README.md")
    assert "consultant" in readme.lower() or "不构成" in readme, "README 没给历史 WQ 绩效记录加免责"
