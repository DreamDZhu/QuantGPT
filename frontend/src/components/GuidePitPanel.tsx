import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Database, ExternalLink, RefreshCw } from "lucide-react";
import type { ReactNode } from "react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import CodeBlock from "./CodeBlock";
import { fetchSources } from "../api/dataHealth";
import type { Bi } from "../content/guideContent";
import { DASH, fmtDay, fmtInt, fmtText, uiTheme } from "../utils/uiTheme";

/**
 * 子页 2「PIT 面板」只读概览（T30）。
 * 数据只来自 GET /api/v1/data-health/sources 的 sources.xingyao.fundamentals_pit：
 * 行数 / 指标数 / 期次可用数 / 面板窗口 / 最后构建 / 覆盖率口径。
 * 码数、前视违规、增量水位当前接口不返回，照实标注（T31 的 /api/v1/pit/status 才接）。
 * 不提供任何重建按钮。
 */
const PIT_MAINT_NOW: Bi = {
  zh: [
    "# 现在实际存在的手动全量重建（单进程，约 65 分钟；会先备份 panel.parquet + meta.json）",
    "cd G:/ptrade/tools/QuantGPT",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --verify-only   # 只读校验，不重建",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --restore <backup_dir>",
  ].join("\n"),
  en: [
    "# the manual full rebuild that actually exists today (single process, ~65 min; backs up panel.parquet + meta.json first)",
    "cd G:/ptrade/tools/QuantGPT",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --verify-only   # read-only check, no rebuild",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --restore <backup_dir>",
  ].join("\n"),
};

const PIT_MAINT_PLANNED: Bi = {
  zh: [
    "# T33/T34 计划的维护入口（此刻还不存在，先写在这里对齐口径）",
    "python -m quantgpt.pit_maintenance --incremental",
    "python -m quantgpt.pit_maintenance --full",
    "python -m quantgpt.pit_maintenance --verify",
    "python -m quantgpt.pit_maintenance --restore <backup_dir>",
    "# MCP 侧同名工具（T31 起）：pit_status / pit_incremental / pit_full_rebuild",
  ].join("\n"),
  en: [
    "# the maintenance entry points planned for T33/T34 (they do not exist yet; listed here to fix the contract)",
    "python -m quantgpt.pit_maintenance --incremental",
    "python -m quantgpt.pit_maintenance --full",
    "python -m quantgpt.pit_maintenance --verify",
    "python -m quantgpt.pit_maintenance --restore <backup_dir>",
    "# matching MCP tools (from T31): pit_status / pit_incremental / pit_full_rebuild",
  ].join("\n"),
};

