"""T13 报告文案本地化 —— QuantStats HTML → 中文（en 路径原样返回）。

设计要点：
  1. **语言只有一个口径**：:func:`normalize_lang` 把 ``zh-CN``/``en-US``/大小写/空白归一成
     ``zh`` 或 ``en``，缺省 **zh**（界面默认语言）。API、任务参数、报告渲染共用它。
  2. **标题表**：:func:`report_title` 是唯一出标题的地方，route/iteration/composite 不再各自写死。
  3. **只改文案，不改数字**：替换严格限定在「表格首列标签」「章节标题」「副标题片段」「日期区间」，
     数值单元格原样保留 —— 测试直接比对 zh/en 两份报告的数值序列。
  4. **缩写保留**：IC/IR/Sharpe/Sortino/Alpha/Beta/Omega/Calmar… 在
     :data:`KEEP_ENGLISH_LABELS` 里显式声明「刻意保留英文」，不算未命中。
  5. **未命中项要留痕**：命中不到的英文标签保留英文，并追加写 ``logs/report_i18n_missing.log``
     （可用 ``QUANTGPT_REPORT_I18N_LOG`` 重定向），覆盖率可被审计而不是靠感觉。

已知边界（不改）：QuantStats 图表**内部**的英文小标题（"Cumulative Returns" 之类）是 matplotlib
画进 SVG 的字形，HTML 里不存在可替换的文本；本地化只能覆盖 HTML 层文案与图表数据系列名。
"""

from __future__ import annotations

import html as _html
import logging
import os
import re
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

VALID_LANGS: tuple[str, ...] = ("zh", "en")
DEFAULT_LANG = "zh"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MISSING_LOG_NAME = "report_i18n_missing.log"

# ---- 语言归一 ---------------------------------------------------------------

#: 允许的语言取值：只有 zh / en 两种界面语言，区域变体必须逐条列出（zh-TW 不静默当简体）。
_LANG_ALIASES = {
    "zh": "zh", "zh-cn": "zh", "zh_cn": "zh", "zh-hans": "zh", "zh-hans-cn": "zh", "zh-sg": "zh",
    "en": "en", "en-us": "en", "en_us": "en", "en-gb": "en", "en_gb": "en", "en-au": "en",
}


def normalize_lang(lang: str | None) -> str:
    """``None``/空 → ``zh``；``zh-CN``/``EN `` → 规范值；其它语言 → ``ValueError``。

    刻意**不静默兜底**：未知语言（比如拼错的 ``"chinese2"``）必须冒出来，
    否则任务会悄悄用错语言渲染，事后没人能发现。
    """
    if lang is None:
        return DEFAULT_LANG
    raw = str(lang).strip().lower()
    if not raw:
        return DEFAULT_LANG
    if raw in _LANG_ALIASES:
        return _LANG_ALIASES[raw]
    # 只接受「语言码」形态：字母，语言码后可接 -/_ 加区域
    m = re.fullmatch(r"([a-z]{2,4})(?:[-_]([a-z]{2,4}))?", raw)
    if m:
        if raw in _LANG_ALIASES:
            return _LANG_ALIASES[raw]
        if m.group(2) is None and m.group(1) in VALID_LANGS:
            return m.group(1)
    raise ValueError(f"lang 必须是 {'/'.join(VALID_LANGS)}（当前: {lang!r}）")


# ---- 报告标题 --------------------------------------------------------------

REPORT_TITLES: dict[str, dict[str, str]] = {
    "long_short": {"zh": "因子多空回测报告", "en": "Factor Long-Short Backtest"},
    "top_group": {"zh": "因子分组回测报告", "en": "Factor Top-Group Backtest"},
    "composite": {"zh": "多因子组合回测报告", "en": "Composite Factor Backtest"},
}

# 旧调用点里的英文标题 → 同一张表（保证 en 路径逐字不变）
LEGACY_EN_TITLES = {title["en"]: kind for kind, title in REPORT_TITLES.items()}


def report_title(kind: str = "long_short", lang: str | None = None) -> str:
    """按语言取报告标题。``kind`` 见 :data:`REPORT_TITLES`（long_short/top_group/composite）。"""
    key = str(kind).strip().lower()
    if key not in REPORT_TITLES:
        raise ValueError(f"未知报告类型: {kind!r}（可用 {sorted(REPORT_TITLES)}）")
    return REPORT_TITLES[key][normalize_lang(lang)]


def report_series_names(lang: str | None = None) -> tuple[str, str]:
    """图表/表格里的两条系列名 (strategy, benchmark)：zh 用中文，en 保持原文。"""
    if normalize_lang(lang) == "zh":
        return "策略", "基准"
    return "Strategy", "Benchmark"


