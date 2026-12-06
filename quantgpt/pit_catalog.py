"""T31：PIT 指标目录元数据（四大分类 × 逐指标公式/源表/单位/别名），供只读展示 API 消费。

四大分类（用户已确认，见 计划_使用指南与PIT维护_v1.md §3）：**盈利 / 成长 / 质量 / 估值**。
本模块是「分类归属」的唯一编辑点：``CATEGORY_ASSIGNMENT`` + ``_STATIC_META`` 一处改，
``/api/v1/pit/catalog`` 立即跟着变（页面逐项展示，用户自行调整归属时只动这两张表）。

事实来源（与代码实现逐字核对，不猜）：
- 指标清单：``fundamental_history.INDICATORS``（32 个，PIT 长表口径）。
- 派生公式：``fundamental_history.derive_indicators``（TTM / 同季度上年同期 / 零分母 → NaN）。
- 日频派生（**不是 PIT 长表指标**）：``fundamental_data.derive_valuation_fields`` ——
  ``pe`` 优先面板 ``pe_ttm``、``pb`` 优先面板 ``pb``，缺失才用 ``raw_close``×总股数 /
  PIT 绝对额；``ps`` = 面板 ``total_mv`` / PIT ``revenue_ttm``；``dividend_yield`` =
  PIT ``dps_ttm`` / ``raw_close``（不复权收盘，仅 >0 有效）。
- 引擎别名：``pit_fundamentals.PIT_INDICATOR_ALIASES`` 反向表（自动推导，不手抄）。

口径纪律（与 PIT 层一致）：比率一律小数（0.519 = 51.9%，绝不 ×100）；绝对额与源表
同为元；TTM(t) = 当期累计 + 上年年报 − 上年同期累计（年报期即当年累计）。
"""
from __future__ import annotations

from typing import Any

from .fundamental_history import INDICATORS

__all__ = [
    "SCHEMA_VERSION",
    "CATEGORY_IDS",
    "CATEGORIES",
    "CATEGORY_ASSIGNMENT",
    "INDICATOR_META",
    "DAILY_DERIVED_FIELDS",
    "STATUS_CACHE_TTL_SECONDS",
    "resolve_category",
    "catalog_entries",
    "missing_from_catalog",
    "coverage_from_meta",
    "build_catalog_payload",
    "valuation_daily_doc",
]

#: PIT 面板契约版本。meta.json 尚无该字段（T33 才写入）；这里给出对外契约值，
#: status 端点优先透传 meta 里的值，缺了就回落到本常量。
SCHEMA_VERSION = "pit-panel-v1"

#: /api/v1/pit/status 的扫描缓存 TTL（全表扫描只发生一次，后续 60s 走缓存）。
STATUS_CACHE_TTL_SECONDS = 60

CATEGORY_IDS: tuple[str, ...] = ("profitability", "growth", "quality", "valuation")

#: 四分类固定不变（id → 双语标签）。页面按此顺序展示。
CATEGORIES: dict[str, dict[str, str]] = {
    "profitability": {
        "label_zh": "盈利", "label_en": "Profitability",
        "note_zh": "TTM 收益率与利润率、TTM 营收/净利绝对额",
        "note_en": "TTM returns, margins and TTM revenue/net-profit absolutes",
    },
    "growth": {
        "label_zh": "成长", "label_en": "Growth",
        "note_zh": "对同季度上年同期的同比增速",
        "note_en": "YoY vs the same quarter of the prior year",
    },
    "quality": {
        "label_zh": "质量", "label_en": "Quality",
        "note_zh": "营运效率 / 偿债 / 现金流质量 / 研发 / 分红治理 / 期末绝对额",
        "note_en": "Efficiency, leverage, earnings quality, R&D, dividend governance, period-end absolutes",
    },
    "valuation": {
        "label_zh": "估值", "label_en": "Valuation",
        "note_zh": "净资产/每股净资产/期末股本（PIT）+ pe/pb/ps/dividend_yield（日频派生，非 PIT 长表）",
        "note_en": "Net assets / book value / period-end share capital (PIT) + pe/pb/ps/dividend_yield (daily-derived, not PIT panel indicators)",
    },
}

