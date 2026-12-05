import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";

type Lang = "zh" | "en";

const STORAGE_KEY = "quantgpt.lang";

// 研究总览(主页)与报告列表文案。新增文案在此登记 zh/en 两套。
const MESSAGES: Record<string, { zh: string; en: string }> = {
  // 主页顶部/语言切换
  lang_switch: { zh: "语言", en: "Language" },
  // 统计卡
  total_tasks: { zh: "任务总数", en: "Total Tasks" },
  completed: { zh: "已完成", en: "Completed" },
  running: { zh: "运行中", en: "Running" },
  failed: { zh: "失败", en: "Failed" },
  success_rate: { zh: "成功率", en: "Success Rate" },
  rating_distribution: { zh: "评级分布", en: "Rating Distribution" },
  reset: { zh: "重置", en: "Reset" },
  // 过滤器
  filter_all: { zh: "全部", en: "ALL" },
  filter_completed: { zh: "已完成", en: "COMPLETED" },
  filter_running: { zh: "运行中", en: "RUNNING" },
  filter_failed: { zh: "失败", en: "FAILED" },
  filter_all_ratings: { zh: "全部评级", en: "ALL RATINGS" },
  filter_grade: { zh: "评级", en: "GRADE" },
  // T12 报告指标过滤（第二行）
  filter_metrics: { zh: "报告指标过滤", en: "REPORT METRICS" },
  filter_no_limit: { zh: "不限", en: "no limit" },
  filter_min_prefix: { zh: "≥", en: "≥" },
  filter_max_prefix: { zh: "≤", en: "≤" },
  filter_unit_pct: { zh: "%", en: "%" },
  filter_reset_metrics: { zh: "重置过滤", en: "Reset filters" },
  filter_hits: { zh: "命中", en: "Matched" },
  filter_total: { zh: "总数", en: "Total" },
  filter_bad_range: { zh: "%LABEL%：下限不能大于上限", en: "%LABEL%: minimum cannot be greater than maximum" },
  filter_status_label: { zh: "状态", en: "Status" },
  filter_status_all: { zh: "全部状态", en: "All statuses" },
  // 报告列表表格
  col_task_id: { zh: "任务 ID", en: "Task ID" },
  col_prompt: { zh: "研究指令", en: "Prompt" },
  col_expression: { zh: "因子表达式", en: "Expression" },
  col_tag: { zh: "标签", en: "Tag" },
  col_grade: { zh: "评级", en: "Grade" },
  col_status: { zh: "状态", en: "Status" },
  col_duration: { zh: "耗时", en: "Duration" },
  col_timestamp: { zh: "时间", en: "Timestamp" },
  no_tasks: { zh: "暂无研究任务", en: "No research tasks yet" },
  // 详情面板
  task_detail: { zh: "任务详情", en: "Task Detail" },
  key_metrics: { zh: "核心指标", en: "Key Metrics" },
  wq_simulation: { zh: "WQ BRAIN 模拟", en: "WQ BRAIN Simulation" },
  ai_analysis: { zh: "AI 分析", en: "AI Analysis" },
  conclusion: { zh: "结论：", en: "Conclusion: " },
  logic: { zh: "逻辑：", en: "Logic: " },
  guidance: { zh: "建议：", en: "Guidance: " },
  parameters: { zh: "回测参数", en: "Parameters" },
  // 指标标签（业界惯用语保留英文缩写）
  view_report: { zh: "查看完整报告", en: "View Full Report" },
  // 报告异步生成状态（report_status: generating / ready / failed）
  report_detail_title: { zh: "QuantStats 详细报告", en: "QuantStats Detailed Report" },
  download_report: { zh: "下载报告", en: "Download Report" },
  report_generating: { zh: "报告生成中…", en: "Report generating…" },
  report_generating_hint: { zh: "指标与评分已生成，报告渲染完成后自动出现", en: "Metrics and scoring are ready; the report appears once rendering finishes" },
  report_failed: { zh: "报告生成失败", en: "Report generation failed" },
  report_failed_hint: { zh: "指标与评分不受影响，可稍后重新运行报告", en: "Metrics and scoring are unaffected; the report can be regenerated later" },
  page: { zh: "第", en: "Page" },
  page_suffix: { zh: "页", en: "" },
  m_ls_sharpe: { zh: "多空夏普", en: "L/S Sharpe" },
  m_ls_annual: { zh: "多空年化", en: "L/S Annual" },
  m_rank_ic: { zh: "Rank IC", en: "Rank IC" },
  m_ic: { zh: "IC", en: "IC" },
  m_ic_ir: { zh: "ICIR", en: "IC IR" },
  m_turnover: { zh: "换手率", en: "Turnover" },
  m_max_drawdown: { zh: "最大回撤", en: "Max Drawdown" },
  m_score: { zh: "评分", en: "Score" },
  m_fitness: { zh: "适应度", en: "Fitness" },
  m_monotonicity: { zh: "单调性", en: "Monotonicity" },
  m_spread: { zh: "分组价差", en: "Spread" },
  m_wq_sharpe: { zh: "WQ 夏普", en: "WQ Sharpe" },
  m_wq_fitness: { zh: "WQ 适应度", en: "WQ Fitness" },
  m_wq_returns: { zh: "WQ 收益", en: "WQ Returns" },
  m_wq_rating: { zh: "WQ 评级", en: "WQ Rating" },
  // 数据健康页 v2（三源清单 / 同步状态 / 星耀↔stockdb 对账 / 异常与审计）
  dh_title: { zh: "数据健康", en: "Data Health" },
  dh_built_at: { zh: "镜像构建时间", en: "Built At" },
  dh_codes: { zh: "覆盖代码", en: "Codes Covered" },
  dh_rows: { zh: "总行数", en: "Total Rows" },
  dh_latest: { zh: "最新交易日", en: "Latest Date" },
  dh_anomaly_files: { zh: "异常文件", en: "Anomaly Files" },
  dh_missing: { zh: "快照缺失", en: "Missing vs Snapshot" },
  dh_reload: { zh: "刷新", en: "Refresh" },
  dh_run_audit: { zh: "重新运行审计", en: "Re-run Audit" },
  dh_loading: { zh: "加载中…", en: "Loading…" },
  dh_ok: { zh: "正常", en: "OK" },
  dh_none: { zh: "无", en: "None" },
  dh_generated_at: { zh: "生成时间", en: "Generated" },
  dh_cache_age: { zh: "缓存年龄", en: "Cache Age" },
  // 通用状态徽章
  dh_available: { zh: "可用", en: "Available" },
  dh_unavailable: { zh: "不可用", en: "Unavailable" },
  dh_online: { zh: "在线", en: "Online" },
  dh_offline: { zh: "离线", en: "Offline" },
  dh_frozen: { zh: "冻结中", en: "Frozen" },
  dh_not_frozen: { zh: "未冻结", en: "Not Frozen" },
  // 数据源区块
  dh_sources: { zh: "数据源清单", en: "Data Sources" },
  dh_src_stockdb: { zh: "stockdb 本地镜像", en: "stockdb Local Mirror" },
  dh_src_xingyao: { zh: "星耀服务", en: "Xingyao Service" },
  dh_src_baostock: { zh: "baostock 备用源", en: "baostock Backup" },
  dh_role_stockdb: { zh: "本地权威源：日K 全历史 + 复权表，研究热路径只读 parquet", en: "Local source of truth: full daily history + adjustment tables, read-only parquet on the research hot path" },
  dh_role_xingyao: { zh: "基本面 / 指数成分 / 基准 + 60 分钟主源；日K 仅用于与镜像对账", en: "Fundamentals / index constituents / benchmarks + primary 60-minute source; daily bars only for mirror reconciliation" },
  dh_role_baostock: { zh: "低配额备用源，必须经 baostock_guard 调用", en: "Low-quota backup source, must go through baostock_guard" },
  // 数据集分组
  dh_ds_meta: { zh: "镜像元数据", en: "Mirror Meta" },
  dh_ds_daily: { zh: "日K", en: "Daily Bars" },
  dh_ds_panel: { zh: "年度面板", en: "Yearly Panel" },
  dh_ds_minute: { zh: "分钟线", en: "Minute Bars" },
  dh_ds_adjust: { zh: "复权口径", en: "Adjustment" },
  dh_ds_missing: { zh: "快照缺失", en: "Missing vs Snapshot" },
  dh_ds_health: { zh: "服务健康", en: "Service Health" },
  dh_ds_60m: { zh: "60 分钟", en: "60-Minute Bars" },
  dh_ds_index: { zh: "指数成分", en: "Index Constituents" },
  dh_ds_benchmark: { zh: "基准指数", en: "Benchmarks" },
  dh_ds_financials: { zh: "财报表", en: "Financial Statements" },
  dh_ds_pit: { zh: "PIT 基本面面板", en: "Point-in-Time Fundamentals Panel" },
  dh_ds_snapshot: { zh: "基本面快照", en: "Fundamentals Snapshots" },
  // 字段标签
  dh_f_built_at: { zh: "构建时间", en: "Built At" },
  dh_f_age: { zh: "距今", en: "Age" },
  dh_f_files: { zh: "文件数", en: "Files" },
  dh_f_rows: { zh: "行数", en: "Rows" },
  dh_f_mode: { zh: "构建模式", en: "Build Mode" },
  dh_f_range: { zh: "起止区间", en: "Range" },
  dh_f_latest: { zh: "最新日期", en: "Latest Date" },
  dh_f_codes_with_data: { zh: "有数据代码数", en: "Codes With Data" },
  dh_f_years: { zh: "覆盖年份", en: "Years Covered" },
  dh_f_count: { zh: "数量", en: "Count" },
  dh_f_reason: { zh: "原因", en: "Reason" },
  dh_f_by_design: { zh: "按设计不提供", en: "By Design" },
  dh_f_method: { zh: "复权方式", en: "Method" },
  dh_f_columns: { zh: "复权字段", en: "Columns" },
  dh_f_records: { zh: "记录数", en: "Records" },
  dh_f_current: { zh: "当前成分数", en: "Current Members" },
  dh_f_indate_range: { zh: "在册区间", en: "Indate Range" },
  dh_f_base_url: { zh: "服务地址", en: "Base URL" },
  dh_f_latency: { zh: "探测延迟", en: "Probe Latency" },
  dh_f_last_probe: { zh: "最近探测", en: "Last Probe" },
  dh_f_first: { zh: "首条", en: "First" },
  dh_f_last: { zh: "末条", en: "Last" },
  dh_f_windows: { zh: "已落窗口数", en: "Windows Stored" },
  dh_f_batches: { zh: "批次 完成/失败", en: "Batches Done/Failed" },
  dh_f_indicators: { zh: "指标数", en: "Indicators" },
  dh_f_periods_total: { zh: "期次总数", en: "Periods Total" },
  dh_f_periods_usable: { zh: "可用期次", en: "Periods Usable" },
  dh_f_window: { zh: "面板窗口", en: "Panel Window" },
  dh_f_date: { zh: "统计日", en: "As Of Date" },
  dh_f_used: { zh: "已用调用", en: "Calls Used" },
  dh_f_remaining: { zh: "剩余调用", en: "Calls Remaining" },
  dh_f_blocked_now: { zh: "当前冻结", en: "Currently Frozen" },
  dh_f_blocked_until: { zh: "冻结至", en: "Frozen Until" },
  dh_f_year_blacklist: { zh: "年度黑名单事件", en: "Year Blacklist Events" },
  // 同步状态区块
  dh_sync: { zh: "同步状态", en: "Sync Status" },
  dh_sync_expected: { zh: "计划时间", en: "Expected Schedule" },
  dh_sync_not_run: { zh: "未运行", en: "Not Run" },
  dh_sync_run: { zh: "已运行", en: "Ran" },
  dh_sync_step_failed: { zh: "有失败步骤", en: "Steps Failed" },
  dh_sync_orchestration: { zh: "编排状态", en: "Orchestration" },
  dh_sync_status_file: { zh: "状态文件", en: "Status File" },
  dh_sync_ran_at: { zh: "运行时间", en: "Ran At" },
  dh_sync_date: { zh: "数据日期", en: "Data Date" },
  dh_sync_duration: { zh: "耗时", en: "Duration" },
  dh_sync_failed_steps: { zh: "失败步骤", en: "Failed Steps" },
  dh_sync_steps: { zh: "步骤明细", en: "Steps" },
  dh_sync_step_name: { zh: "步骤", en: "Step" },
  dh_sync_mirror: { zh: "镜像新鲜度", en: "Mirror Freshness" },
  dh_sync_60m: { zh: "星耀 60m 新鲜度", en: "Xingyao 60m Freshness" },
  dh_sync_quota: { zh: "baostock 配额", en: "baostock Quota" },
  // 星耀 ↔ stockdb 对账区块
  dh_compare: { zh: "星耀 ↔ stockdb 对账", en: "Xingyao ↔ stockdb Reconciliation" },
  dh_compare_desc: { zh: "同一交易日两侧均取不复权 close/volume/amount，正常应≈0；>1% 需排查", en: "Both sides use unadjusted close/volume/amount for the same trading day; expected ≈ 0, anything > 1% needs investigation" },
  dh_compare_date: { zh: "对账日期", en: "Date" },
  dh_compare_sample: { zh: "抽样代码数", en: "Sample Size" },
  dh_compare_run: { zh: "开始对账", en: "Run Comparison" },
  dh_compare_bad_date: { zh: "对账日期需为 YYYYMMDD（8 位）", en: "Comparison date must be YYYYMMDD (8 digits)" },
  dh_compare_unavailable: { zh: "对账不可用", en: "Comparison unavailable" },
  dh_compare_close: { zh: "收盘价", en: "Close" },
  dh_compare_volume: { zh: "成交量", en: "Volume" },
  dh_compare_amount: { zh: "成交额", en: "Amount" },
  dh_compare_n: { zh: "可对账样本", en: "Comparable Samples" },
  dh_compare_requested: { zh: "请求代码数", en: "Codes Requested" },
  dh_compare_returned: { zh: "返回代码数", en: "Codes Returned" },
  dh_compare_skip_no_xingyao: { zh: "跳过·星耀无行", en: "Skipped · No Xingyao Row" },
  dh_compare_skip_no_mirror: { zh: "跳过·镜像无行", en: "Skipped · No Mirror Row" },
  dh_compare_flagged: { zh: "超 1% 差异代码数", en: "Codes Over 1%" },
  dh_compare_within: { zh: "差异均在容差内", en: "All diffs within tolerance" },
  dh_compare_over: { zh: "存在超容差差异，需排查", en: "Diffs exceed tolerance — investigate" },
  dh_compare_cached: { zh: "结果来自缓存", en: "Served From Cache" },
  dh_diff_median: { zh: "中位差", en: "Median Diff" },
  dh_diff_p95: { zh: "P95 差", en: "P95 Diff" },
  dh_diff_max: { zh: "最大差", en: "Max Diff" },
  dh_diff_rows: { zh: "对比行数", en: "Rows Compared" },
  // 表格列
  dh_col_code: { zh: "代码", en: "Code" },
  dh_col_date: { zh: "日期", en: "Date" },
  dh_col_rows: { zh: "行数", en: "Rows" },
  dh_col_first: { zh: "首日", en: "First" },
  dh_col_viol: { zh: "违规数", en: "Violations" },
  dh_col_close: { zh: "收盘差", en: "Close Diff" },
  dh_col_volume: { zh: "量差", en: "Volume Diff" },
  dh_col_amount: { zh: "额差", en: "Amount Diff" },
  dh_col_max: { zh: "最大差", en: "Max Diff" },
  // 异常与覆盖细节
  dh_anomalies: { zh: "OHLC 异常明细", en: "OHLC Anomalies" },
  dh_first_year: { zh: "历史起点分布", en: "First-Year Distribution" },
  dh_short_history: { zh: "短历史代码（新股等）", en: "Short-History Codes" },
  // 单因子回测表单（T10：股票池/基准下拉与日期默认值）
  adv_title: { zh: "高级设置", en: "Advanced Settings" },
  adv_universe: { zh: "股票池", en: "Universe" },
  adv_benchmark: { zh: "基准指数", en: "Benchmark" },
  adv_start_date: { zh: "开始日期", en: "Start Date" },
  adv_end_date: { zh: "结束日期", en: "End Date" },
  adv_n_groups: { zh: "分组数量", en: "Groups" },
  adv_holding_period: { zh: "持仓周期 (交易日)", en: "Holding Period (trading days)" },
  adv_neutralize_title: { zh: "因子中性化", en: "Factor Neutralization" },
  adv_neutralize_default: { zh: "（默认开启）", en: "(on by default)" },
  adv_no_industry: { zh: "取消行业中性", en: "Disable industry neutralization" },
  adv_no_cap: { zh: "取消市值中性", en: "Disable cap neutralization" },
  adv_neutralize_hint: {
    zh: "中性化可消除行业/市值偏暴露，获得更纯粹的因子 alpha",
    en: "Neutralization removes industry/cap exposure for a purer factor alpha",
  },
  univ_sz50: { zh: "上证50（50 只）", en: "SSE 50 (50 stocks)" },
  univ_hs300: { zh: "沪深300", en: "CSI 300" },
  univ_zz500: { zh: "中证500", en: "CSI 500" },
  univ_csi1000: { zh: "中证1000", en: "CSI 1000" },
  univ_csi2000: { zh: "中证2000（旧链路推导）", en: "CSI 2000 (legacy derivation)" },
  univ_small: { zh: "调试池（5 只蓝筹，最快）", en: "Debug pool (5 large caps, fastest)" },
  bench_sh000001: { zh: "上证指数（默认）", en: "SSE Composite (default)" },
  bench_sz50: { zh: "上证50", en: "SSE 50" },
  bench_hs300: { zh: "沪深300", en: "CSI 300" },
  bench_zz500: { zh: "中证500", en: "CSI 500" },
  bench_csi1000: { zh: "中证1000", en: "CSI 1000" },
  adv_min_start_note: {
    zh: "开始日期不早于 2014-01-01（因子研究下限）；结束日默认取本地最新数据日",
    en: "Start date cannot be earlier than 2014-01-01 (research floor); end date defaults to the latest local data date",
  },
  adv_range_long: {
    zh: "区间 %YEARS% 年：取数与验证层耗时随区间线性增长，全区间单因子可能需要数十秒（不影响提交）",
    en: "%YEARS%-year range: data loading and validation grow with the window; a full-range single factor may take tens of seconds (submission is not blocked)",
  },
  adv_dates_unavailable: {
    zh: "未能读取数据健康接口，已回退为 2014-01-01 → 今天",
    en: "Data-health endpoint unavailable; fell back to 2014-01-01 → today",
  },
  // 顶部 Tab
  tab_dashboard: { zh: "研究总览", en: "Research Overview" },
  tab_backtest: { zh: "单因子回测", en: "Single Factor" },
  tab_composite: { zh: "多因子组合", en: "Composite" },
  tab_comparison: { zh: "因子对比", en: "Comparison" },
  tab_factors: { zh: "因子库", en: "Factor Library" },
  tab_health: { zh: "数据健康", en: "Data Health" },

  // ─── T11 因子库：分类、浏览、搜索、新建、管理、报告关联 ───
  cat_all: { zh: "全部", en: "All" },
  cat_momentum: { zh: "动量", en: "Momentum" },
  cat_reversal: { zh: "反转", en: "Reversal" },
  cat_volatility: { zh: "波动率", en: "Volatility" },
  cat_volume_price: { zh: "量价", en: "Volume & Price" },
  cat_fundamental: { zh: "基本面", en: "Fundamental" },
  cat_custom: { zh: "自定义", en: "Custom" },
  cat_source_auto: { zh: "自动推断", en: "auto-inferred" },
  cat_source_manual: { zh: "已手动归类", en: "manually set" },
  fl_search_placeholder: { zh: "搜索名称 / 表达式 / 备注", en: "Search name / expression / note" },
  fl_new_factor: { zh: "新建因子", en: "New Factor" },
  fl_create: { zh: "创建", en: "Create" },
  fl_cancel: { zh: "取消", en: "Cancel" },
  fl_save: { zh: "保存", en: "Save" },
  fl_edit: { zh: "编辑", en: "Edit" },
  fl_delete: { zh: "删除", en: "Delete" },
  fl_delete_confirm: { zh: "确定删除该因子？关联的报告关联也会删除。", en: "Delete this factor? Its report links will be removed too." },
  fl_details: { zh: "详情", en: "Details" },
  fl_hide_details: { zh: "收起", en: "Hide" },
  fl_reports: { zh: "关联报告", en: "Linked reports" },
  fl_no_reports: { zh: "尚未关联报告", en: "No linked report yet" },
  fl_open_report: { zh: "打开报告", en: "Open report" },
  fl_link_report: { zh: "关联任务报告", en: "Link a task report" },
  fl_link_task_id: { zh: "任务 ID", en: "Task ID" },
  fl_link_report_hint: { zh: "输入已完成任务的 ID，把它的报告关联到该因子", en: "Enter a completed task ID to link its report to this factor" },
  fl_name: { zh: "名称", en: "Name" },
  fl_name_placeholder: { zh: "给因子起个名字（可留空，默认用表达式）", en: "Name the factor (optional; defaults to the expression)" },
  fl_expression: { zh: "表达式", en: "Expression" },
  fl_note: { zh: "备注", en: "Note" },
  fl_tags: { zh: "标签（逗号分隔）", en: "Tags (comma separated)" },
  fl_category: { zh: "分类", en: "Category" },
  fl_category_auto: { zh: "自动推断", en: "Auto-inferred" },
  fl_auto_hint: { zh: "自动推断：%CATEGORY%（置信度 %CONFIDENCE%）", en: "Auto-inferred: %CATEGORY% (confidence %CONFIDENCE%)" },
  fl_count: { zh: "%COUNT% 个因子", en: "%COUNT% factors" },
  fl_empty: { zh: "因子库为空", en: "The factor library is empty" },
  fl_empty_hint: { zh: "可以从「单因子回测」收藏因子，也可以在这里手动新建", en: "Save factors from Single Factor backtest, or create one here" },
  fl_empty_category: { zh: "该分类下没有因子", en: "No factors in this category" },
  fl_loading: { zh: "加载中…", en: "Loading…" },
  fl_fetch_failed: { zh: "读取因子库失败：%REASON%", en: "Failed to load the library: %REASON%" },
  fl_created: { zh: "已创建因子", en: "Factor created" },
  fl_create_failed: { zh: "新建失败：%REASON%", en: "Create failed: %REASON%" },
  fl_updated: { zh: "已更新", en: "Saved" },
  fl_update_failed: { zh: "更新失败：%REASON%", en: "Update failed: %REASON%" },
  fl_delete_failed: { zh: "删除失败：%REASON%", en: "Delete failed: %REASON%" },
  fl_linked: { zh: "已关联报告", en: "Report linked" },
  fl_link_failed: { zh: "关联失败：%REASON%", en: "Link failed: %REASON%" },
  fl_expression_required: { zh: "表达式不能为空", en: "Expression is required" },
  // 回测页「从因子库导入」
  import_title: { zh: "从因子库导入", en: "Import from factor library" },
  import_category: { zh: "按分类筛选", en: "Filter by category" },
  import_pick: { zh: "选择因子填入表达式", en: "Pick a factor to fill the expression" },
  import_load: { zh: "导入", en: "Import" },
  import_empty: { zh: "该分类下没有已收藏的因子", en: "No saved factors in this category" },
  // 研究总览任务详情的「保存因子」
  save_factor: { zh: "保存因子", en: "Save Factor" },
  saving_factor: { zh: "保存中…", en: "Saving…" },
  saved_factor_ok: { zh: "已保存到因子库，分类：%CATEGORY%", en: "Saved to the factor library, category: %CATEGORY%" },
  saved_factor_exists: { zh: "该因子已在因子库中", en: "This factor is already in the library" },
  saved_factor_failed: { zh: "保存失败：%REASON%", en: "Save failed: %REASON%" },
};

interface LangCtx {
  lang: Lang;
  setLang: (l: Lang) => void;
  t: (key: string) => string;
}

const Ctx = createContext<LangCtx>({
  lang: "zh",
  setLang: () => {},
  t: (k) => MESSAGES[k]?.zh ?? k,
});

export function LangProvider({ children }: { children: React.ReactNode }) {
  const [lang, setLangState] = useState<Lang>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved === "en" || saved === "zh") return saved;
    } catch { /* ignore */ }
    return "zh"; // 默认中文
  });

  useEffect(() => {
    try { localStorage.setItem(STORAGE_KEY, lang); } catch { /* ignore */ }
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  }, [lang]);

  const setLang = useCallback((l: Lang) => setLangState(l), []);
  const t = useCallback(
    (key: string) => MESSAGES[key]?.[lang] ?? MESSAGES[key]?.zh ?? key,
    [lang]
  );

  const value = useMemo(() => ({ lang, setLang, t }), [lang, setLang, t]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useLang() {
  return useContext(Ctx);
}