export default function GuidePitPanel() {
  const { isDark } = useColorMode();
  const { t, lang } = useLang();
  const th = uiTheme(isDark);
  const pick = (b: Bi) => (lang === "en" ? b.en : b.zh);

  const [sources, setSources] = useState<Awaited<ReturnType<typeof fetchSources>> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (refresh = false) => {
      setLoading(true);
      setError(null);
      try {
        setSources(await fetchSources(refresh));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    void load(false);
  }, [load]);

  const pit = sources?.sources?.xingyao?.fundamentals_pit;
  const meta = pit?.meta;

  const row = (label: string, value: ReactNode, warn = false) => (
    <div className={`flex items-baseline justify-between gap-3 py-[3px] ${th.divide}`}>
      <span className={`shrink-0 text-[11px] ${th.textSecondary}`}>{label}</span>
      <span className={`break-all text-right font-mono text-[11px] ${warn ? "text-amber-500" : th.textPrimary}`}>{value}</span>
    </div>
  );

  const badge = (ok: boolean) => (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
        ok
          ? isDark
            ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
            : "border-emerald-200 bg-emerald-50 text-emerald-700"
          : isDark
            ? "border-amber-500/30 bg-amber-500/10 text-amber-400"
            : "border-amber-200 bg-amber-50 text-amber-700"
      }`}
    >
      {ok ? <CheckCircle2 className="h-3 w-3" /> : <AlertTriangle className="h-3 w-3" />}
      {ok ? t("dh_available") : t("dh_unavailable")}
    </span>
  );

  const notExposed = (label: string) => (
    <div className="py-1">
      <div className="flex items-baseline justify-between gap-3">
        <span className={`text-[11px] ${th.textSecondary}`}>{label}</span>
        <span className={`text-[11px] ${th.textSecondary}`}>
          {DASH} · {t("guide_pit_not_exposed")}
        </span>
      </div>
    </div>
  );

  const heading = (text: string) => (
    <h2 className={`flex items-center gap-2 text-[15px] font-semibold ${th.textPrimary}`}>
      <Database className="h-4 w-4 text-indigo-500" />
      {text}
    </h2>
  );

  const subhead = (text: string) => (
    <h3 className={`mb-1 mt-5 border-b pb-1 text-[11px] font-semibold uppercase tracking-wider ${th.border} ${th.textSecondary}`}>
      {text}
    </h3>
  );

  const paragraph = (text: string) => <p className={`mt-2 text-[13px] leading-relaxed ${th.textSecondary}`}>{text}</p>;

  return (
    <div className="space-y-4">
      <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            {heading(t("guide_pit_title"))}
            {paragraph(t("guide_pit_source_note"))}
          </div>
          <button
            type="button"
            onClick={() => load(true)}
            disabled={loading}
            className={`inline-flex shrink-0 items-center gap-1 rounded border px-3 py-1.5 text-[11px] font-semibold ${th.border} ${
              isDark ? "text-gray-300 hover:bg-[#161b22]" : "text-gray-600 hover:bg-gray-50"
            } ${loading ? "opacity-50" : ""}`}
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            {t("dh_reload")}
          </button>
        </div>

        {error ? (
          <div className={`mt-4 rounded-lg border p-3 ${isDark ? "border-amber-500/30 bg-amber-500/10" : "border-amber-200 bg-amber-50"}`}>
            <p className={`text-[12px] font-medium ${isDark ? "text-amber-300" : "text-amber-700"}`}>
              {t("guide_pit_load_failed").replace("%REASON%", error)}
            </p>
          </div>
        ) : loading && !pit ? (
          <p className={`mt-4 text-[12px] ${th.textSecondary}`}>{t("dh_loading")}</p>
        ) : (
          <>
            <div className="mt-4 flex flex-wrap items-center gap-2">
              {badge(pit?.available === true)}
              {meta ? badge(meta.available === true) : null}
              <span className={`text-[11px] ${th.textSecondary}`}>
                {pit?.available !== true ? t("guide_pit_unavailable") : lang === "en" ? "meta.json present" : "meta.json 已就绪"}
              </span>
            </div>

            <div className="mt-3">
              {row(t("guide_pit_panel_rows"), fmtInt(pit?.panel_rows))}
              {row(t("dh_f_indicators"), fmtInt(meta?.indicator_count))}
              {row(t("guide_pit_indicators_usable"), `${fmtInt(meta?.indicators_with_usable)} / ${fmtInt(meta?.indicator_count)}`, true)}
              {row(t("dh_f_periods_total"), fmtInt(meta?.periods_total))}
              {row(t("dh_f_periods_usable"), fmtInt(meta?.periods_usable))}
              {row(
                t("dh_f_window"),
                meta?.window && meta.window.length === 2
                  ? `${fmtDay(meta.window[0])} → ${fmtDay(meta.window[1])}`
                  : DASH
              )}
              {row(t("guide_pit_last_build"), fmtText(meta?.generated_at))}
              {row(t("guide_pit_panel_file"), fmtText(pit?.panel_path))}
              {meta?.reason || pit?.reason ? row(t("dh_f_reason"), fmtText(meta?.reason ?? pit?.reason), true) : null}
              {notExposed(t("guide_pit_codes"))}
              {notExposed(t("guide_pit_future_violations"))}
              {notExposed(t("guide_pit_incremental_watermark"))}
            </div>

            {meta?.coverage_rule ? paragraph(meta.coverage_rule) : null}
            {paragraph(t("guide_pit_t31_note"))}

            <a
              href="#health"
              className={`mt-3 inline-flex items-center gap-1 text-[12px] font-medium hover:underline ${isDark ? "text-blue-400" : "text-blue-600"}`}
            >
              <ExternalLink className="h-3.5 w-3.5" />
              {t("guide_pit_coverage_entry")}
            </a>

            <div
              className={`mt-4 rounded-lg border p-3 ${
                isDark ? "border-indigo-500/30 bg-indigo-500/10" : "border-indigo-200 bg-indigo-50"
              }`}
            >
              <p className={`text-[12px] leading-relaxed ${isDark ? "text-indigo-200" : "text-indigo-800"}`}>
                {t("guide_pit_readonly_note")}
              </p>
            </div>
            {subhead(t("guide_pit_missing_semantics_title"))}
            {paragraph(t("guide_pit_missing_semantics"))}
          </>
        )}
      </section>

      <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
        {subhead(t("guide_pit_rebuild_now_title"))}
        <CodeBlock code={pick(PIT_MAINT_NOW)} langTag="shell" />
        {subhead(t("guide_pit_maint_title"))}
        {paragraph(t("guide_pit_maint_note"))}
        <CodeBlock code={pick(PIT_MAINT_PLANNED)} langTag="shell" />
      </section>
    </div>
  );
}