#: 指标 → 分类 id。这就是「可在一处 JSON/常量改」的分类映射（T31 任务硬约束）。
CATEGORY_ASSIGNMENT: dict[str, str] = {
    # 盈利（含杜邦 ROE 分量：与 roe_ttm 同式，归盈利）
    "roe_ttm": "profitability",
    "roa_ttm": "profitability",
    "gross_margin": "profitability",
    "net_margin": "profitability",
    "operating_margin": "profitability",
    "eps_ttm": "profitability",
    "revenue_ttm": "profitability",
    "net_profit_ttm": "profitability",
    "dupont_roe": "profitability",
    # 成长
    "revenue_yoy": "growth",
    "net_profit_yoy": "growth",
    "yoy_asset": "growth",
    "yoy_equity": "growth",
    # 质量（效率/偿债/现金流/研发/分红治理/绝对额）
    "asset_turnover_ttm": "quality",
    "inventory_turnover_ttm": "quality",
    "receivables_turnover_ttm": "quality",
    "current_ratio": "quality",
    "quick_ratio": "quality",
    "debt_ratio": "quality",
    "equity_multiplier": "quality",
    "ocf_to_netprofit": "quality",
    "accruals": "quality",
    "rd_ratio": "quality",
    "non_recurring_ratio": "quality",
    "dps_ttm": "quality",
    "dividend_payout": "quality",
    "equity": "quality",
    "assets": "quality",
    "dupont_asset_turn": "quality",
    # 估值（前 3 个是 PIT 期末口径；后 4 个是日频派生）
    "nav": "valuation",
    "bps": "valuation",
    "total_share": "valuation",
}

#: 日频派生字段（不在 PIT 长表里，不在 INDICATORS 里；kind=daily_derived）。
DAILY_DERIVED_FIELDS: tuple[str, ...] = ("pe", "pb", "ps", "dividend_yield")

# ─── 逐指标静态元数据（公式逐字对照 derive_indicators / derive_valuation_fields）───
# desc 双语；前端（T32）按语言选 key。公式文本刻意用报表字段的中文语义名，不写伪代码。

_TTM_NOTE = "TTM(t)=当期累计+上年年报−上年同期累计（年报期即当年累计）"

_R = "ratio"          # 小数比率（0.519 = 51.9%）
_T = "times"          # 倍数/周转次数
_CNY = "元"           # 绝对额，与源表同单位
_PER_SHARE = "元/股"