# ---- 文案表 ---------------------------------------------------------------

ZH_SECTION_LABELS: dict[str, str] = {
    "Key Performance Metrics": "关键绩效指标",
    "EOY Returns vs Benchmark": "年度收益 vs 基准",
    "Worst 10 Drawdowns": "最大 10 次回撤",
    "Yearly Returns": "年度收益",
    "Drawdown Details": "回撤明细",
    "Monthly Returns": "月度收益",
}

ZH_METRIC_LABELS: dict[str, str] = {
    # 表格骨架
    "Metric": "指标",
    "Strategy": "策略",
    "Benchmark": "基准",
    "Year": "年份",
    "Started": "开始日期",
    "Recovered": "恢复日期",
    "Drawdown": "回撤",
    "Days": "天数",
    "Multiplier": "倍数",
    "Won": "是否跑赢",
    # 收益类
    "Cumulative Return": "累计收益",
    "CAGR": "年化收益率（CAGR）",
    "CAGR﹪": "年化收益率（CAGR）",
    "Risk-Adjusted Return": "风险调整收益",
    "Expected Daily": "期望日收益",
    "Expected Monthly": "期望月收益",
    "Expected Yearly": "期望年收益",
    "Avg. Return": "平均收益",
    "Avg. Win": "平均盈利",
    "Avg. Loss": "平均亏损",
    "Best Day": "最佳单日",
    "Worst Day": "最差单日",
    "Best Month": "最佳单月",
    "Worst Month": "最差单月",
    "Best Year": "最佳单年",
    "Worst Year": "最差单年",
    "Win Rate": "胜率",
    "Win Days": "盈利日占比",
    "Win Month": "盈利月占比",
    "Win Quarter": "盈利季占比",
    "Win Year": "盈利年占比",
    "Time in Market": "在场时间",
    "Risk-Free Rate": "无风险利率",
    # 风险/回撤类
    "Max Drawdown": "最大回撤",
    "Max DD Date": "最大回撤日期",
    "Max DD Period Start": "最大回撤区间开始",
    "Max DD Period End": "最大回撤区间结束",
    "Longest DD Days": "最长回撤天数",
    "Avg. Drawdown": "平均回撤",
    "Avg. Drawdown Days": "平均回撤天数",
    "Volatility": "波动率",
    "Volatility (ann.)": "年化波动率",
    "Standard Deviation": "标准差",
    "Daily Value-at-Risk": "日度在险价值（VaR）",
    "Value-at-Risk (cVaR)": "在险价值（VaR）",
    "Expected Shortfall (cVaR)": "期望损失（CVaR）",
    "Risk of Ruin": "破产风险",
    "Ulcer Index": "溃疡指数（Ulcer）",
    "Ulcer Performance Index": "溃疡表现指数",
    "Skew": "偏度",
    "Kurtosis": "峰度",
    # 比率类（缩写保留英文）
    "Sharpe Ratio": "Sharpe 比率",
    "Prob. Sharpe Ratio": "夏普成立概率",
    "Information Ratio": "信息比率（IR）",
    "Recovery Factor": "恢复因子",
    "Profit Factor": "盈利因子",
    "Profit Ratio": "盈利占比",
    "Win/Loss Ratio": "盈亏比",
    "Payoff Ratio": "单次盈亏比",
    "Outlier Win Ratio": "异常盈利占比",
    "Outlier Loss Ratio": "异常亏损占比",
    "Tail Ratio": "尾部比率",
    "Gain/Pain Ratio": "收益/痛苦比（Gain/Pain）",
    "Gain/Pain (1M)": "收益/痛苦比（近 1 月）",
    "Risk-Return Ratio": "风险收益比",
    "Treynor Ratio": "特雷诺比率（Treynor）",
    "Kelly Criterion": "凯利公式（Kelly）",
    "Common Sense Ratio": "常识比率（CSR）",
    "Correlation": "相关性",
    "Smart Beta": "Smart Beta",
    "CPC Index": "CPC 指数",
    "Serenity Index": "宁静指数（Serenity）",
    "Max Consecutive Wins": "最长连续盈利次数",
    "Max Consecutive Losses": "最长连续亏损次数",
    "Avg. Up Month": "平均盈利月收益",
    "Avg. Down Month": "平均亏损月收益",
    "Avg. Up Year": "平均盈利年收益",
    "Avg. Down Year": "平均亏损年收益",
    # 区间行标签
    "YTD": "年初至今（YTD）",
    "MTD": "当月至今（MTD）",
    "QTD": "当季至今（QTD）",
    "All-time (ann.)": "成立以来（年化）",
    "All time (ann.)": "成立以来（年化）",
}

