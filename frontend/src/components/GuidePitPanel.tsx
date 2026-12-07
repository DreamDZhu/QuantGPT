import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Database,
  ExternalLink,
  RefreshCw,
} from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import CodeBlock from "./CodeBlock";
import { fetchPitPanel } from "../api/pitCatalog";
import type { PitCatalog, PitCategory, PitIndicator, PitStatus } from "../api/pitCatalog";
import {
  PIT_DAILY_VS_PIT,
  PIT_MAINT_NOW,
  PIT_MAINT_T33,
  PIT_MISSING_RULES,
  PIT_READ_COMMANDS,
} from "../content/guideContent";
import { DASH, fmtDay, fmtInt, fmtText, uiTheme } from "../utils/uiTheme";

/**
 * 子页 2「PIT 面板」只读页（T32，替换 T30 的只读概览占位）。
 *
 * 数据只来自两个只读端点，并行请求（一个失败不挡住另一半）：
 *   GET /api/v1/pit/status  → 总览：rows / codes / indicators / window / last_build_at /
 *                             generated_at / schema_version / last_ann_date / future_violations
 *   GET /api/v1/pit/catalog → 盈利·成长·质量·估值四分类（公式 / 源表 / 单位 / 别名 /
 *                             覆盖率 / 可用）+ 日频派生（pe/pb/ps/dividend_yield）口径
 * 三态齐全：加载中 / 请求失败（可重试）/ 空（目录为空时照实显示接口给出的 reason）。
 * 缺失字段一律显示「未提供」，不猜数字；没有任何会改数据的按钮（不提供重建入口）。
 */

const fmtPct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? DASH : `${(v * 100).toFixed(2)}%`;