_STATIC_META: dict[str, dict[str, Any]] = {
    # ── 盈利 ──────────────────────────────────────────────────────────
    "roe_ttm": {
        "formula": "TTM(归母净利润) / 期末归母权益；零权益 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _R,
        "desc_zh": "滚动 12 个月净资产收益率（TTM 口径）。" + _TTM_NOTE + "。",
        "desc_en": "Trailing-12-month return on equity; zero equity yields NaN.",
    },
    "roa_ttm": {
        "formula": "TTM(含少数股东净利) / 期末总资产；零资产 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _R,
        "desc_zh": "滚动 12 个月总资产收益率；分子是含少数股东口径（与 roe_ttm 不同）。",
        "desc_en": "Trailing-12-month return on total assets (numerator includes minority profit).",
    },
    "gross_margin": {
        "formula": "(当期累计营业收入 − 当期累计营业成本) / 当期累计营业收入",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "毛利率；OPERA_REV/LESS_OPERA_COST 累计口径，非 TTM。",
        "desc_en": "Gross margin on cumulative reported figures (not TTM).",
    },
    "net_margin": {
        "formula": "当期累计归母净利润 / 当期累计营业收入",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "净利率（报告期累计口径）。",
        "desc_en": "Net margin on cumulative reported figures.",
    },
    "operating_margin": {
        "formula": "当期累计营业利润(OPERA_PROFIT) / 当期累计营业收入",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "营业利润率（报告期累计口径）。",
        "desc_en": "Operating margin on cumulative reported figures.",
    },
    "eps_ttm": {
        "formula": "TTM(归母净利润) / 期末股本(CAP_STOCK)；零股本 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _PER_SHARE,
        "desc_zh": "滚动 12 个月每股收益。",
        "desc_en": "Trailing-12-month earnings per share.",
    },
    "revenue_ttm": {
        "formula": "TTM(营业收入)",
        "source_tables": ["income"], "unit": _CNY,
        "desc_zh": "滚动 12 个月营业收入（绝对额）。" + _TTM_NOTE + "。",
        "desc_en": "Trailing-12-month revenue (absolute amount).",
    },
    "net_profit_ttm": {
        "formula": "TTM(归母净利润)",
        "source_tables": ["income"], "unit": _CNY,
        "desc_zh": "滚动 12 个月归母净利润（绝对额）。表达式里的 net_profit 即此口径。",
        "desc_en": "Trailing-12-month net profit attributable to parent.",
    },
    "dupont_roe": {
        "formula": "net_profit_ttm / 期末归母权益（与 roe_ttm 同一公式，杜邦分解第一项）",
        "source_tables": ["income", "balance_sheet"], "unit": _R,
        "desc_zh": "杜邦 ROE 分量；与 roe_ttm 逐值相同，单独交付是为了表达式里可显式分解。",
        "desc_en": "Dupont ROE component; identical to roe_ttm, exposed for explicit decomposition.",
    },
    # ── 成长 ──────────────────────────────────────────────────────────
    "revenue_yoy": {
        "formula": "当期累计营业收入 / 同季度上年同期累计 − 1；缺上年同期 → NaN",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "营收同比；对同季度上年同期累计（与公告口径一致），不退化成环比。",
        "desc_en": "Revenue YoY vs the same quarter of the prior year.",
    },
    "net_profit_yoy": {
        "formula": "当期累计归母净利润 / 同季度上年同期累计 − 1；缺上年同期 → NaN",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "归母净利润同比（表达式里的 yoy_np/yoy_npParent 即此口径）。",
        "desc_en": "Net profit YoY vs the same quarter of the prior year.",
    },
    "yoy_asset": {
        "formula": "期末总资产 / 上年同期期末总资产 − 1；缺上期 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "总资产同比。",
        "desc_en": "Total-asset YoY.",
    },
    "yoy_equity": {
        "formula": "期末归母权益 / 上年同期期末归母权益 − 1；缺上期 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "净资产同比。",
        "desc_en": "Equity YoY.",
    },
    # ── 质量 ──────────────────────────────────────────────────────────
    "asset_turnover_ttm": {
        "formula": "TTM(营业收入) / 期末总资产（不分母平均）；零资产 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _T,
        "desc_zh": "总资产周转率（TTM 营收 / 期末资产）。",
        "desc_en": "Asset turnover (TTM revenue over period-end assets).",
    },
    "inventory_turnover_ttm": {
        "formula": "TTM(营业成本) / 平均存货（本期与上一可得期末均值）；零/缺分母 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _T,
        "desc_zh": "存货周转率；分母用两期均值。",
        "desc_en": "Inventory turnover using averaged inventory.",
    },
    "receivables_turnover_ttm": {
        "formula": "TTM(营业收入) / 平均应收账款（本期与上一可得期末均值）；零/缺分母 → NaN",
        "source_tables": ["income", "balance_sheet"], "unit": _T,
        "desc_zh": "应收账款周转率；分母用两期均值。",
        "desc_en": "Receivables turnover using averaged receivables.",
    },
    "current_ratio": {
        "formula": "流动资产合计 / 流动负债合计；零/缺分母 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "流动比率。",
        "desc_en": "Current ratio.",
    },
    "quick_ratio": {
        "formula": "(流动资产合计 − 存货) / 流动负债合计；缺任一项 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "速动比率。",
        "desc_en": "Quick ratio.",
    },
    "debt_ratio": {
        "formula": "负债合计 / 总资产；零资产 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "资产负债率。",
        "desc_en": "Liability-to-asset ratio.",
    },
    "equity_multiplier": {
        "formula": "期末总资产 / 期末归母权益；零权益 → NaN",
        "source_tables": ["balance_sheet"], "unit": _R,
        "desc_zh": "权益乘数（杜邦分解第二项）。",
        "desc_en": "Equity multiplier (Dupont leverage component).",
    },
    "ocf_to_netprofit": {
        "formula": "经营活动现金流量净额(NET_CASH_FLOWS_OPERA_ACT) / 含少数股东净利；缺现金流行 → NaN",
        "source_tables": ["income", "cash_flow"], "unit": _R,
        "desc_zh": "现金流质量：经营现金流对净利润的覆盖倍数。",
        "desc_en": "Operating cash flow over net profit (earnings quality).",
    },
    "accruals": {
        "formula": "(含少数股东净利 − 经营活动现金流量净额) / 期末总资产",
        "source_tables": ["income", "balance_sheet", "cash_flow"], "unit": _R,
        "desc_zh": "应计项目比率（应计/总资产），越高盈余质量越差。",
        "desc_en": "Accruals scaled by total assets.",
    },
    "rd_ratio": {
        "formula": "当期累计研发费用(RD_EXP) / 当期累计营业收入",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "研发投入强度；披露率低（meta 覆盖率会明显偏低），属正常缺失。",
        "desc_en": "R&D intensity; disclosure coverage is structurally low.",
    },
    "non_recurring_ratio": {
        "formula": "(归母净利润 − 扣非归母净利润) / 归母净利润",
        "source_tables": ["income"], "unit": _R,
        "desc_zh": "非经常性损益占比（收益质量）。",
        "desc_en": "Non-recurring profit share of net profit.",
    },
    "dps_ttm": {
        "formula": "该报告期每股税前现金红利(DVD_PER_SHARE_PRE_TAX_CASH)之和；缺分红基数 → NaN",
        "source_tables": ["dividend"], "unit": _PER_SHARE,
        "desc_zh": "滚动 12 个月每股分红；dividend_yield 的分子。",
        "desc_en": "Trailing-12-month dividend per share (numerator of dividend_yield).",
    },
    "dividend_payout": {
        "formula": "Σ(每股税前现金红利 × 分红基数股数) / 归母净利润；基数缺失用同报告期 CAP_STOCK 兜底",
        "source_tables": ["income", "dividend"], "unit": _R,
        "desc_zh": "分红率（派息比）。",
        "desc_en": "Dividend payout ratio.",
    },
    "equity": {
        "formula": "期末归母权益(TOTAL_SHARE_EQUITY_EXCL_MIN_INT)，不平均、不插值",
        "source_tables": ["balance_sheet"], "unit": _CNY,
        "desc_zh": "期末归母净资产绝对额（表达式里的 equity 即此口径）。",
        "desc_en": "Period-end equity attributable to parent.",
    },
    "assets": {
        "formula": "期末总资产(TOTAL_ASSETS)，不平均、不插值",
        "source_tables": ["balance_sheet"], "unit": _CNY,
        "desc_zh": "期末总资产绝对额（表达式里的 assets 即此口径）。",
        "desc_en": "Period-end total assets.",
    },
    "dupont_asset_turn": {
        "formula": "TTM(营业收入) / 期末总资产（与 asset_turnover_ttm 同一公式）",
        "source_tables": ["income", "balance_sheet"], "unit": _T,
        "desc_zh": "杜邦总资产周转分量；与 asset_turnover_ttm 逐值相同。",
        "desc_en": "Dupont asset-turn component; identical to asset_turnover_ttm.",
    },
    # ── 估值（PIT 期末口径部分）───────────────────────────────────────
    "nav": {
        "formula": "= equity（期末归母权益，净资产）",
        "source_tables": ["balance_sheet"], "unit": _CNY,
        "desc_zh": "净资产总额；每股净资产另有 bps。",
        "desc_en": "Net asset value (total equity); per-share value is bps.",
    },
    "bps": {
        "formula": "期末归母权益 / 期末股本(CAP_STOCK)；零股本 → NaN",
        "source_tables": ["balance_sheet"], "unit": _PER_SHARE,
        "desc_zh": "每股净资产。",
        "desc_en": "Book value per share.",
    },
    "total_share": {
        "formula": "期末股本(CAP_STOCK)，取本期报表原值",
        "source_tables": ["balance_sheet"], "unit": "股",
        "desc_zh": ("PIT 期末股本。注意：表达式取数时合并层优先日频 total_mv/raw_close"
                    "（当日真实股数，比最近一次公告的期末值新），本指标只在面板列缺失时兜底。"),
        "desc_en": ("Period-end share capital (PIT). The merge layer prefers daily total_mv/raw_close "
                    "and only falls back to this when the panel column is missing."),
    },
}

