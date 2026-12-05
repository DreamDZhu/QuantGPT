import { useCallback, useEffect, useState } from "react";
import { Activity, AlertTriangle, CheckCircle2, Database, RefreshCw } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

interface Summary {
  built_at: string | null;
  files: number | null;
  total_rows: number | null;
  codes_in_snapshot: number;
  codes_in_mirror: number;
  missing_count: number;
  missing_from_mirror: string[];
  first_year_histogram: Record<string, number>;
  latest_date: string | null;
  short_history_count: number;
  short_history_sample: { code: string; rows: number; first: number | null }[];
  audit: {
    file: string | null;
    mtime: number | null;
    anomaly_files: number | null;
    latest_date: string | null;
  };
}

interface Anomaly {
  code: string;
  ohlc_violations?: number;
  error?: string;
}

interface Diff {
  sample_codes: number;
  rows_compared: number;
  median_abs_rel_diff: number;
  p95_abs_rel_diff: number;
  max_abs_rel_diff: number;
  worst_codes: { code: string; rows: number; median_rel_diff: number; max_rel_diff: number }[];
  window_days: number;
}

const fmt = (n: number | null | undefined) =>
  n == null ? "-" : n.toLocaleString("en-US");

export default function DataHealth() {
  const { isDark } = useColorMode();
  const { t } = useLang();

  const [summary, setSummary] = useState<Summary | null>(null);
  const [anomalies, setAnomalies] = useState<Anomaly[] | null>(null);
  const [diff, setDiff] = useState<Diff | null>(null);
  const [loading, setLoading] = useState(true);
  const [auditing, setAuditing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const surface = isDark ? "bg-[#0d1117]" : "bg-white";
  const border = isDark ? "border-[#21262d]" : "border-gray-200";
  const textPrimary = isDark ? "text-gray-100" : "text-gray-900";
  const textSecondary = isDark ? "text-gray-400" : "text-gray-500";
  const thClass = `text-left px-6 py-3 text-xs font-semibold uppercase tracking-wider ${isDark ? "text-gray-500" : "text-gray-400"}`;
  const tdClass = `px-6 py-3 text-sm ${textPrimary}`;

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const r = await fetch("/api/v1/data-health/summary");
      if (!r.ok) throw new Error(await r.text());
      setSummary(await r.json());
      const a = await fetch("/api/v1/data-health/anomalies?limit=50");
      if (a.ok) {
        const data = await a.json();
        setAnomalies(data.items || []);
      }
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  const loadDiff = useCallback(async (refresh = false) => {
    try {
      const r = await fetch(`/api/v1/data-health/diff?refresh=${refresh ? "true" : "false"}`);
      if (r.ok) setDiff(await r.json());
    } catch {
      /* ignore */
    }
  }, []);

  const runAudit = useCallback(async () => {
    setAuditing(true);
    try {
      await fetch("/api/v1/data-health/audit", { method: "POST" });
      await load();
    } finally {
      setAuditing(false);
    }
  }, [load]);

  useEffect(() => {
    load();
    loadDiff();
  }, [load, loadDiff]);

  if (loading) {
    return <div className={`rounded-xl border ${border} ${surface} p-8 text-center ${textSecondary}`}>{t("dh_loading")}</div>;
  }
  if (error) {
    return <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700">{error}</div>;
  }
  if (!summary) return null;

  const years = Object.entries(summary.first_year_histogram);
  const maxYear = Math.max(...years.map(([, v]) => v), 1);

  const cards = [
    { label: t("dh_built_at"), value: summary.built_at ?? "-" },
    { label: t("dh_codes"), value: `${fmt(summary.codes_in_mirror)} / ${fmt(summary.codes_in_snapshot)}` },
    { label: t("dh_rows"), value: fmt(summary.total_rows) },
    { label: t("dh_latest"), value: summary.latest_date ?? "-" },
    { label: t("dh_anomaly_files"), value: fmt(summary.audit.anomaly_files) },
    { label: t("dh_missing"), value: fmt(summary.missing_count) },
  ];

  return (
    <div className="space-y-4">
      {/* 头部 */}
      <div className={`rounded-xl border ${border} ${surface} p-5`}>
        <div className="flex items-center justify-between gap-4">
          <div className="flex items-center gap-2">
            <Activity className={`h-5 w-5 ${isDark ? "text-rose-400" : "text-rose-600"}`} />
            <h2 className={`text-lg font-semibold ${textPrimary}`}>{t("dh_title")}</h2>
            <span className={`text-xs ${textSecondary}`}>{summary.audit.file ?? ""}</span>
          </div>
          <button
            onClick={runAudit}
            disabled={auditing}
            className={`inline-flex items-center gap-2 rounded-lg px-3 py-1.5 text-sm font-medium border ${border} ${isDark ? "text-gray-200 hover:bg-[#1c2128]" : "text-gray-700 hover:bg-slate-50"} disabled:opacity-50`}
          >
            <RefreshCw className={`h-4 w-4 ${auditing ? "animate-spin" : ""}`} />
            {t("dh_run_audit")}
          </button>
        </div>

        {/* 指标卡 */}
        <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
          {cards.map((c) => (
            <div key={c.label} className={`rounded-lg border ${border} ${isDark ? "bg-[#161b22]" : "bg-gray-50/80"} px-3 py-2`}>
              <div className={`text-[11px] uppercase tracking-wide ${textSecondary}`}>{c.label}</div>
              <div className={`mt-1 text-sm font-semibold ${textPrimary} break-all`}>{c.value}</div>
            </div>
          ))}
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {/* 历史起点分布 */}
        <div className={`rounded-xl border ${border} ${surface} p-5`}>
          <h3 className={`text-sm font-semibold ${textPrimary}`}>{t("dh_first_year")}</h3>
          <div className="mt-3 space-y-1.5">
            {years.map(([y, v]) => (
              <div key={y} className="flex items-center gap-2">
                <span className={`w-10 text-xs ${textSecondary}`}>{y}</span>
                <div className={`flex-1 h-3 rounded ${isDark ? "bg-[#21262d]" : "bg-gray-100"} overflow-hidden`}>
                  <div
                    className="h-full rounded bg-rose-500/70"
                    style={{ width: `${Math.max(2, (v / maxYear) * 100)}%` }}
                  />
                </div>
                <span className={`w-14 text-right text-xs ${textSecondary}`}>{fmt(v)}</span>
              </div>
            ))}
          </div>
        </div>

        {/* 短历史 */}
        <div className={`rounded-xl border ${border} ${surface} p-5`}>
          <h3 className={`text-sm font-semibold ${textPrimary}`}>
            {t("dh_short_history")} <span className={`text-xs font-normal ${textSecondary}`}>({summary.short_history_count})</span>
          </h3>
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-full text-sm">
              <thead>
                <tr>
                  <th className={thClass}>{t("dh_col_code")}</th>
                  <th className={thClass}>{t("dh_col_rows")}</th>
                  <th className={thClass}>{t("dh_col_first")}</th>
                </tr>
              </thead>
              <tbody className={isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100"}>
                {summary.short_history_sample.map((s) => (
                  <tr key={s.code}>
                    <td className={`${tdClass} font-mono`}>{s.code}</td>
                    <td className={tdClass}>{fmt(s.rows)}</td>
                    <td className={tdClass}>{s.first ?? "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* 异常明细 */}
      <div className={`rounded-xl border ${border} ${surface} p-5`}>
        <h3 className={`flex items-center gap-2 text-sm font-semibold ${textPrimary}`}>
          <AlertTriangle className={`h-4 w-4 ${summary.audit.anomaly_files ? "text-amber-500" : "text-emerald-500"}`} />
          {t("dh_anomalies")}
        </h3>
        {anomalies && anomalies.length > 0 ? (
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-full text-sm">
              <thead>
                <tr>
                  <th className={thClass}>{t("dh_col_code")}</th>
                  <th className={thClass}>{t("dh_col_viol")}</th>
                </tr>
              </thead>
              <tbody className={isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100"}>
                {anomalies.map((a) => (
                  <tr key={a.code}>
                    <td className={`${tdClass} font-mono`}>{a.code}</td>
                    <td className={tdClass}>{a.ohlc_violations ?? a.error ?? "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className={`mt-2 flex items-center gap-2 text-sm ${textSecondary}`}>
            <CheckCircle2 className="h-4 w-4 text-emerald-500" /> {t("dh_ok")}
          </p>
        )}
      </div>

      {/* 多源对账 */}
      <div className={`rounded-xl border ${border} ${surface} p-5`}>
        <div className="flex items-center justify-between">
          <h3 className={`flex items-center gap-2 text-sm font-semibold ${textPrimary}`}>
            <Database className="h-4 w-4 text-blue-500" />
            {t("dh_diff")}
            {diff && <span className={`text-xs font-normal ${textSecondary}`}>window {diff.window_days}d / {diff.sample_codes} codes</span>}
          </h3>
          <button
            onClick={() => loadDiff(true)}
            className={`text-xs underline ${textSecondary}`}
          >
            {t("dh_run_audit").split(" ")[0]} → refresh
          </button>
        </div>
        {diff ? (
          <>
            <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
              {[
                { label: t("dh_diff_median"), value: diff.median_abs_rel_diff },
                { label: t("dh_diff_p95"), value: diff.p95_abs_rel_diff },
                { label: t("dh_diff_max"), value: diff.max_abs_rel_diff },
                { label: t("dh_diff_rows"), value: diff.rows_compared },
              ].map((c) => (
                <div key={c.label} className={`rounded-lg border ${border} ${isDark ? "bg-[#161b22]" : "bg-gray-50/80"} px-3 py-2`}>
                  <div className={`text-[11px] uppercase tracking-wide ${textSecondary}`}>{c.label}</div>
                  <div className={`mt-1 text-sm font-semibold ${textPrimary}`}>
                    {typeof c.value === "number" ? c.value.toExponential(2) : c.value}
                  </div>
                </div>
              ))}
            </div>
            <div className="mt-3 overflow-x-auto">
              <table className="min-w-full text-sm">
                <thead>
                  <tr>
                    <th className={thClass}>{t("dh_col_code")}</th>
                    <th className={thClass}>{t("dh_col_rows")}</th>
                    <th className={thClass}>{t("dh_col_median")}</th>
                    <th className={thClass}>{t("dh_col_max")}</th>
                  </tr>
                </thead>
                <tbody className={isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100"}>
                  {diff.worst_codes.map((w) => (
                    <tr key={w.code}>
                      <td className={`${tdClass} font-mono`}>{w.code}</td>
                      <td className={tdClass}>{fmt(w.rows)}</td>
                      <td className={tdClass}>{w.median_rel_diff.toExponential(2)}</td>
                      <td className={tdClass}>{w.max_rel_diff.toExponential(2)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <p className={`mt-2 text-sm ${textSecondary}`}>{t("dh_loading")}</p>
        )}
      </div>
    </div>
  );
}
