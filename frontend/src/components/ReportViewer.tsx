import { useRef } from "react";
import { AlertTriangle, Download, Loader2 } from "lucide-react";
import { getReportUrl } from "../api/client";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import type { ReportStatus } from "../types/backtest";

interface Props {
  /** Q3: 报告异步生成 —— 任务刚完成时可能还没有 HTML，故可为 null */
  reportUrl: string | null;
  reportStatus?: ReportStatus;
  reportError?: string | null;
}

function getAuthReportUrl(reportUrl: string): string {
  const url = getReportUrl(reportUrl);
  const token = localStorage.getItem("quantgpt_access_token");
  if (!token) return url;
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}token=${encodeURIComponent(token)}`;
}

export default function ReportViewer({ reportUrl, reportStatus, reportError }: Props) {
  const { isDark } = useColorMode();
  const { t } = useLang();
  const iframeRef = useRef<HTMLIFrameElement>(null);

  // 旧任务数据没有 report_status：有 URL 视为 ready，没有视为生成中
  const status: ReportStatus = reportStatus ?? (reportUrl ? "ready" : "generating");
  const url = reportUrl ? getAuthReportUrl(reportUrl) : "";

  const onIframeLoad = () => {
    if (!isDark) return;
    try {
      const doc = iframeRef.current?.contentDocument;
      if (!doc) return;
      const style = doc.createElement('style');
      style.textContent = `
        body { background: #111827 !important; color: #e5e7eb !important; }
        table { color: #d1d5db !important; border-color: #374151 !important; }
        th { background: #1f2937 !important; color: #f3f4f6 !important; border-color: #374151 !important; }
        td { border-color: #374151 !important; }
        tr:nth-child(even) { background: #1f2937 !important; }
        tr:nth-child(odd) { background: #111827 !important; }
        h1, h2, h3, h4, h5, h6 { color: #f9fafb !important; }
        a { color: #60a5fa !important; }
        .container, .row, div { background-color: inherit; }
        img { filter: invert(0.88) hue-rotate(180deg); }
      `;
      doc.head.appendChild(style);
    } catch (e) {
      // Cross-origin iframe, can't inject CSS
    }
  };

  const textTitle = isDark ? "text-gray-300" : "text-gray-700";
  const textMuted = isDark ? "text-gray-400" : "text-gray-500";

  return (
    <div className={`rounded-xl border ${isDark ? "border-gray-700 bg-gray-900" : "border-gray-200 bg-white"} overflow-hidden`}>
      <div className={`px-4 py-3 border-b ${isDark ? "border-gray-700" : "border-gray-100"} flex items-center justify-between`}>
        <span className={`text-sm font-medium ${textTitle}`}>{t("report_detail_title")}</span>

        {status === "ready" && (
          <a
            href={url}
            download
            className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700 transition-colors"
          >
            <Download className="h-4 w-4" />
            {t("download_report")}
          </a>
        )}

        {status === "generating" && (
          <button
            type="button"
            disabled
            aria-disabled="true"
            title={t("report_generating")}
            className="inline-flex items-center gap-1.5 rounded-lg bg-gray-200 px-3 py-1.5 text-sm font-medium text-gray-500 cursor-not-allowed opacity-70"
          >
            <Loader2 className="h-4 w-4 animate-spin" />
            {t("report_generating")}
          </button>
        )}

        {status === "failed" && (
          <span className="inline-flex items-center gap-1.5 rounded-lg bg-red-50 px-3 py-1.5 text-sm font-medium text-red-600">
            <AlertTriangle className="h-4 w-4" />
            {t("report_failed")}
          </span>
        )}
      </div>

      {status === "ready" ? (
        <iframe
          ref={iframeRef}
          src={url}
          className={`w-full h-[800px] border-0 ${isDark ? "bg-gray-900" : ""}`}
          title="Backtest Report"
          onLoad={onIframeLoad}
        />
      ) : (
        <div className="px-4 py-4">
          <p className={`text-sm ${status === "failed" ? "text-red-600" : textMuted}`}>
            {status === "generating" ? t("report_generating") : t("report_failed")}
          </p>
          <p className={`mt-1 text-xs ${textMuted}`}>
            {status === "generating" ? t("report_generating_hint") : t("report_failed_hint")}
          </p>
          {status === "failed" && reportError && (
            <p className={`mt-2 text-xs font-mono break-all ${isDark ? "text-gray-500" : "text-gray-400"}`}>{reportError}</p>
          )}
        </div>
      )}
    </div>
  );
}