# ─── 日频派生（kind=daily_derived）：公式对照 fundamental_data.derive_valuation_fields ───
_DAILY_META: dict[str, dict[str, Any]] = {
    "pe": {
        "formula": ("优先日频面板列 pe_ttm；缺失才 raw_close × total_share / max(net_profit_ttm, 0)"
                    "；负净利/零价 → NaN"),
        "source_tables": ["mirror:pe_ttm", "mirror:total_mv", "mirror:raw_close", "pit:net_profit_ttm"],
        "unit": _T,
        "desc_zh": "市盈率（TTM 净利口径）。不进 PIT 请求、不进 PIT missing，无覆盖率概念。",
        "desc_en": "PE (TTM). Not a PIT panel indicator; derived at read time.",
    },
    "pb": {
        "formula": "优先日频面板列 pb；缺失才 raw_close × total_share / equity(>0)；零权益 → NaN",
        "source_tables": ["mirror:pb", "mirror:total_mv", "mirror:raw_close", "pit:equity"],
        "unit": _T,
        "desc_zh": "市净率。日频派生，非 PIT 长表指标。",
        "desc_en": "PB; daily-derived, not a PIT panel indicator.",
    },
    "ps": {
        "formula": "日频面板市值 total_mv / max(revenue_ttm, 0)；负营收 → NaN",
        "source_tables": ["mirror:total_mv", "pit:revenue_ttm"],
        "unit": _T,
        "desc_zh": "市销率；分母是 PIT 的 TTM 营收，与 baostock close×total_share/revenue 不同源。",
        "desc_en": "PS using panel market cap over PIT TTM revenue.",
    },
    "dividend_yield": {
        "formula": "PIT dps_ttm / raw_close（不复权收盘，仅 >0 有效）",
        "source_tables": ["pit:dps_ttm", "mirror:raw_close"],
        "unit": _R,
        "desc_zh": "股息率。日频派生：分子是 PIT 分红，分母是当日不复权收盘价。",
        "desc_en": "Dividend yield = PIT dps_ttm over raw close.",
    },
}