# 刻意保留英文的缩写类指标（用户明确要求：IC/IR/Sharpe 等不翻译）
KEEP_ENGLISH_LABELS: frozenset[str] = frozenset({
    "IC", "Rank IC", "IC IR", "IR", "Sharpe", "Sortino", "Sortino/√2", "Smart Sharpe",
    "Smart Sortino", "Smart Sortino/√2", "Prob. Sharpe", "Alpha", "Beta", "Omega",
    "Calmar", "VaR", "CVaR", "EOM VaR", "VaR/CVaR", "R^2", "R²", "ATR", "ITR",
    "Max DD", "Smart Beta", "QuantStats", "CAGR", "Kelly", "Ulcer", "Treynor", "Serenity",
})

ZH_SNIPPET_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (
        'Generated by <a href="http://quantstats.io" target="quantstats">QuantStats</a>',
        '由 <a href="http://quantstats.io" target="quantstats">QuantStats</a> 生成',
    ),
    ("Benchmark: ", "基准："),
    ("Benchmark:", "基准："),
    ("Periods/Year: ", "周期/年："),
    ("Periods/Year:", "周期/年："),
    ("RF: ", "无风险利率："),
    ("RF:", "无风险利率："),
    (" (Compounded)", "（复利累计）"),
    ("(Compounded)", "（复利累计）"),
    (" (matched dates)", "（日期已对齐）"),
)

#: 副标题里 "基准： 基准" 是同义重复（QuantStats 把标签名和取值都写出来），合并成一个。
_ZH_BENCHMARK_DUP_RE = re.compile(r"基准：\s*基准")

# ---- 覆盖率日志 -----------------------------------------------------------

def report_i18n_log_path() -> Path:
    """未命中标签日志路径：默认 ``<project>/logs/report_i18n_missing.log``，可用环境变量重定向。"""
    override = os.environ.get("QUANTGPT_REPORT_I18N_LOG", "").strip()
    if override:
        return Path(override)
    return _PROJECT_ROOT / "logs" / _MISSING_LOG_NAME


def record_unlocalized_labels(labels, lang: str, report: str = "") -> Path | None:
    """把「保留英文」的标签追加写日志（审计覆盖率用），返回日志路径。"""
    labels = [str(x) for x in labels if str(x).strip()]
    if not labels:
        return None
    path = report_i18n_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with path.open("a", encoding="utf-8") as fh:
        for label in labels:
            fh.write(f"{stamp} lang={lang} report={report or '-'} label={label}\n")
    logger.info("报告文案未本地化 %d 项（已记录 %s）", len(labels), path)
    return path


# ---- 标签匹配 -------------------------------------------------------------

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_LABEL_SHAPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,%/()\[\]{}&+\-√²﹪'^]*$")
_PURE_VALUE_RE = re.compile(r"^[\d.,%:\s/\-+]+$")
_YEAR_RE = re.compile(r"^\d{4}$")
_PERIOD_ROW_RE = re.compile(r"^(\d{1,2})\s*([MWYQ])$")
_PERIOD_ANN_RE = re.compile(r"^(\d{1,2})([MWYQ]) \(ann\.\)$")

_PERIOD_UNIT_ZH = {"M": "月", "W": "周", "Y": "年", "Q": "季"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def _looks_like_label(text: str) -> bool:
    """判断一个单元格/标题文本是不是「可本地化的标签」（数字、日期、年份都不是）。"""
    if not text or len(text) > 80:
        return False
    if _CJK_RE.search(text):
        return False
    if not re.search(r"[A-Za-z]", text):
        return False
    if _PURE_VALUE_RE.match(text) or _YEAR_RE.match(text):
        return False
    return bool(_LABEL_SHAPE_RE.match(text))


def _translate_label(text: str) -> str | None:
    """单个标签 → 中文；None = 没有译文（含刻意保留英文的缩写）。"""
    key = _norm(text)
    if key in KEEP_ENGLISH_LABELS:
        return None
    mapped = ZH_METRIC_LABELS.get(key) or ZH_SECTION_LABELS.get(key)
    if mapped:
        return mapped
    m = _PERIOD_ANN_RE.match(key)
    if m:
        return f"近 {m.group(1)} {_PERIOD_UNIT_ZH[m.group(2)]}（年化）"
    m = _PERIOD_ROW_RE.match(key)
    if m:
        return f"近 {m.group(1)} {_PERIOD_UNIT_ZH[m.group(2)]}（{m.group(1)}{m.group(2)}）"
    return None


def find_unlocalized_labels(html: str) -> list[str]:
    """扫描 HTML 里仍是英文的标签（表格首列 + 章节标题），返回去重后的原文列表。"""
    found: list[str] = []
    seen: set[str] = set()

    def _offer(text: str) -> None:
        plain = _norm(_html.unescape(re.sub(r"<.*?>", "", text)))
        if not _looks_like_label(plain):
            return
        if plain in KEEP_ENGLISH_LABELS:  # 刻意保留英文的缩写，不算未命中
            return
        if _translate_label(plain) is not None:
            return
        if plain in seen:
            return
        seen.add(plain)
        found.append(plain)

    for row in _ROW_RE.findall(html):
        first = _CELL_RE.search(row)
        if first:
            _offer(first.group(2))
    for heading in _HEADING_RE.findall(html):
        _offer(heading[1])
    return found


# ---- HTML 本地化 -----------------------------------------------------------

_ROW_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S | re.I)
_CELL_RE = re.compile(r"<t([hd])\b[^>]*>(.*?)</t\1>", re.S | re.I)
_HEADING_RE = re.compile(r"(<h[1-4]\b[^>]*>)(.*?)(</h[1-4]>)", re.S | re.I)
_DT_RE = re.compile(r"(<dt>)(.*?)(</dt>)", re.S | re.I)
_MONTH_RANGE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3}),\s*(\d{4})")