export default function GuidePitPanel() {
  const { isDark } = useColorMode();
  const { t, lang } = useLang();
  const th = uiTheme(isDark);
  const pick = (b?: { zh?: string; en?: string } | null): string => {
    if (!b) return "";
    const v = lang === "en" ? b.en || b.zh : b.zh || b.en;
    return v || "";
  };

  const [status, setStatus] = useState<PitStatus | null>(null);
  const [catalog, setCatalog] = useState<PitCatalog | null>(null);
  const [errors, setErrors] = useState<{ status?: string; catalog?: string }>({});
  const [loading, setLoading] = useState(true);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  const load = useCallback(async (refresh = false) => {
    setLoading(true);
    setErrors({});
    const data = await fetchPitPanel(refresh);
    setStatus(data.status);
    setCatalog(data.catalog);
    setErrors(data.errors);
    setLoading(false);
  }, []);

  useEffect(() => {
    void load(false);
  }, [load]);

  const toggle = (id: string) => setCollapsed((prev) => ({ ...prev, [id]: !prev[id] }));

  // ── 通用小块 ──────────────────────────────────────────────────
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

  const paragraph = (text: string) =>
    text ? <p className={`mt-2 text-[13px] leading-relaxed ${th.textSecondary}`}>{text}</p> : null;

  const warnBox = (text: string) => (
    <div className={`mt-3 rounded-lg border p-3 ${isDark ? "border-amber-500/30 bg-amber-500/10" : "border-amber-200 bg-amber-50"}`}>
      <p className={`text-[12px] font-medium ${isDark ? "text-amber-300" : "text-amber-700"}`}>{text}</p>
    </div>
  );

  const badge = (label: string, ok: boolean) => (
    <span
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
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
      {label}
    </span>
  );

  const kindBadge = (kind?: string | null) => {
    const daily = kind === "daily_derived";
    return (
      <span
        className={`inline-flex items-center whitespace-nowrap rounded px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
          daily
            ? isDark
              ? "bg-amber-500/15 text-amber-300"
              : "bg-amber-100 text-amber-700"
            : isDark
              ? "bg-indigo-500/15 text-indigo-300"
              : "bg-indigo-50 text-indigo-700"
        }`}
      >
        {daily ? t("guide_kind_daily") : t("guide_kind_pit")}
      </span>
    );
  };

  const chips = (items?: string[] | null) => {
    if (!items || items.length === 0) {
      return <span className={`text-[11px] ${th.textSecondary}`}>{t("guide_pit_alias_none")}</span>;
    }
    return (
      <div className="flex flex-wrap gap-1">
        {items.map((item) => (
          <span
            key={item}
            className={`rounded border px-1.5 py-[1px] font-mono text-[10px] ${th.border} ${th.textSecondary}`}
          >
            {item}
          </span>
        ))}
      </div>
    );
  };

  const tile = (label: string, value: string, missing: boolean) => (
    <div className={`min-w-0 rounded-lg border p-3 ${th.border} ${th.inner}`}>
      <div className={`truncate text-[10px] font-semibold uppercase tracking-wider ${th.textSecondary}`}>{label}</div>
      <div className={`mt-1 break-all font-mono text-[12px] ${missing ? th.textSecondary : th.textPrimary}`}>
        {missing ? `${DASH} ${t("guide_pit_missing_field")}` : value}
      </div>
    </div>
  );

  const retryButton = (
    <button
      type="button"
      onClick={() => load(true)}
      disabled={loading}
      className={`inline-flex shrink-0 items-center gap-1 rounded border px-3 py-1.5 text-[11px] font-semibold ${th.border} ${
        isDark ? "text-gray-300 hover:bg-[#161b22]" : "text-gray-600 hover:bg-gray-50"
      } ${loading ? "opacity-50" : ""}`}
    >
      <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
      {loading ? t("dh_loading") : errors.status || errors.catalog ? t("guide_pit_retry") : t("dh_reload")}
    </button>
  );

  // ── 总览（status）─────────────────────────────────────────────
  const renderOverview = () => {
    if (!status) {
      return errors.status
        ? warnBox(
            t("guide_pit_partial_failed")
              .replace("%ENDPOINT%", "GET /api/v1/pit/status")
              .replace("%REASON%", errors.status)
          )
        : null;
    }
    const win = Array.isArray(status.window) ? status.window : [];
    const hasWindow = win.length === 2 && win[0] != null && win[1] != null;
    const cache = status.cache;
    const missing = (v: unknown) => v == null || v === "";

    return (
      <>
        <div className="mt-4 flex flex-wrap items-center gap-2">
          {badge(status.available ? t("dh_available") : t("guide_pit_status_unavailable"), status.available === true)}
          {badge(
            status.meta_available ? t("guide_pit_meta_indicators") : t("guide_pit_catalog_unavailable"),
            status.meta_available === true
          )}
          {status.reason ? <span className={`text-[11px] ${th.textSecondary}`}>{status.reason}</span> : null}
          {status.degradation_note ? (
            <span className="text-[11px] text-amber-500">
              {t("guide_pit_degradation")}
              {status.degradation_note}
            </span>
          ) : null}
        </div>

        <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-4">
          {tile(t("guide_pit_rows"), fmtInt(status.rows), missing(status.rows))}
          {tile(t("guide_pit_codes"), fmtInt(status.codes), missing(status.codes))}
          {tile(t("guide_pit_indicators"), fmtInt(status.indicators), missing(status.indicators))}
          {tile(t("guide_pit_meta_indicators"), fmtInt(status.meta_indicators), missing(status.meta_indicators))}
          {tile(t("guide_pit_window"), hasWindow ? `${fmtDay(win[0])} → ${fmtDay(win[1])}` : DASH, !hasWindow)}
          {tile(t("guide_pit_last_build_at"), fmtText(status.last_build_at), missing(status.last_build_at))}
          {tile(t("guide_pit_generated_at"), fmtText(status.generated_at), missing(status.generated_at))}
          {tile(t("guide_pit_schema_version"), fmtText(status.schema_version), missing(status.schema_version))}
          {tile(t("guide_pit_last_ann_date"), fmtDay(status.last_ann_date), missing(status.last_ann_date))}
          {tile(t("guide_pit_future_violations"), fmtInt(status.future_violations), missing(status.future_violations))}
          {tile(t("guide_pit_build_mode"), fmtText(status.build_mode), missing(status.build_mode))}
        </div>

        {cache
          ? paragraph(
              t("guide_pit_cache")
                .replace("%HIT%", cache.hit ? "hit" : "miss")
                .replace("%TTL%", fmtText(cache.ttl_seconds))
                .replace("%SCANS%", fmtInt(cache.scans_total))
            )
          : null}
        {status.coverage_rule ? (
          <>
            {subhead(t("guide_pit_coverage_rule_title"))}
            {paragraph(status.coverage_rule)}
          </>
        ) : null}
      </>
    );
  };

  // ── 指标目录（四分类，可展开/收起；宽表只在容器内横向滚动）───
  const renderIndicatorTable = (indicators: PitIndicator[]) => (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[1180px] border-collapse text-[12px]">
        <thead>
          <tr className={`${th.border} border-b`}>
            {[
              t("guide_pit_col_indicator"),
              t("guide_pit_col_formula"),
              t("guide_pit_col_sources"),
              t("guide_pit_col_unit"),
              t("guide_pit_col_aliases"),
              t("guide_pit_col_coverage"),
              t("guide_pit_col_usable"),
              t("guide_pit_col_kind"),
            ].map((label) => (
              <th key={label} className={`${th.th} whitespace-nowrap`}>
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className={th.divide}>
          {indicators.map((ind) => {
            const cov = ind.coverage;
            const hasCoverage = !!cov && (cov.periods ?? 0) > 0;
            const desc = pick(ind.description);
            return (
              <tr key={`${ind.category || "cat"}-${ind.name}`} className="align-top">
                <td className={`${th.td} max-w-[240px]`}>
                  <div className="font-mono text-[12px] font-semibold">{ind.name}</div>
                  {desc ? <div className={`mt-1 text-[11px] leading-snug ${th.textSecondary}`}>{desc}</div> : null}
                </td>
                <td className={`${th.td} max-w-[300px]`}>
                  <code className={`block whitespace-pre-wrap break-words font-mono text-[11px] ${th.textPrimary}`}>
                    {ind.formula || DASH}
                  </code>
                </td>
                <td className={`${th.td} max-w-[180px]`}>{chips(ind.source_tables)}</td>
                <td className={`${th.td} whitespace-nowrap`}>{ind.unit || DASH}</td>
                <td className={`${th.td} max-w-[160px]`}>{chips(ind.aliases)}</td>
                <td className={`${th.td} whitespace-nowrap`}>
                  {hasCoverage ? (
                    <div className="space-y-[2px] text-[11px]">
                      <div>
                        <span className={th.textSecondary}>{t("guide_pit_cov_periods")}: </span>
                        <span className="font-mono">{fmtInt(cov.periods)}</span>
                      </div>
                      <div>
                        <span className={th.textSecondary}>{t("guide_pit_cov_usable_periods")}: </span>
                        <span className="font-mono">{fmtInt(cov.usable_periods)}</span>
                      </div>
                      <div>
                        <span className={th.textSecondary}>{t("guide_pit_cov_latest_period")}: </span>
                        <span className="font-mono">{fmtText(cov.latest_period)}</span>
                      </div>
                      <div>
                        <span className={th.textSecondary}>{t("guide_pit_cov_latest")}: </span>
                        <span className="font-mono">{fmtPct(cov.latest_coverage)}</span>
                      </div>
                      {cov.latest_financial_coverage != null ? (
                        <div className={th.textSecondary}>
                          {t("guide_pit_cov_financial")}: {fmtPct(cov.latest_financial_coverage)}
                        </div>
                      ) : null}
                    </div>
                  ) : (
                    <span className={`text-[11px] ${th.textSecondary}`}>{t("guide_pit_cov_none")}</span>
                  )}
                </td>
                <td className={th.td}>
                  {badge(ind.usable === true ? t("dh_available") : t("dh_unavailable"), ind.usable === true)}
                </td>
                <td className={th.td}>{kindBadge(ind.kind)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );

  const renderCategory = (cat: PitCategory) => {
    const indicators = Array.isArray(cat.indicators) ? cat.indicators : [];
    const isCollapsed = collapsed[cat.id] === true;
    const label = pick(cat.label) || cat.id;
    const note = pick(cat.note);
    return (
      <section key={cat.id} className={`rounded-xl border ${th.border} ${th.surface}`}>
        <button
          type="button"
          aria-expanded={!isCollapsed}
          onClick={() => toggle(cat.id)}
          className={`flex w-full flex-wrap items-center justify-between gap-x-3 gap-y-2 px-3 py-3 text-left sm:px-4 ${
            isDark ? "hover:bg-[#161b22]" : "hover:bg-gray-50"
          }`}
        >
          <span className="min-w-0">
            <span className={`flex items-center gap-2 text-[14px] font-semibold ${th.textPrimary}`}>
              {isCollapsed ? <ChevronRight className="h-4 w-4 shrink-0" /> : <ChevronDown className="h-4 w-4 shrink-0" />}
              {label}
              <span className={`font-mono text-[11px] ${th.textSecondary}`}>{cat.id}</span>
            </span>
            {note ? <span className={`mt-1 block text-[11px] ${th.textSecondary}`}>{note}</span> : null}
          </span>
          <span className="flex shrink-0 items-center gap-2">
            <span className={`font-mono text-[11px] ${th.textSecondary}`}>
              {t("guide_pit_indicators_count").replace("%COUNT%", String(indicators.length))}
            </span>
            <span className={`text-[11px] font-semibold ${isDark ? "text-gray-400" : "text-gray-500"}`}>
              {isCollapsed ? t("guide_pit_expand") : t("guide_pit_collapse")}
            </span>
          </span>
        </button>
        {isCollapsed ? null : (
          <div className="px-2 pb-4 sm:px-4">
            {indicators.length === 0 ? (
              <p className={`text-[12px] ${th.textSecondary}`}>{t("guide_pit_empty_title")}</p>
            ) : (
              renderIndicatorTable(indicators)
            )}
          </div>
        )}
      </section>
    );
  };

  const renderCatalog = () => {
    if (!catalog) {
      return errors.catalog
        ? warnBox(
            t("guide_pit_partial_failed")
              .replace("%ENDPOINT%", "GET /api/v1/pit/catalog")
              .replace("%REASON%", errors.catalog)
          )
        : null;
    }
    const cats = Array.isArray(catalog.categories) ? catalog.categories : [];
    const totals = catalog.totals || {};
    const failure = errors.catalog
      ? warnBox(
          t("guide_pit_partial_failed")
            .replace("%ENDPOINT%", "GET /api/v1/pit/catalog")
            .replace("%REASON%", errors.catalog)
        )
      : null;
    if (cats.length === 0) {
      return (
        <>
          {failure}
          {warnBox(`${t("guide_pit_catalog_unavailable")}${catalog.reason ? `：${catalog.reason}` : ""}`)}
          {paragraph(t("guide_pit_empty_hint"))}
        </>
      );
    }
    const metaMissing = Array.isArray(catalog.missing_coverage_from_meta) ? catalog.missing_coverage_from_meta : [];
    return (
      <>
        {failure}
        <div className="mt-4 flex flex-wrap items-center gap-2">
          {badge(catalog.available ? t("dh_available") : t("guide_pit_catalog_unavailable"), catalog.available === true)}
          <span className={`font-mono text-[11px] ${th.textSecondary}`}>
            {t("guide_pit_catalog_totals")
              .replace("%CATS%", fmtText(totals.categories ?? cats.length))
              .replace("%IND%", fmtText(totals.indicators))
              .replace("%PIT%", fmtText(totals.pit))
              .replace("%DERIVED%", fmtText(totals.daily_derived))}
          </span>
        </div>
        {catalog.coverage_source ? (
          <p className={`mt-2 text-[11px] ${th.textSecondary}`}>
            {t("guide_pit_catalog_coverage_source")}
            {catalog.coverage_source}
          </p>
        ) : null}
        {catalog.reason ? paragraph(catalog.reason) : null}
        {metaMissing.length
          ? paragraph(t("guide_pit_missing_coverage_from_meta").replace("%NAMES%", metaMissing.join(", ")))
          : null}
        <div className="mt-4 space-y-3">{cats.map(renderCategory)}</div>
      </>
    );
  };

  // ── 日频派生区（catalog.valuation_daily）────────────────────────
  const renderDailyDerived = () => {
    const vd = catalog?.valuation_daily;
    const fields = Array.isArray(vd?.fields) ? vd.fields : [];
    const sources = vd?.sources || {};
    return (
      <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
        {subhead(t("guide_pit_daily_title"))}
        {paragraph(t("guide_pit_daily_intro"))}
        {fields.length === 0 ? (
          <p className={`mt-2 text-[12px] ${th.textSecondary}`}>{t("guide_pit_empty_title")}</p>
        ) : (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full min-w-[1000px] border-collapse text-[12px]">
              <thead>
                <tr className={`${th.border} border-b`}>
                  {[
                    t("guide_pit_daily_col_field"),
                    t("guide_pit_daily_col_primary"),
                    t("guide_pit_daily_col_fallback"),
                    t("guide_pit_daily_col_note"),
                    t("guide_pit_col_kind"),
                    t("guide_pit_col_coverage"),
                  ].map((label) => (
                    <th key={label} className={`${th.th} whitespace-nowrap`}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className={th.divide}>
                {fields.map((field) => {
                  const src = sources[field] || {};
                  return (
                    <tr key={field} className="align-top">
                      <td className={`${th.td} font-mono text-[12px] font-semibold`}>{field}</td>
                      <td className={`${th.td} max-w-[260px]`}>
                        <code className={`block whitespace-pre-wrap break-words font-mono text-[11px] ${th.textPrimary}`}>
                          {src.primary || DASH}
                        </code>
                      </td>
                      <td className={`${th.td} max-w-[260px]`}>
                        <code className={`block whitespace-pre-wrap break-words font-mono text-[11px] ${th.textPrimary}`}>
                          {src.fallback || DASH}
                        </code>
                      </td>
                      <td className={`${th.td} max-w-[320px] text-[11px] ${th.textSecondary}`}>{pick(src) || DASH}</td>
                      <td className={th.td}>{kindBadge("daily_derived")}</td>
                      <td className={`${th.td} text-[11px] ${th.textSecondary}`}>{t("guide_pit_daily_no_coverage")}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {vd?.deriver ? (
          <p className={`mt-2 text-[11px] ${th.textSecondary}`}>
            {t("guide_pit_daily_deriver")}
            <code className="break-all font-mono">{vd.deriver}</code>
          </p>
        ) : null}
        {pick(vd?.raw_close) ? (
          <>
            {subhead(t("guide_pit_daily_raw_close_title"))}
            {paragraph(pick(vd?.raw_close))}
          </>
        ) : null}
        {pick(vd?.pit_panel_note) ? paragraph(pick(vd?.pit_panel_note)) : null}
        {subhead(t("guide_pit_daily_diff_title"))}
        {PIT_DAILY_VS_PIT.map((row, i) => (
          <p key={i} className={`mt-2 text-[13px] leading-relaxed ${th.textSecondary}`}>
            {pick(row)}
          </p>
        ))}
      </section>
    );
  };

  // ── 缺失语义块 ────────────────────────────────────────────────
  const renderMissingSemantics = () => (
    <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
      {subhead(t("guide_pit_missing_semantics_title"))}
      {catalog?.missing_semantics ? (
        <>
          <p className={`mt-2 text-[11px] font-semibold uppercase tracking-wider ${th.textSecondary}`}>
            {t("guide_pit_api_missing_label")}
          </p>
          <blockquote
            className={`mt-1 rounded-lg border p-3 text-[12px] leading-relaxed ${th.border} ${th.inner} ${th.textPrimary}`}
          >
            {pick(catalog.missing_semantics)}
          </blockquote>
        </>
      ) : null}
      {PIT_MISSING_RULES.map((rule, i) => (
        <div key={i} className="mt-3">
          <div className={`text-[12px] font-semibold ${th.textPrimary}`}>{pick(rule.title)}</div>
          <p className={`mt-1 text-[12px] leading-relaxed ${th.textSecondary}`}>{pick(rule.body)}</p>
        </div>
      ))}
      {paragraph(t("guide_pit_no_rebuild_button"))}
    </section>
  );

  // ── 页面外壳（loading / error / empty 三态）─────────────────────
  const bothFailed = !status && !catalog && Boolean(errors.status && errors.catalog);

  return (
    <div className="space-y-4">
      <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            {heading(t("guide_pit_title"))}
            {paragraph(t("guide_pit_source_note"))}
            {paragraph(t("guide_pit_readonly_note"))}
          </div>
          {retryButton}
        </div>

        {loading && !status ? (
          <p className={`mt-4 text-[12px] ${th.textSecondary}`}>{t("dh_loading")}</p>
        ) : bothFailed ? (
          <>
            {warnBox(t("guide_pit_load_failed").replace("%REASON%", `${errors.status} / ${errors.catalog}`))}
            <div className="mt-3">{retryButton}</div>
          </>
        ) : (
          <>
            {subhead(t("guide_pit_overview_title"))}
            {renderOverview()}
            {subhead(t("guide_pit_catalog_title"))}
            {renderCatalog()}
            <a
              href="#health"
              className={`mt-4 inline-flex items-center gap-1 text-[12px] font-medium hover:underline ${
                isDark ? "text-blue-400" : "text-blue-600"
              }`}
            >
              <ExternalLink className="h-3.5 w-3.5" />
              {t("guide_pit_coverage_entry")}
            </a>
          </>
        )}
      </section>

      {catalog?.valuation_daily ? renderDailyDerived() : null}
      {catalog ? renderMissingSemantics() : null}

      <section className={`rounded-xl border p-5 ${th.surface} ${th.border}`}>
        {subhead(t("guide_pit_read_cmd_title"))}
        <CodeBlock code={pick(PIT_READ_COMMANDS)} langTag="shell" />
        {subhead(t("guide_pit_rebuild_now_title"))}
        <CodeBlock code={pick(PIT_MAINT_NOW)} langTag="shell" />
        {subhead(t("guide_pit_maint_t33_title"))}
        {paragraph(t("guide_pit_maint_t33_note"))}
        <CodeBlock code={pick(PIT_MAINT_T33)} langTag="shell" />
      </section>
    </div>
  );
}