def _reverse_aliases() -> dict[str, list[str]]:
    """由 PIT_INDICATOR_ALIASES 反向推导「引擎字段名 → 面板指标」的别名（不手抄，避免漂移）。"""
    from .pit_fundamentals import PIT_INDICATOR_ALIASES

    out: dict[str, list[str]] = {}
    for engine_name, targets in PIT_INDICATOR_ALIASES.items():
        for indicator in targets:
            if engine_name != indicator:
                out.setdefault(indicator, []).append(engine_name)
    # 日频派生的来源列名也当作可检索别名（pe ← pe_ttm 列、pb ← pb 列）
    out.setdefault("pe", []).append("pe_ttm")
    for name in out:
        out[name] = sorted(set(out[name]))
    return out


def _build_indicator_meta() -> dict[str, dict[str, Any]]:
    aliases = _reverse_aliases()
    meta: dict[str, dict[str, Any]] = {}
    for name, (_, source_tables) in INDICATORS.items():
        static = _STATIC_META[name]
        meta[name] = {
            "name": name,
            "category": CATEGORY_ASSIGNMENT[name],
            "kind": "pit",
            "formula": static["formula"],
            "source_tables": sorted(source_tables),
            "unit": static["unit"],
            "aliases": aliases.get(name, []),
            "description": {"zh": static["desc_zh"], "en": static["desc_en"]},
        }
    for name in DAILY_DERIVED_FIELDS:
        static = _DAILY_META[name]
        meta[name] = {
            "name": name,
            "category": "valuation",
            "kind": "daily_derived",
            "formula": static["formula"],
            "source_tables": list(static["source_tables"]),
            "unit": static["unit"],
            "aliases": aliases.get(name, []),
            "description": {"zh": static["desc_zh"], "en": static["desc_en"]},
        }
    return meta


