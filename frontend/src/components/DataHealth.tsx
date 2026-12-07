import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowLeftRight,
  CalendarClock,
  CheckCircle2,
  Database,
  RefreshCw,
  Server,
  Snowflake,
  Wifi,
  WifiOff,
} from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import {
  fetchAnomalies,
  fetchCompare,
  fetchSources,
  fetchSummary,
  fetchSyncStatus,
  runMirrorAudit,
  type AnomaliesPayload,
  type CompareResult,
  type DhNamedItem,
  type DhStats,
  type PlaceholderStats,
  type SourcesResponse,
  type Summary,
  type SyncStatusResponse,
} from "../api/dataHealth";

const DASH = "—";

interface Theme {
  isDark: boolean;
  surface: string;
  border: string;
  inner: string;
  textPrimary: string;
  textSecondary: string;
  th: string;
  td: string;
  divide: string;
}

type StatCard = { label: string; stat?: DhStats; key?: "median" | "p95" | "max"; value?: string };

const fmtInt = (n: number | null | undefined): string =>
  n == null || !Number.isFinite(n) ? DASH : n.toLocaleString("en-US");

const fmtText = (v: string | number | null | undefined): string =>
  v == null || v === "" ? DASH : String(v);

/** 20261204 -> 2026-12-04；已带分隔符的串原样返回。 */
const fmtDay = (v: string | number | null | undefined): string => {
  if (v == null || v === "") return DASH;
  const raw = String(v);
  const digits = raw.replace(/\D/g, "");
  if (digits.length === 8) return `${digits.slice(0, 4)}-${digits.slice(4, 6)}-${digits.slice(6, 8)}`;
  return raw;
};

/** 相对差：0 显示 0，极小值用科学计数法，其余显示百分比。 */
const fmtRel = (v: number | null | undefined): string => {
  if (v == null || !Number.isFinite(v)) return DASH;
  if (v === 0) return "0";
  if (Math.abs(v) >= 1e-4) return `${(v * 100).toFixed(4)}%`;
  return v.toExponential(2);
};

const fmtAge = (hours: number | null | undefined): string =>
  hours == null || !Number.isFinite(hours) ? DASH : `${hours.toFixed(1)} h`;

/** epoch 秒 -> 本地 YYYY-MM-DD HH:MM:SS（与界面语言无关）。 */
const fmtEpoch = (seconds: number | null | undefined): string => {
  if (seconds == null || !Number.isFinite(seconds)) return DASH;
  const d = new Date(seconds * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};

const todayYYYYMMDD = (): string => {
  const d = new Date();
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}`;
};

const isYYYYMMDD = (s: string): boolean => /^\d{8}$/.test(s.trim());

const clampSample = (raw: string): number => {
  const n = parseInt(raw, 10);
  return Number.isFinite(n) ? Math.min(500, Math.max(1, n)) : 120;
};

// 展示原子用普通函数调用（不是 JSX 组件），避免每次渲染重挂载导致输入框失焦。
function row(th: Theme, label: string, value: ReactNode, warn = false): ReactNode {
  return (
    <div className="flex items-baseline justify-between gap-3 py-[3px]">
      <span className={`shrink-0 text-[11px] ${th.textSecondary}`}>{label}</span>
      <span className={`break-all text-right font-mono text-[11px] ${warn ? "text-amber-500" : th.textPrimary}`}>
        {value}
      </span>
    </div>
  );
}

function badge(th: Theme, ok: boolean, okText: string, badText: string): ReactNode {
  const cls = ok
    ? th.isDark
      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
      : "border-emerald-200 bg-emerald-50 text-emerald-700"
    : th.isDark
      ? "border-amber-500/30 bg-amber-500/10 text-amber-400"
      : "border-amber-200 bg-amber-50 text-amber-700";
  return (
    <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${cls}`}>
      {ok ? <CheckCircle2 className="h-3 w-3" /> : <AlertTriangle className="h-3 w-3" />}
      {ok ? okText : badText}
    </span>
  );
}

function subhead(th: Theme, label: string, extra?: ReactNode): ReactNode {
  return (
    <div className={`mb-1 mt-3 flex items-center gap-2 border-b ${th.border} pb-1 text-[11px] font-semibold uppercase tracking-wider ${th.textSecondary}`}>
      {label}
      {extra}
    </div>
  );
}

function namedItemRows(
  th: Theme,
  name: string,
  item: DhNamedItem | undefined,
  t: (k: string) => string
): ReactNode {
  if (!item) return null;
  const label = item.index_code ? `${name.toUpperCase()} · ${item.index_code}` : name.toUpperCase();
  return (
    <div className="py-1">
      <div className="flex items-center justify-between gap-2">
        <span className={`font-mono text-[11px] ${th.textPrimary}`}>{label}</span>
        {badge(th, item.available !== false, t("dh_available"), t("dh_unavailable"))}
      </div>
      {item.records != null ? row(th, t("dh_f_records"), fmtInt(item.records)) : null}
      {item.current_members != null ? row(th, t("dh_f_current"), fmtInt(item.current_members)) : null}
      {item.rows != null ? row(th, t("dh_f_rows"), fmtInt(item.rows)) : null}
      {item.first_indate != null || item.last_indate != null
        ? row(th, t("dh_f_indate_range"), `${fmtDay(item.first_indate)} → ${fmtDay(item.last_indate)}`)
        : null}
      {item.first != null || item.last != null
        ? row(th, t("dh_f_range"), `${fmtDay(item.first)} → ${fmtDay(item.last)}`)
        : null}
      {item.available === false ? row(th, t("dh_f_reason"), fmtText(item.reason), true) : null}
    </div>
  );
}

