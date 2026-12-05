import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";

type Lang = "zh" | "en";

const STORAGE_KEY = "quantgp…lang";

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
  page: { zh: "第", en: "Page" },
  page_suffix: { zh: "页", en: "" },
  m_ls_sharpe: { zh: "多空夏普", en: "L/S Sharpe" },
  m_ls_annual: { zh: "多空年化", en: "L/S Annual" },
  m_rank_ic: { zh: "Rank IC", en: "Rank IC" },
  m_ic_ir: { zh: "ICIR", en: "IC IR" },
  m_turnover: { zh: "换手率", en: "Turnover" },
  m_fitness: { zh: "适应度", en: "Fitness" },
  m_monotonicity: { zh: "单调性", en: "Monotonicity" },
  m_spread: { zh: "分组价差", en: "Spread" },
  m_wq_sharpe: { zh: "WQ 夏普", en: "WQ Sharpe" },
  m_wq_fitness: { zh: "WQ 适应度", en: "WQ Fitness" },
  m_wq_returns: { zh: "WQ 收益", en: "WQ Returns" },
  m_wq_rating: { zh: "WQ 评级", en: "WQ Rating" },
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