INDICATOR_META: dict[str, dict[str, Any]] = _build_indicator_meta()


def resolve_category(value: str | None) -> str | None:
    """把 `category` 查询参数解析成分类 id（接受 id 或中文标签）；无法识别 → None。"""
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if raw in CATEGORY_IDS:
        return raw
    for cid, blob in CATEGORIES.items():
        if raw in (blob["label_zh"], blob["label_en"]):
            return cid
    return None


def catalog_entries() -> list[dict[str, Any]]:
    """全部指标目录条目（静态契约，不含覆盖率）。"""
    return [dict(entry) for entry in INDICATOR_META.values()]


def missing_from_catalog() -> list[str]:
    """INDICATORS 里没被目录覆盖的名字（测试断言恒为空）。"""
    return sorted(set(INDICATORS) - set(INDICATOR_META))


def coverage_from_meta(blob: dict | None) -> dict[str, Any]:
    """meta.json 的每指标 blob → 目录 coverage 小节（口径与 tools/inventory.py 一致）。"""
    periods = (blob or {}).get("periods") or {}
    usable_periods = [p for p, e in periods.items() if isinstance(e, dict) and e.get("usable")]
    latest = max(periods) if periods else None
    latest_entry = periods.get(latest) if latest else None
    return {
        "periods": len(periods),
        "usable_periods": len(usable_periods),
        "latest_period": latest,
        "latest_coverage": (latest_entry or {}).get("coverage"),
        "latest_financial_coverage": (latest_entry or {}).get("financial_coverage"),
    }