export default function DataHealth() {
  const { isDark } = useColorMode();
  const { t, lang } = useLang();

  const th: Theme = useMemo(
    () => ({
      isDark,
      surface: isDark ? "bg-[#0d1117]" : "bg-white",
      border: isDark ? "border-[#21262d]" : "border-gray-200",
      inner: isDark ? "bg-[#161b22]" : "bg-gray-50/80",
      textPrimary: isDark ? "text-gray-100" : "text-gray-900",
      textSecondary: isDark ? "text-gray-400" : "text-gray-500",
      th: `text-left px-4 py-2 text-[11px] font-semibold uppercase tracking-wider ${isDark ? "text-gray-500" : "text-gray-400"}`,
      td: `px-4 py-2 text-sm ${isDark ? "text-gray-100" : "text-gray-900"}`,
      divide: isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100",
    }),
    [isDark]
  );

  const [summary, setSummary] = useState<Summary | null>(null);
  const [sources, setSources] = useState<SourcesResponse | null>(null);
  const [sync, setSync] = useState<SyncStatusResponse | null>(null);
  const [compare, setCompare] = useState<CompareResult | null>(null);
  const [anomalies, setAnomalies] = useState<AnomaliesPayload | null>(null);

  const [loading, setLoading] = useState(true);
  const [auditing, setAuditing] = useState(false);
  const [comparing, setComparing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [compareError, setCompareError] = useState<string | null>(null);

  const [compareDate, setCompareDate] = useState("");
  const [sampleText, setSampleText] = useState("120");
  const dateRef = useRef("");
  const sampleRef = useRef(120);

  const runCompare = useCallback(
    async (date: string, sample: number, refresh = false) => {
      if (!isYYYYMMDD(date)) {
        setCompareError(t("dh_compare_bad_date"));
        return;
      }
      setComparing(true);
      setCompareError(null);
      try {
        const body = await fetchCompare(date.trim(), clampSample(String(sample)), refresh);
        if (body && body.available === false) {
          setCompareError(body.reason || body.error || t("dh_compare_unavailable"));
        } else {
          setCompare(body);
        }
      } catch (e) {
        setCompareError(String(e));
      } finally {
        setComparing(false);
      }
    },
    [t]
  );

  const load = useCallback(async (refreshLocal = false) => {
    setLoading(true);
    setError(null);
    const [sum, src, syncRes, anom] = await Promise.all([
      fetchSummary(refreshLocal).catch((e: unknown) => {
        setError(String(e));
        return null;
      }),
      fetchSources(refreshLocal).catch((e: unknown) => { setError(String(e)); return null; }),
      fetchSyncStatus().catch(() => null),
      fetchAnomalies(50).catch(() => null),
    ]);
    if (sum) setSummary(sum);
    if (src) setSources(src);
    setSync(syncRes);
    setAnomalies(anom);
    if (sum && !dateRef.current) {
      const d = sum.latest_date && isYYYYMMDD(String(sum.latest_date)) ? String(sum.latest_date) : todayYYYYMMDD();
      dateRef.current = d;
      setCompareDate(d);
    }
    setLoading(false);
    if (!refreshLocal) void runCompare(dateRef.current || todayYYYYMMDD(), sampleRef.current, false);
  }, [runCompare]);

  const runAudit = useCallback(async () => {
    setAuditing(true);
    try {
      await runMirrorAudit();
      await load();
    } catch (e) {
      setError(String(e));
    } finally {
      setAuditing(false);
    }
  }, [load]);

  useEffect(() => {
    void load();
  }, [load]);

  const btn = `inline-flex items-center gap-2 rounded-lg border px-3 py-1.5 text-sm font-medium ${th.border} ${isDark ? "text-gray-200 hover:bg-[#1c2128]" : "text-gray-700 hover:bg-slate-50"} disabled:opacity-50`;
  const inputCls = `rounded-lg border px-2 py-1.5 font-mono text-sm ${th.border} ${th.inner} ${th.textPrimary}`;
  const card = `rounded-xl border ${th.border} ${th.surface} p-4`;
  const innerCard = `rounded-lg border ${th.border} ${th.inner} p-3`;

  const stockdb = sources?.sources?.stockdb;
  const xingyao = sources?.sources?.xingyao;
  const baostock = sources?.sources?.baostock ?? sync?.baostock;
  const problems = [...(sources?.problems ?? []), ...(sync?.problems ?? [])];
  // 方案A：占位行统计（/anomalies 与 /summary 都给同一份结构）
  const placeholder: PlaceholderStats | null = anomalies?.placeholder ?? summary?.placeholder ?? null;
  const placeholderRows = placeholder?.rows ?? summary?.placeholder_rows ?? null;
  const placeholderKindLabel = (kind: string): string => {
    const labels = placeholder?.kind_labels?.[kind];
    const text = lang === "en" ? labels?.en || labels?.zh : labels?.zh || labels?.en;
    return text || kind;
  };
  const placeholderKinds = Object.entries(placeholder?.by_kind ?? {});
  const placeholderYears = Object.entries(placeholder?.by_year ?? {});
  const years = Object.entries(summary?.first_year_histogram ?? {});
  const maxYear = Math.max(...years.map(([, v]) => v), 1);
  const statCards = [
    { label: t("dh_built_at"), value: fmtText(summary?.built_at) },
    { label: t("dh_codes"), value: summary ? `${fmtInt(summary.codes_in_mirror)} / ${fmtInt(summary.codes_in_snapshot)}` : DASH },
    { label: t("dh_rows"), value: fmtInt(summary?.total_rows) },
    { label: t("dh_latest"), value: fmtDay(summary?.latest_date) },
    { label: t("dh_anomaly_files"), value: fmtInt(summary?.audit?.anomaly_files) },
    { label: t("dh_placeholder_rows"), value: fmtInt(placeholderRows) },
    { label: t("dh_missing"), value: fmtInt(summary?.missing_count) },
  ];
  const indexItems = Object.entries(xingyao?.index_constituent?.items ?? {});
  const benchmarkItems = Object.entries(xingyao?.benchmark?.items ?? {});
  const financialItems = Object.entries(xingyao?.financials?.items ?? {});
  const snapshotItems = xingyao?.fundamentals_snapshots?.items ?? [];
  const compareStats: StatCard[] = compare
    ? [
        { label: `${t("dh_compare_close")} ${t("dh_diff_median")}`, stat: compare.close, key: "median" },
        { label: `${t("dh_compare_close")} ${t("dh_diff_p95")}`, stat: compare.close, key: "p95" },
        { label: `${t("dh_compare_close")} ${t("dh_diff_max")}`, stat: compare.close, key: "max" },
        { label: `${t("dh_compare_volume")} ${t("dh_diff_median")}`, stat: compare.volume, key: "median" },
        { label: `${t("dh_compare_volume")} ${t("dh_diff_max")}`, stat: compare.volume, key: "max" },
        { label: `${t("dh_compare_amount")} ${t("dh_diff_median")}`, stat: compare.amount, key: "median" },
        { label: `${t("dh_compare_amount")} ${t("dh_diff_max")}`, stat: compare.amount, key: "max" },
        { label: t("dh_compare_flagged"), value: fmtInt(compare.flagged_over_1pct) },
      ]
    : [];

  if (loading && !summary) {
    return <div className={`${card} p-8 text-center ${th.textSecondary}`}>{t("dh_loading")}</div>;
  }

  return (
    <div className="space-y-4">
      {/* ─── 头部 + 指标卡（/summary） ─── */}
      <div className={card}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Activity className={`h-5 w-5 ${isDark ? "text-rose-400" : "text-rose-600"}`} />
            <h2 className={`text-lg font-semibold ${th.textPrimary}`}>{t("dh_title")}</h2>
            <span className={`text-xs ${th.textSecondary}`}>{fmtText(summary?.audit?.file)}</span>
          </div>
          <div className="flex items-center gap-2">
            <button onClick={() => void load(true)} disabled={loading} className={btn}>
              <RefreshCw className="h-4 w-4" />
              {t("dh_check_local")}
            </button>
            <button onClick={() => void runAudit()} disabled={auditing} className={btn}>
              <RefreshCw className={`h-4 w-4 ${auditing ? "animate-spin" : ""}`} />
              {t("dh_run_audit")}
            </button>
          </div>
        </div>

        {error && (
          <div className={`mt-3 rounded-lg border px-3 py-2 text-sm ${isDark ? "border-red-500/30 bg-red-500/10 text-red-300" : "border-red-200 bg-red-50 text-red-700"}`}>
            {error}
          </div>
        )}

        <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
          {statCards.map((c) => (
            <div key={c.label} className={`rounded-lg border ${th.border} ${th.inner} px-3 py-2`}>
              <div className={`text-[11px] uppercase tracking-wide ${th.textSecondary}`}>{c.label}</div>
              <div className={`mt-1 break-all text-sm font-semibold ${th.textPrimary}`}>{c.value}</div>
            </div>
          ))}
        </div>
      </div>

      {/* ─── 数据源清单（/sources） ─── */}
      <div className={card}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className={`flex items-center gap-2 text-sm font-semibold ${th.textPrimary}`}>
            <Database className="h-4 w-4 text-blue-500" />
            {t("dh_sources")}
          </h3>
          <span className={`text-[11px] ${th.textSecondary}`}>
            {t("dh_generated_at")}: {fmtEpoch(sources?.generated_at)} · {t("dh_cache_age")}:{" "}
            {sources?.cache_age_seconds != null ? `${sources.cache_age_seconds}s` : DASH} / {fmtText(sources?.ttl_seconds)}s
          </span>
        </div>
        {sources?.data_root && (
          <div className={`mt-1 break-all font-mono text-[11px] ${th.textSecondary}`}>
            data_root: {Object.entries(sources.data_root).map(([k, v]) => `${k}=${v}`).join(" · ")}
          </div>
        )}
        {problems.length > 0 && (
          <ul className={`mt-2 space-y-1 text-[11px] ${isDark ? "text-amber-400" : "text-amber-700"}`}>
            {problems.map((p, i) => (
              <li key={i} className="flex items-start gap-1">
                <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                <span>{p}</span>
              </li>
            ))}
          </ul>
        )}

        <div className="mt-3 grid gap-3 lg:grid-cols-3">
          {/* stockdb 本地镜像 */}
          <div className={innerCard}>
            <div className="flex items-center justify-between gap-2">
              <span className={`flex items-center gap-1.5 text-sm font-semibold ${th.textPrimary}`}>
                <Server className="h-4 w-4 text-indigo-500" />
                {t("dh_src_stockdb")}
              </span>
              {badge(th, !!stockdb && stockdb.available !== false, t("dh_available"), t("dh_unavailable"))}
            </div>
            <p className={`mt-1 text-[11px] ${th.textSecondary}`}>{t("dh_role_stockdb")}</p>
            {!stockdb ? (
              <p className={`mt-2 text-[11px] ${th.textSecondary}`}>{t("dh_none")}</p>
            ) : (
              <>
                {subhead(th, t("dh_ds_meta"))}
                {row(th, t("dh_available"), stockdb.meta?.available !== false ? t("dh_available") : t("dh_unavailable"), stockdb.meta?.available === false)}
                {row(th, t("dh_f_built_at"), fmtText(stockdb.meta?.built_at))}
                {row(th, t("dh_f_age"), fmtAge(stockdb.meta?.age_hours))}
                {row(th, t("dh_f_files"), fmtInt(stockdb.meta?.files))}
                {row(th, t("dh_f_rows"), fmtInt(stockdb.meta?.rows))}
                {row(th, t("dh_f_mode"), fmtText(stockdb.meta?.mode))}
                {stockdb.meta?.available === false ? row(th, t("dh_f_reason"), fmtText(stockdb.meta?.reason), true) : null}

                {subhead(th, t("dh_ds_daily"))}
                {row(th, t("dh_available"), stockdb.daily?.available !== false ? t("dh_available") : t("dh_unavailable"), stockdb.daily?.available === false)}
                {row(th, t("dh_f_range"), `${fmtDay(stockdb.daily?.start)} → ${fmtDay(stockdb.daily?.end)}`)}
                {row(th, t("dh_f_latest"), fmtDay(stockdb.daily?.latest))}
                {row(th, t("dh_f_files"), fmtInt(stockdb.daily?.files))}
                {row(th, t("dh_f_rows"), fmtInt(stockdb.daily?.rows))}
                {row(th, t("dh_f_codes_with_data"), fmtInt(stockdb.daily?.coverage?.codes_with_data))}
                {stockdb.daily?.available === false ? row(th, t("dh_f_reason"), fmtText(stockdb.daily?.reason), true) : null}

                {subhead(th, t("dh_ds_panel"))}
                {row(th, t("dh_available"), stockdb.panel?.available !== false ? t("dh_available") : t("dh_unavailable"), stockdb.panel?.available === false)}
                {row(
                  th,
                  t("dh_f_years"),
                  stockdb.panel?.years?.length
                    ? `${stockdb.panel.years.length} · ${Math.min(...stockdb.panel.years)}–${Math.max(...stockdb.panel.years)}`
                    : DASH
                )}
                {row(th, t("dh_f_files"), fmtInt(stockdb.panel?.files))}
                {stockdb.panel?.available === false ? row(th, t("dh_f_reason"), fmtText(stockdb.panel?.reason), true) : null}

                {subhead(
                  th,
                  t("dh_ds_minute"),
                  badge(
                    th,
                    !!stockdb.minute?.available,
                    t("dh_available"),
                    stockdb.minute?.by_design ? t("dh_f_by_design") : t("dh_unavailable")
                  )
                )}
                {row(th, t("dh_f_reason"), fmtText(stockdb.minute?.reason), true)}

                {subhead(th, t("dh_ds_adjust"))}
                {row(th, t("dh_f_method"), fmtText(stockdb.adjustment?.method))}
                {row(th, t("dh_f_columns"), stockdb.adjustment?.columns?.length ? stockdb.adjustment.columns.join(", ") : DASH)}
                {stockdb.adjustment?.available === false ? row(th, t("dh_f_reason"), fmtText(stockdb.adjustment?.reason), true) : null}

                {subhead(th, t("dh_ds_missing"))}
                {row(th, t("dh_f_count"), fmtInt(stockdb.missing?.count))}
                {(stockdb.missing?.sample?.length ?? 0) > 0 && (
                  <div className="mt-1 flex flex-wrap gap-1">
                    {(stockdb.missing?.sample ?? []).slice(0, 20).map((c) => (
                      <span key={c} className={`rounded border px-1 py-0.5 font-mono text-[10px] ${th.border} ${th.inner} ${th.textSecondary}`}>
                        {c}
                      </span>
                    ))}
                  </div>
                )}
              </>
            )}
          </div>

          {/* 星耀服务 */}
          <div className={innerCard}>
            <div className="flex items-center justify-between gap-2">
              <span className={`flex items-center gap-1.5 text-sm font-semibold ${th.textPrimary}`}>
                {xingyao?.health?.online ? <Wifi className="h-4 w-4 text-emerald-500" /> : <WifiOff className="h-4 w-4 text-amber-500" />}
                {t("dh_src_xingyao")}
              </span>
              {badge(th, xingyao?.health?.online === true, t("dh_online"), t("dh_offline"))}
            </div>
            <p className={`mt-1 text-[11px] ${th.textSecondary}`}>{t("dh_role_xingyao")}</p>
            {!xingyao ? (
              <p className={`mt-2 text-[11px] ${th.textSecondary}`}>{t("dh_none")}</p>
            ) : (
              <>
                {subhead(th, t("dh_ds_health"))}
                {row(th, t("dh_available"), xingyao.available !== false ? t("dh_available") : t("dh_unavailable"), xingyao.available === false)}
                {row(th, t("dh_f_base_url"), fmtText(xingyao.base_url))}
                {row(th, t("dh_f_latency"), xingyao.health?.latency_ms != null ? `${xingyao.health.latency_ms} ms` : DASH)}
                {row(th, t("dh_f_last_probe"), fmtText(xingyao.health?.detail?.last_probe_at as string | number | null | undefined))}
                {xingyao.health?.online === false ? row(th, t("dh_f_reason"), fmtText(xingyao.health?.reason), true) : null}

                {subhead(th, t("dh_ds_60m"))}
                {row(th, t("dh_available"), xingyao.minute_60m?.available !== false ? t("dh_available") : t("dh_unavailable"), xingyao.minute_60m?.available === false)}
                {row(th, t("dh_f_files"), fmtInt(xingyao.minute_60m?.files))}
                {row(th, t("dh_f_rows"), fmtInt(xingyao.minute_60m?.rows))}
                {row(th, t("dh_f_first"), fmtText(xingyao.minute_60m?.first))}
                {row(th, t("dh_f_last"), fmtText(xingyao.minute_60m?.last))}
                {row(th, t("dh_f_built_at"), fmtText(xingyao.minute_60m?.built_at))}
                {row(th, t("dh_f_windows"), fmtInt(xingyao.minute_60m?.state?.windows_total))}
                {xingyao.minute_60m?.available === false ? row(th, t("dh_f_reason"), fmtText(xingyao.minute_60m?.reason), true) : null}

                {subhead(
                  th,
                  t("dh_ds_index"),
                  xingyao.index_constituent?.as_of ? (
                    <span className={`font-mono normal-case ${th.textSecondary}`}>as_of {fmtDay(xingyao.index_constituent.as_of)}</span>
                  ) : null
                )}
                {indexItems.map(([name, item]) => (
                  <div key={name}>{namedItemRows(th, name, item, t)}</div>
                ))}
                {indexItems.length === 0 ? (
                  <p className={`py-1 text-[11px] ${th.textSecondary}`}>{fmtText(xingyao.index_constituent?.reason)}</p>
                ) : null}

                {subhead(th, t("dh_ds_benchmark"))}
                {benchmarkItems.map(([name, item]) => (
                  <div key={name}>{namedItemRows(th, name, item, t)}</div>
                ))}
                {benchmarkItems.length === 0 ? <p className={`py-1 text-[11px] ${th.textSecondary}`}>{t("dh_none")}</p> : null}

                {subhead(th, t("dh_ds_financials"))}
                {financialItems.map(([name, item]) => (
                  <div key={name} className="py-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className={`font-mono text-[11px] ${th.textPrimary}`}>{name}</span>
                      {badge(th, item.available !== false, t("dh_available"), t("dh_unavailable"))}
                    </div>
                    {row(th, t("dh_f_rows"), fmtInt(item.rows))}
                    {row(th, t("dh_f_batches"), `${fmtInt(item.state?.done_batches)} / ${fmtInt(item.state?.failed_batches)}`)}
                    {item.available === false ? row(th, t("dh_f_reason"), fmtText(item.reason), true) : null}
                  </div>
                ))}
                {financialItems.length === 0 ? <p className={`py-1 text-[11px] ${th.textSecondary}`}>{t("dh_none")}</p> : null}

                {subhead(th, t("dh_ds_pit"))}
                {row(th, t("dh_available"), xingyao.fundamentals_pit?.available !== false ? t("dh_available") : t("dh_unavailable"), xingyao.fundamentals_pit?.available === false)}
                {row(th, t("dh_f_indicators"), fmtInt(xingyao.fundamentals_pit?.meta?.indicator_count))}
                {row(th, t("dh_f_periods_total"), fmtInt(xingyao.fundamentals_pit?.meta?.periods_total))}
                {row(th, t("dh_f_periods_usable"), fmtInt(xingyao.fundamentals_pit?.meta?.periods_usable))}
                {row(th, t("dh_f_rows"), fmtInt(xingyao.fundamentals_pit?.panel_rows))}
                {row(
                  th,
                  t("dh_f_window"),
                  xingyao.fundamentals_pit?.meta?.window
                    ? xingyao.fundamentals_pit.meta.window.map((w) => fmtDay(w as number | string)).join(" → ")
                    : DASH
                )}
                {xingyao.fundamentals_pit?.available === false
                  ? row(th, t("dh_f_reason"), fmtText(xingyao.fundamentals_pit?.meta?.reason ?? xingyao.fundamentals_pit?.reason), true)
                  : null}

                {subhead(th, t("dh_ds_snapshot"))}
                {snapshotItems.map((s, i) => (
                  <div key={`${s.period ?? "snap"}-${i}`} className="py-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className={`font-mono text-[11px] ${th.textPrimary}`}>{fmtText(s.period)}</span>
                      {badge(th, s.available !== false, t("dh_available"), t("dh_unavailable"))}
                    </div>
                    {row(th, t("dh_f_rows"), fmtInt(s.rows))}
                    {s.available === false ? row(th, t("dh_f_reason"), fmtText(s.reason), true) : null}
                  </div>
                ))}
                {snapshotItems.length === 0 ? (
                  <p className={`py-1 text-[11px] ${th.textSecondary}`}>{fmtText(xingyao.fundamentals_snapshots?.reason)}</p>
                ) : null}
              </>
            )}
          </div>

          {/* baostock 备用源 */}
          <div className={innerCard}>
            <div className="flex items-center justify-between gap-2">
              <span className={`flex items-center gap-1.5 text-sm font-semibold ${th.textPrimary}`}>
                <Snowflake className={`h-4 w-4 ${baostock?.blocked_now ? "text-sky-500" : "text-gray-400"}`} />
                {t("dh_src_baostock")}
              </span>
              {badge(th, !!baostock && baostock.available === true, t("dh_available"), t("dh_unavailable"))}
            </div>
            <p className={`mt-1 text-[11px] ${th.textSecondary}`}>{t("dh_role_baostock")}</p>
            {!baostock ? (
              <p className={`mt-2 text-[11px] ${th.textSecondary}`}>{t("dh_none")}</p>
            ) : (
              <>
                {subhead(th, t("dh_sync_quota"))}
                {row(th, t("dh_f_date"), fmtText(baostock.date))}
                {row(th, t("dh_f_used"), `${fmtInt(baostock.used)} / ${fmtInt(baostock.limit)}`)}
                {row(th, t("dh_f_remaining"), fmtInt(baostock.remaining))}
                {baostock.limit ? (
                  <div className={`mt-1 h-2 overflow-hidden rounded border ${th.border}`}>
                    <div
                      className="h-full bg-sky-500/70"
                      style={{ width: `${Math.max(0.5, Math.min(100, ((baostock.used ?? 0) / baostock.limit) * 100))}%` }}
                    />
                  </div>
                ) : null}
                {row(th, t("dh_f_blocked_now"), baostock.blocked_now ? t("dh_frozen") : t("dh_not_frozen"), !!baostock.blocked_now)}
                {row(th, t("dh_f_blocked_until"), fmtText(baostock.blocked_until_iso))}
                {row(th, t("dh_f_year_blacklist"), fmtInt(baostock.year_blacklist_events))}
                {baostock.available !== true ? row(th, t("dh_f_reason"), fmtText(baostock.reason), true) : null}
              </>
            )}
          </div>
        </div>
      </div>

      {/* ─── 同步状态（/sync-status） ─── */}
      <div className={card}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className={`flex items-center gap-2 text-sm font-semibold ${th.textPrimary}`}>
            <CalendarClock className="h-4 w-4 text-violet-500" />
            {t("dh_sync")}
          </h3>
          <span className="flex items-center gap-2">
            <span className={`text-[11px] ${th.textSecondary}`}>
              {t("dh_sync_expected")}: {fmtText(sync?.expected_schedule)}
            </span>
            {sync?.sync_status?.has_run
              ? badge(th, (sync.sync_status.failed_steps?.length ?? 0) === 0, t("dh_sync_run"), t("dh_sync_step_failed"))
              : badge(th, false, t("dh_sync_not_run"), t("dh_sync_not_run"))}
          </span>
        </div>

        <div className="mt-3 grid gap-3 lg:grid-cols-2">
          <div className={innerCard}>
            {subhead(th, t("dh_sync_orchestration"))}
            {row(th, t("dh_sync_status_file"), fmtText(sync?.sync_status?.path))}
            {row(th, t("dh_sync_ran_at"), fmtText(sync?.sync_status?.ran_at))}
            {row(th, t("dh_sync_date"), fmtDay(sync?.sync_status?.date))}
            {row(th, t("dh_sync_duration"), sync?.sync_status?.duration_seconds != null ? `${sync.sync_status.duration_seconds}s` : DASH)}
            {row(th, t("dh_sync_failed_steps"), sync?.sync_status?.failed_steps?.length ? sync.sync_status.failed_steps.join(", ") : t("dh_none"))}
            {sync?.sync_status && !sync.sync_status.has_run
              ? row(th, t("dh_f_reason"), fmtText(sync.sync_status.reason), true)
              : null}
            {Object.keys(sync?.sync_status?.steps ?? {}).length > 0 && (
              <>
                {subhead(th, t("dh_sync_steps"))}
                <div className="overflow-x-auto">
                  <table className="min-w-full text-sm">
                    <thead>
                      <tr>
                        <th className={th.th}>{t("dh_sync_step_name")}</th>
                        <th className={th.th}>{t("col_status")}</th>
                      </tr>
                    </thead>
                    <tbody className={th.divide}>
                      {Object.entries(sync?.sync_status?.steps ?? {}).map(([name, step]) => {
                        const status = String(step?.status ?? "ok");
                        const bad = !["ok", "success", "done", "skip", "skipped"].includes(status.toLowerCase());
                        return (
                          <tr key={name}>
                            <td className={`${th.td} font-mono`}>{name}</td>
                            <td className={`${th.td} ${bad ? "text-amber-500" : "text-emerald-500"}`}>{status}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </div>

          <div className={innerCard}>
            {subhead(th, t("dh_sync_mirror"))}
            {row(th, t("dh_available"), sync?.mirror?.available !== false ? t("dh_available") : t("dh_unavailable"), sync?.mirror?.available === false)}
            {row(th, t("dh_f_built_at"), fmtText(sync?.mirror?.built_at))}
            {row(th, t("dh_f_age"), fmtAge(sync?.mirror?.age_hours))}
            {row(th, t("dh_f_files"), fmtInt(sync?.mirror?.files))}
            {row(th, t("dh_f_rows"), fmtInt(sync?.mirror?.rows))}
            {row(th, t("dh_f_latest"), fmtDay(sync?.mirror?.latest_date))}
            {row(th, t("dh_missing"), fmtInt(sync?.mirror?.missing_count))}
            {sync?.mirror?.available === false ? row(th, t("dh_f_reason"), fmtText(sync?.mirror?.reason), true) : null}

            {subhead(th, t("dh_sync_60m"))}
            {row(th, t("dh_available"), sync?.xingyao_60m?.available !== false ? t("dh_available") : t("dh_unavailable"), sync?.xingyao_60m?.available === false)}
            {row(th, t("dh_f_built_at"), fmtText(sync?.xingyao_60m?.built_at))}
            {row(th, t("dh_f_files"), fmtInt(sync?.xingyao_60m?.files))}
            {row(th, t("dh_f_rows"), fmtInt(sync?.xingyao_60m?.rows))}
            {row(th, t("dh_f_first"), fmtText(sync?.xingyao_60m?.first))}
            {row(th, t("dh_f_last"), fmtText(sync?.xingyao_60m?.last))}
            {sync?.xingyao_60m?.available === false ? row(th, t("dh_f_reason"), fmtText(sync?.xingyao_60m?.reason), true) : null}

            {subhead(th, t("dh_sync_quota"))}
            {row(th, t("dh_f_used"), `${fmtInt(baostock?.used)} / ${fmtInt(baostock?.limit)}`)}
            {row(th, t("dh_f_remaining"), fmtInt(baostock?.remaining))}
            {row(
              th,
              t("dh_f_blocked_now"),
              baostock?.blocked_now ? `${t("dh_frozen")} → ${fmtText(baostock.blocked_until_iso)}` : t("dh_not_frozen"),
              !!baostock?.blocked_now
            )}
            {row(th, t("dh_f_year_blacklist"), fmtInt(baostock?.year_blacklist_events))}
          </div>
        </div>
      </div>

      {/* ─── 星耀 ↔ stockdb 对账（/compare） ─── */}
      <div className={card}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3 className={`flex items-center gap-2 text-sm font-semibold ${th.textPrimary}`}>
            <ArrowLeftRight className="h-4 w-4 text-teal-500" />
            {t("dh_compare")}
            {compare?.date ? (
              <span className={`text-xs font-normal ${th.textSecondary}`}>
                {fmtDay(compare.date)} · {fmtText(compare.source)}
              </span>
            ) : null}
          </h3>
          <div className="flex flex-wrap items-center gap-2">
            <label className={`text-[11px] ${th.textSecondary}`}>{t("dh_compare_date")}</label>
            <input
              value={compareDate}
              onChange={(e) => {
                setCompareDate(e.target.value);
                dateRef.current = e.target.value;
              }}
              placeholder="YYYYMMDD"
              maxLength={8}
              size={9}
              className={inputCls}
              aria-label={t("dh_compare_date")}
            />
            <label className={`text-[11px] ${th.textSecondary}`}>{t("dh_compare_sample")}</label>
            <input
              value={sampleText}
              onChange={(e) => {
                setSampleText(e.target.value);
                sampleRef.current = clampSample(e.target.value);
              }}
              inputMode="numeric"
              maxLength={3}
              size={4}
              className={inputCls}
              aria-label={t("dh_compare_sample")}
            />
            <button onClick={() => void runCompare(compareDate, sampleRef.current, true)} disabled={comparing} className={btn}>
              <RefreshCw className={`h-4 w-4 ${comparing ? "animate-spin" : ""}`} />
              {t("dh_compare_run")}
            </button>
          </div>
        </div>
        <p className={`mt-1 text-[11px] ${th.textSecondary}`}>{t("dh_compare_desc")}</p>

        {compareError && (
          <div className={`mt-3 rounded-lg border px-3 py-2 text-sm ${isDark ? "border-amber-500/30 bg-amber-500/10 text-amber-300" : "border-amber-200 bg-amber-50 text-amber-800"}`}>
            {compareError}
          </div>
        )}

        {compare && compare.available !== false ? (
          <>
            <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
              {compareStats.map((c) => (
                <div key={c.label} className={`rounded-lg border ${th.border} ${th.inner} px-3 py-2`}>
                  <div className={`text-[11px] uppercase tracking-wide ${th.textSecondary}`}>{c.label}</div>
                  <div className={`mt-1 break-all font-mono text-sm font-semibold ${th.textPrimary}`}>
                    {c.stat && c.key ? fmtRel(c.stat[c.key]) : (c.value ?? DASH)}
                  </div>
                </div>
              ))}
            </div>

            <div className={`mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] ${th.textSecondary}`}>
              <span>{t("dh_compare_n")}: {fmtInt(compare.sample_codes)}</span>
              <span>{t("dh_compare_requested")}: {fmtInt(compare.codes_requested)}</span>
              <span>{t("dh_compare_returned")}: {fmtInt(compare.codes_returned)}</span>
              <span>{t("dh_diff_rows")}: {fmtInt(compare.rows_compared)}</span>
              <span>{t("dh_compare_skip_no_xingyao")}: {fmtInt(compare.skipped?.no_xingyao_row)}</span>
              <span>{t("dh_compare_skip_no_mirror")}: {fmtInt(compare.skipped?.no_mirror_row)}</span>
              {compare.cached ? <span>{t("dh_compare_cached")}</span> : null}
              {(compare.flagged_over_1pct ?? 0) > 0 ? (
                <span className={isDark ? "text-amber-400" : "text-amber-700"}>{t("dh_compare_over")}</span>
              ) : (
                <span className="text-emerald-500">{t("dh_compare_within")}</span>
              )}
            </div>

            <div className="mt-3 overflow-x-auto">
              <table className="min-w-full text-sm">
                <thead>
                  <tr>
                    <th className={th.th}>{t("dh_col_code")}</th>
                    <th className={th.th}>{t("dh_col_date")}</th>
                    <th className={th.th}>{t("dh_col_close")}</th>
                    <th className={th.th}>{t("dh_col_volume")}</th>
                    <th className={th.th}>{t("dh_col_amount")}</th>
                    <th className={th.th}>{t("dh_col_max")}</th>
                  </tr>
                </thead>
                <tbody className={th.divide}>
                  {(compare.worst ?? []).map((w) => (
                    <tr key={`${w.code}-${w.date}`}>
                      <td className={`${th.td} font-mono`}>{w.code}</td>
                      <td className={`${th.td} font-mono`}>{fmtDay(w.date)}</td>
                      <td className={`${th.td} font-mono`}>{fmtRel(w.close_rel)}</td>
                      <td className={`${th.td} font-mono`}>{fmtRel(w.volume_rel)}</td>
                      <td className={`${th.td} font-mono`}>{fmtRel(w.amount_rel)}</td>
                      <td className={`${th.td} font-mono ${(w.max_rel ?? 0) > 0.01 ? "text-amber-500" : ""}`}>{fmtRel(w.max_rel)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {(compare.worst ?? []).length === 0 ? (
                <p className={`py-3 text-center text-sm ${th.textSecondary}`}>{t("dh_none")}</p>
              ) : null}
            </div>
          </>
        ) : compareError ? null : (
          <p className={`mt-2 text-sm ${th.textSecondary}`}>{t("dh_loading")}</p>
        )}
      </div>

      {/* ─── 真异常（/anomalies）与停牌占位行（方案A：两者不混算） ─── */}
      <div className={card}>
        <h3 className={`flex items-center gap-2 text-sm font-semibold ${th.textPrimary}`}>
          <AlertTriangle className={`h-4 w-4 ${anomalies?.count || summary?.audit?.anomaly_files ? "text-amber-500" : "text-emerald-500"}`} />
          {t("dh_anomalies")}
          <span className={`text-xs font-normal ${th.textSecondary}`}>
            ({fmtInt(anomalies?.count ?? summary?.audit?.anomaly_files)})
          </span>
        </h3>
        {anomalies?.items && anomalies.items.length > 0 ? (
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-full text-sm">
              <thead>
                <tr>
                  <th className={th.th}>{t("dh_col_code")}</th>
                  <th className={th.th}>{t("dh_col_viol")}</th>
                </tr>
              </thead>
              <tbody className={th.divide}>
                {anomalies.items.map((a) => (
                  <tr key={a.code}>
                    <td className={`${th.td} font-mono`}>{a.code}</td>
                    <td className={th.td}>{a.ohlc_violations ?? a.error ?? DASH}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className={`mt-2 flex items-center gap-2 text-sm ${th.textSecondary}`}>
            <CheckCircle2 className="h-4 w-4 text-emerald-500" /> {t("dh_ok")}
          </p>
        )}

        {/* 停牌占位行：不是行情缺陷，单独列在这里 */}
        <div className={`mt-4 border-t pt-3 ${th.border}`}>
          <h4 className={`flex items-center gap-2 text-sm font-semibold ${th.textPrimary}`}>
            <Snowflake className={`h-4 w-4 ${placeholderRows ? "text-sky-500" : "text-emerald-500"}`} />
            {t("dh_placeholder")}
            <span className={`text-xs font-normal ${th.textSecondary}`}>({fmtInt(placeholderRows)})</span>
          </h4>
          <p className={`mt-1 text-xs ${th.textSecondary}`}>{t("dh_placeholder_note")}</p>
          {placeholder && placeholder.available ? (
            <>
              <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                {[
                  { label: t("dh_placeholder_rows"), value: fmtInt(placeholder.rows) },
                  { label: t("dh_placeholder_files"), value: fmtInt(placeholder.files) },
                  { label: t("dh_placeholder_unmarked"), value: fmtInt(placeholder.unmarked_placeholder_rows) },
                  { label: t("dh_placeholder_unclassified"), value: fmtInt(placeholder.unclassified_zero_volume) },
                ].map((item) => (
                  <div key={item.label} className={innerCard}>
                    <p className={`text-[11px] uppercase tracking-wider ${th.textSecondary}`}>{item.label}</p>
                    <p className={`mt-1 text-xl font-semibold ${th.textPrimary}`}>{item.value}</p>
                  </div>
                ))}
              </div>
              <p className={`mt-3 text-xs ${th.textSecondary}`}>
                {(placeholder.definition && (placeholder as Record<string, any>)[lang]) ||
                  (typeof placeholder.definition === "string" ? placeholder.definition : "")}
              </p>
              {placeholderKinds.length > 0 && (
                <div className="mt-3 overflow-x-auto">
                  <table className="min-w-full text-sm">
                    <thead>
                      <tr>
                        <th className={th.th}>{t("dh_placeholder_kind")}</th>
                        <th className={th.th}>{t("dh_col_rows")}</th>
                      </tr>
                    </thead>
                    <tbody className={th.divide}>
                      {placeholderKinds.map(([kind, count]) => (
                        <tr key={kind}>
                          <td className={th.td}>
                            {placeholderKindLabel(kind)}
                            <span className={`ml-2 font-mono text-xs ${th.textSecondary}`}>{kind}</span>
                          </td>
                          <td className={th.td}>{fmtInt(count)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {placeholderYears.length > 0 && (
                <div className="mt-3 overflow-x-auto">
                  <h5 className={`text-xs font-semibold ${th.textSecondary}`}>{t("dh_placeholder_years")}</h5>
                  <table className="mt-1 min-w-full text-sm">
                    <thead>
                      <tr>
                        <th className={th.th}>{t("dh_col_first")}</th>
                        <th className={th.th}>{t("dh_col_rows")}</th>
                        <th className={th.th}>{t("dh_placeholder_rows")}</th>
                      </tr>
                    </thead>
                    <tbody className={th.divide}>
                      {placeholderYears.map(([year, info]) => (
                        <tr key={year}>
                          <td className={`${th.td} font-mono`}>{year}</td>
                          <td className={th.td}>{fmtInt(info?.total)}</td>
                          <td className={th.td}>
                            {fmtInt(info?.ohl_zero)} / {fmtInt(info?.zero_volume_frozen)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {(placeholder.samples ?? []).length > 0 && (
                <div className="mt-3 overflow-x-auto">
                  <h5 className={`text-xs font-semibold ${th.textSecondary}`}>{t("dh_placeholder_samples")}</h5>
                  <table className="mt-1 min-w-full text-sm">
                    <thead>
                      <tr>
                        <th className={th.th}>{t("dh_col_code")}</th>
                        <th className={th.th}>{t("dh_col_date")}</th>
                        <th className={th.th}>{t("dh_placeholder_kind")}</th>
                        <th className={th.th}>{t("dh_placeholder_ohl")}</th>
                        <th className={th.th}>{t("dh_placeholder_close")}</th>
                      </tr>
                    </thead>
                    <tbody className={th.divide}>
                      {(placeholder.samples ?? []).map((s, i) => (
                        <tr key={`${s.code}-${s.date}-${i}`}>
                          <td className={`${th.td} font-mono`}>{s.code ?? DASH}</td>
                          <td className={`${th.td} font-mono`}>{fmtDay(s.date)}</td>
                          <td className={th.td}>{placeholderKindLabel(s.kind || "")}</td>
                          <td className={th.td}>
                            {s.open == null || s.kind === "ohl_zero"
                              ? t("dh_placeholder_nan")
                              : `${s.open} / ${s.high} / ${s.low}`}
                          </td>
                          <td className={`${th.td} font-mono`}>{s.close ?? DASH}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          ) : (
            <p className={`mt-2 text-sm ${th.textSecondary}`}>
              {t("dh_placeholder_unavailable")}: {fmtText(placeholder?.reason)}
            </p>
          )}
        </div>
      </div>

      {/* ─── 镜像覆盖细节（保留） ─── */}
      <div className="grid gap-4 lg:grid-cols-2">
        <div className={card}>
          <h3 className={`text-sm font-semibold ${th.textPrimary}`}>{t("dh_first_year")}</h3>
          <div className="mt-3 space-y-1.5">
            {years.map(([y, v]) => (
              <div key={y} className="flex items-center gap-2">
                <span className={`w-10 text-xs ${th.textSecondary}`}>{y}</span>
                <div className={`h-3 flex-1 overflow-hidden rounded ${isDark ? "bg-[#21262d]" : "bg-gray-100"}`}>
                  <div className="h-full rounded bg-rose-500/70" style={{ width: `${Math.max(2, (v / maxYear) * 100)}%` }} />
                </div>
                <span className={`w-14 text-right text-xs ${th.textSecondary}`}>{fmtInt(v)}</span>
              </div>
            ))}
          </div>
        </div>

        <div className={card}>
          <h3 className={`text-sm font-semibold ${th.textPrimary}`}>
            {t("dh_short_history")}{" "}
            <span className={`text-xs font-normal ${th.textSecondary}`}>({fmtInt(summary?.short_history_count)})</span>
          </h3>
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-full text-sm">
              <thead>
                <tr>
                  <th className={th.th}>{t("dh_col_code")}</th>
                  <th className={th.th}>{t("dh_col_rows")}</th>
                  <th className={th.th}>{t("dh_col_first")}</th>
                </tr>
              </thead>
              <tbody className={th.divide}>
                {(summary?.short_history_sample ?? []).map((s) => (
                  <tr key={s.code}>
                    <td className={`${th.td} font-mono`}>{s.code}</td>
                    <td className={th.td}>{fmtInt(s.rows)}</td>
                    <td className={`${th.td} font-mono`}>{fmtDay(s.first)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