def _translate_row(row: str, unmapped: set[str]) -> str:
    """翻译一行里的标签单元格。

    - 首列：完整标签口径（表 + 区间行规则），没命中的记进未命中清单；
    - 其余列：只有**精确命中翻译表**的才改（数值、日期、年份一律不动）。
    """
    cells = list(_CELL_RE.finditer(row))
    if not cells:
        return row

    replacements: list[tuple[int, int, str]] = []
    for index, match in enumerate(cells):
        text = match.group(2)
        if "<" in text:  # 分隔行 / 富文本，不是标签
            continue
        plain = _norm(_html.unescape(text))
        if index == 0:
            if not _looks_like_label(plain):
                continue
            mapped = _translate_label(plain)
            if mapped is None:
                if plain not in KEEP_ENGLISH_LABELS:
                    unmapped.add(plain)
                continue
        else:
            mapped = ZH_METRIC_LABELS.get(plain) or ZH_SECTION_LABELS.get(plain)
            if mapped is None:
                continue
        if mapped != text:
            replacements.append((match.start(2), match.end(2), mapped))

    for start, end, mapped in reversed(replacements):
        row = row[:start] + mapped + row[end:]
    return row


def _translate_tables(html: str, unmapped: set[str]) -> str:
    return _ROW_RE.sub(lambda m: _translate_row(m.group(0), unmapped), html)


def _translate_headings(html: str, unmapped: set[str]) -> str:
    def _head(match):
        open_tag, inner, close_tag = match.group(1), match.group(2), match.group(3)
        if "<" in inner:  # 含标签（标题 + <dt> 日期区间 / 副标题链接）：交给专用规则
            return match.group(0)
        plain = _norm(_html.unescape(inner))
        if not _looks_like_label(plain):
            return match.group(0)
        mapped = _translate_label(plain)
        if mapped is None:
            unmapped.add(plain)
            return match.group(0)
        return open_tag + mapped + close_tag

    return _HEADING_RE.sub(_head, html)


def _translate_snippets(html: str) -> str:
    for src, dst in ZH_SNIPPET_REPLACEMENTS:
        if src in html:
            html = html.replace(src, dst)
    return _ZH_BENCHMARK_DUP_RE.sub("基准", html)


def _translate_date_range(html: str) -> str:
    """` 2 Jan, 2023 - 31 Dec, 2025` → `2023-01-02 ~ 2025-12-31`（中文报告不留英文月份）。"""

    def _dt(match):
        inner = match.group(2)

        def _date(m):
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y").strftime("%Y-%m-%d")
            except ValueError:
                return m.group(0)

        return match.group(1) + _MONTH_RANGE_RE.sub(_date, inner) + match.group(3)

    return _DT_RE.sub(_dt, html)


def localize_report_html(html: str, lang: str | None = None) -> str:
    """把 QuantStats HTML 报告本地化。``lang`` 非 zh 时**原样返回**（en 路径零改动）。"""
    normalized = normalize_lang(lang)
    if normalized != "zh":
        return html

    unmapped: set[str] = set()
    html = _translate_tables(html, unmapped)
    html = _translate_headings(html, unmapped)
    html = _translate_snippets(html)
    html = _translate_date_range(html)

    # 翻译过程中没命中的，加上一遍全量扫描（覆盖规则没触及的英文标签）
    missing = sorted(set(unmapped) | set(find_unlocalized_labels(html)))
    if missing:
        record_unlocalized_labels(missing, lang=normalized, report="render_report_html")
    return html