def valuation_daily_doc() -> dict[str, Any]:
    """pe/pb/ps/dividend_yield 的来源与 raw_close 口径说明（页面直接展示）。"""
    return {
        "fields": list(DAILY_DERIVED_FIELDS),
        "deriver": "quantgpt/fundamental_data.py::derive_valuation_fields（合并层，只算不取数）",
        "raw_close": {
            "zh": ("raw_close = stockdb 镜像的不复权收盘价，仅 >0 参与分母。用前复权价会把估值指标"
                   "系统性算低，所以派生一律用不复权口径。"),
            "en": ("raw_close is the unadjusted close from the stockdb mirror; only values > 0 are used "
                   "as denominators. Adjusted prices would systematically understate valuation."),
        },
        "sources": {
            "pe": {"zh": _DAILY_META["pe"]["desc_zh"], "en": _DAILY_META["pe"]["desc_en"],
                   "primary": "mirror:pe_ttm", "fallback": "mirror:raw_close × mirror:total_mv / pit:net_profit_ttm"},
            "pb": {"zh": _DAILY_META["pb"]["desc_zh"], "en": _DAILY_META["pb"]["desc_en"],
                   "primary": "mirror:pb", "fallback": "mirror:raw_close × mirror:total_mv / pit:equity"},
            "ps": {"zh": _DAILY_META["ps"]["desc_zh"], "en": _DAILY_META["ps"]["desc_en"],
                   "primary": "mirror:total_mv / pit:revenue_ttm", "fallback": None},
            "dividend_yield": {"zh": _DAILY_META["dividend_yield"]["desc_zh"],
                               "en": _DAILY_META["dividend_yield"]["desc_en"],
                               "primary": "pit:dps_ttm / mirror:raw_close", "fallback": None},
        },
        "pit_panel_note": {
            "zh": "这些字段不进 PIT 请求、不进 PIT missing，也没有逐期覆盖率（面板里没有它们的行）。",
            "en": "These fields never enter PIT requests or PIT missing-stats and have no per-period coverage.",
        },
    }


def build_catalog_payload(meta_indicators: dict[str, Any] | None, *, category: str | None = None,
                         available: bool = True, reason: str | None = None) -> dict[str, Any]:
    """组装 /api/v1/pit/catalog 响应体（四组 + 逐指标 coverage）。"""
    groups: dict[str, list[dict[str, Any]]] = {cid: [] for cid in CATEGORY_IDS}
    entries = sorted(catalog_entries(), key=lambda e: (CATEGORY_IDS.index(e["category"]), e["name"]))
    for entry in entries:
        if category and entry["category"] != category:
            continue
        if entry["kind"] == "pit":
            coverage = coverage_from_meta((meta_indicators or {}).get(entry["name"]))
            usable = bool(coverage["usable_periods"] > 0) if meta_indicators is not None else False
        else:
            coverage = {"periods": 0, "usable_periods": 0, "latest_period": None,
                        "latest_coverage": None, "latest_financial_coverage": None}
            usable = True  # 合并层读时派生，可用性取决于镜像列是否齐（见 valuation_daily）
        entry["coverage"] = coverage
        entry["usable"] = usable
        groups[entry["category"]].append(entry)

    included = [e for cid, items in groups.items() for e in items]
    categories_payload = [
        {
            "id": cid,
            "label": {"zh": blob["label_zh"], "en": blob["label_en"]},
            "note": {"zh": blob["note_zh"], "en": blob["note_en"]},
            "indicator_count": len(groups[cid]),
            "indicators": groups[cid],
        }
        for cid, blob in CATEGORIES.items()
        if category is None or cid == category
    ]
    return {
        "available": available,
        "reason": reason,
        "schema_version": SCHEMA_VERSION,
        "coverage_source": "fundamentals_pit/meta.json（每指标每报告期真实覆盖率）" if meta_indicators else "meta.json 缺失：coverage 均为空",
        "categories": categories_payload,
        "totals": {
            "categories": len(categories_payload),
            "indicators": len(included),
            "pit": sum(1 for e in included if e["kind"] == "pit"),
            "daily_derived": sum(1 for e in included if e["kind"] == "daily_derived"),
        },
        "missing_coverage_from_meta": sorted(
            name for name, meta in INDICATOR_META.items()
            if meta["kind"] == "pit" and meta_indicators and name not in meta_indicators
        ),
        "valuation_daily": valuation_daily_doc(),
        "missing_semantics": {
            "zh": ("源表缺字段 → 该值 NaN（不补 0/均值）；某期覆盖 <60% → meta usable=false（lenient 仍保留 NaN，"
                   "strict 剔期）；整表无公告 → 不生成行。详见 data-health 与 PIT 文档。"),
            "en": ("Missing source fields yield NaN (never zero-filled); periods below 60% coverage are marked "
                   "usable=false; whole-table absence yields no rows."),
        },
    }
