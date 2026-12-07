import { UNIVERSE_OPTIONS } from "./AdvancedSettings";
import { useCallback, useEffect, useRef, useState } from "react";
import { ExternalLink, Link2, Pencil, Plus, Search, Star, Trash2 } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import { getReportUrl } from "../api/client";
import {
  ApiError,
  FACTOR_CATEGORIES,
  createFactor,
  deleteFactor,
  fetchFactors,
  linkFactorReport,
  updateFactor,
} from "../api/factorLibrary";
import type { FactorCategory, FactorListResponse, SavedFactor } from "../api/factorLibrary";
import { CATEGORY_LABEL_KEY } from "../utils/factorCategories";

type CategoryFilter = FactorCategory | "all";

const CATEGORY_BADGE: Record<FactorCategory, string> = {
  momentum: "bg-blue-50 text-blue-700 border-blue-200",
  reversal: "bg-violet-50 text-violet-700 border-violet-200",
  volatility: "bg-rose-50 text-rose-700 border-rose-200",
  volume_price: "bg-emerald-50 text-emerald-700 border-emerald-200",
  fundamental: "bg-amber-50 text-amber-700 border-amber-200",
  custom: "bg-gray-100 text-gray-600 border-gray-200",
};

const RATING_BADGE: Record<string, string> = {
  A: "bg-emerald-50 text-emerald-700 border-emerald-200",
  B: "bg-sky-50 text-sky-700 border-sky-200",
  C: "bg-amber-50 text-amber-700 border-amber-200",
  D: "bg-red-50 text-red-600 border-red-200",
};

interface Notice {
  tone: "ok" | "err";
  text: string;
}

function toNumber(value: unknown): number | null {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function formatPercent(value: unknown): string | null {
  const n = toNumber(value);
  return n == null ? null : `${(n * 100).toFixed(1)}%`;
}

function parseTags(raw: string): string[] {
  return raw
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);
}

function errorText(reason: unknown, template: string, fallback: string): string {
  const message =
    reason instanceof ApiError && reason.message
      ? reason.message
      : reason instanceof Error && reason.message
        ? reason.message
        : fallback;
  return template.replace("%REASON%", message);
}

export default function FactorLibraryPage({ onChanged }: { onChanged?: () => void }) {
  const { isDark } = useColorMode();
  const { t } = useLang();

  const [data, setData] = useState<FactorListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [category, setCategory] = useState<CategoryFilter>("all");
  const [query, setQuery] = useState("");
  const [universe, setUniverse] = useState("");
  const requestId = useRef(0);
  const [creating, setCreating] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  const surface = isDark ? "bg-gray-900 border-gray-700" : "bg-white border-gray-200";
  const subtle = isDark ? "bg-gray-800 border-gray-700" : "bg-gray-50 border-gray-200";
  const textPrimary = isDark ? "text-gray-100" : "text-gray-900";
  const textMuted = isDark ? "text-gray-400" : "text-gray-500";
  const field = `mt-1 block w-full rounded-lg border px-3 py-2 text-sm focus:outline-none focus:ring-2 ${
    isDark
      ? "border-gray-700 bg-gray-800 text-gray-100 focus:ring-teal-500/20 focus:border-teal-500"
      : "border-gray-200 bg-white focus:ring-teal-500/20 focus:border-teal-500"
  }`;

  const load = useCallback(
    async (filter: CategoryFilter, search: string, pool: string) => {
      const id = ++requestId.current;
      setLoading(true);
      try {
        const result = await fetchFactors({
          category: filter === "all" ? undefined : filter,
          q: search.trim() || undefined,
          universe: pool || undefined,
        });
        if (id === requestId.current) setData(result);
      } catch (err) {
        if (id === requestId.current) setNotice({ tone: "err", text: errorText(err, t("fl_fetch_failed"), "fetch failed") });
      } finally {
        if (id === requestId.current) setLoading(false);
      }
    },
    [t],
  );

  // 搜索输入防抖 250ms：因子库是本机数据，但仍不该每敲一个字就打一次接口
  useEffect(() => {
    const timer = setTimeout(() => load(category, query, universe), 250);
    return () => { clearTimeout(timer); requestId.current++; };
  }, [category, query, universe, load]);

  const refresh = useCallback(() => {
    void load(category, query, universe);
    onChanged?.();
  }, [load, category, query, universe, onChanged]);

  const handleCreate = async (payload: {
    name: string;
    expression: string;
    note: string;
    tags: string;
    category: FactorCategory | "auto";
  }) => {
    const expression = payload.expression.trim();
    if (!expression) {
      setNotice({ tone: "err", text: t("fl_expression_required") });
      return;
    }
    try {
      const factor = await createFactor({
        expression,
        name: payload.name.trim() || undefined,
        note: payload.note.trim() || undefined,
        tags: parseTags(payload.tags),
        category: payload.category === "auto" ? undefined : payload.category,
      });
      setCreating(false);
      setNotice({ tone: "ok", text: `${t("fl_created")}: ${factor.name || factor.expression}` });
      refresh();
    } catch (err) {
      setNotice({ tone: "err", text: errorText(err, t("fl_create_failed"), "unknown error") });
    }
  };

  const handleUpdate = async (
    factor: SavedFactor,
    payload: { name: string; note: string; tags: string; category: FactorCategory },
  ) => {
    try {
      await updateFactor(factor.id, {
        name: payload.name,
        note: payload.note,
        tags: parseTags(payload.tags),
        category: payload.category,
      });
      setEditingId(null);
      setNotice({ tone: "ok", text: t("fl_updated") });
      refresh();
    } catch (err) {
      setNotice({ tone: "err", text: errorText(err, t("fl_update_failed"), "unknown error") });
    }
  };

  const handleDelete = async (factor: SavedFactor) => {
    if (!window.confirm(t("fl_delete_confirm"))) return;
    try {
      await deleteFactor(factor.id);
      if (expandedId === factor.id) setExpandedId(null);
      refresh();
    } catch (err) {
      setNotice({ tone: "err", text: errorText(err, t("fl_delete_failed"), "unknown error") });
    }
  };

  const handleLinkReport = async (factor: SavedFactor, taskId: string) => {
    const trimmed = taskId.trim();
    if (!trimmed) return;
    try {
      await linkFactorReport(factor.id, trimmed);
      setNotice({ tone: "ok", text: t("fl_linked") });
      refresh();
    } catch (err) {
      setNotice({ tone: "err", text: errorText(err, t("fl_link_failed"), "unknown error") });
    }
  };

  const counts = data?.categories ?? ({} as Record<FactorCategory, number>);
  const factors = data?.factors ?? [];
  const totalCount = FACTOR_CATEGORIES.reduce((sum, key) => sum + (counts[key] ?? 0), 0);

  return (
    <div className="flex gap-4">
      {/* 左侧：搜索 + 分类 */}
      <aside className="w-56 shrink-0 space-y-3">
        <div className={`rounded-xl border p-3 ${surface}`}>
          <div className="relative">
            <Search className={`h-3.5 w-3.5 absolute left-2.5 top-2.5 ${textMuted}`} />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t("fl_search_placeholder")}
              className={`block w-full rounded-lg border py-2 pl-8 pr-2 text-sm focus:outline-none focus:ring-2 ${
                isDark
                  ? "border-gray-700 bg-gray-800 text-gray-100 placeholder:text-gray-500 focus:ring-teal-500/20 focus:border-teal-500"
                  : "border-gray-200 bg-white placeholder:text-gray-400 focus:ring-teal-500/20 focus:border-teal-500"
              }`}
            />
          </div>
        </div>

        <label className={`block rounded-xl border p-3 text-xs ${surface} ${textMuted}`}>
          {t("fl_universe_filter")}
          <select className={field} value={universe} onChange={(event) => setUniverse(event.target.value)}>
            <option value="">{t("fl_all_universes")}</option>
            {UNIVERSE_OPTIONS.map(({ value, labelKey }) => <option key={value} value={value}>{t(labelKey)}</option>)}
            <option value="unclassified">{t("fl_unclassified_universe")}</option>
          </select>
        </label>

        <nav className={`rounded-xl border p-2 ${surface}`}>
          <button
            type="button"
            onClick={() => setCategory("all")}
            className={`w-full flex items-center justify-between px-2.5 py-2 rounded-lg text-sm transition-colors ${
              category === "all"
                ? "bg-teal-50 text-teal-700 font-medium"
                : `${textPrimary} hover:bg-gray-50`
            }`}
          >
            <span>{t("cat_all")}</span>
            <span className={`text-xs ${textMuted}`}>{totalCount}</span>
          </button>
          {FACTOR_CATEGORIES.map((key) => (
            <button
              key={key}
              type="button"
              onClick={() => setCategory(key)}
              className={`w-full flex items-center justify-between px-2.5 py-2 rounded-lg text-sm transition-colors ${
                category === key
                  ? "bg-teal-50 text-teal-700 font-medium"
                  : `${textPrimary} hover:bg-gray-50`
              }`}
            >
              <span>{t(CATEGORY_LABEL_KEY[key])}</span>
              <span className={`text-xs ${textMuted}`}>{counts[key] ?? 0}</span>
            </button>
          ))}
        </nav>

        <button
          type="button"
          onClick={() => setCreating((v) => !v)}
          className="w-full inline-flex items-center justify-center gap-2 rounded-xl px-3 py-2.5 text-sm font-medium text-white bg-teal-600 hover:bg-teal-700 transition-colors"
        >
          <Plus className="h-4 w-4" />
          {t("fl_new_factor")}
        </button>
      </aside>

      {/* 右侧：因子卡片 */}
      <main className="min-w-0 flex-1 space-y-3">
        {notice && (
          <div
            className={`rounded-xl border px-3 py-2 text-sm ${
              notice.tone === "ok"
                ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                : "border-red-200 bg-red-50 text-red-700"
            }`}
          >
            {notice.text}
          </div>
        )}

        {creating && (
          <CreateFactorForm
            field={field}
            subtle={subtle}
            textPrimary={textPrimary}
            textMuted={textMuted}
            onCancel={() => setCreating(false)}
            onSubmit={handleCreate}
          />
        )}

        {loading && !data ? (
          <div className={`rounded-xl border px-4 py-8 text-center text-sm ${surface} ${textMuted}`}>
            {t("fl_loading")}
          </div>
        ) : factors.length === 0 ? (
          <div className={`rounded-xl border px-4 py-12 text-center ${surface}`}>
            <Star className={`h-8 w-8 mx-auto mb-2 ${isDark ? "text-gray-700" : "text-gray-300"}`} />
            <p className={`text-sm ${textPrimary}`}>{t("fl_empty")}</p>
            <p className={`mt-1 text-xs ${textMuted}`}>{t("fl_empty_hint")}</p>
          </div>
        ) : (
          <>
            <p className={`text-xs ${textMuted}`}>
              {t("fl_count").replace("%COUNT%", String(data?.total ?? 0))}
              {category !== "all" ? ` · ${t(CATEGORY_LABEL_KEY[category])}` : ""}
            </p>
            {factors.map((factor) => (
              <FactorCard
                key={factor.id}
                factor={factor}
                expanded={expandedId === factor.id}
                editing={editingId === factor.id}
                field={field}
                subtle={subtle}
                textPrimary={textPrimary}
                textMuted={textMuted}
                onToggle={() =>
                  setExpandedId((current) => (current === factor.id ? null : factor.id))
                }
                onEdit={() => setEditingId(factor.id)}
                onStopEditing={() => setEditingId(null)}
                onDelete={() => void handleDelete(factor)}
                onUpdate={(payload) => void handleUpdate(factor, payload)}
                onLinkReport={(taskId) => void handleLinkReport(factor, taskId)}
              />
            ))}
          </>
        )}
      </main>
    </div>
  );
}

function CreateFactorForm({
  field,
  subtle,
  textPrimary,
  textMuted,
  onCancel,
  onSubmit,
}: {
  field: string;
  subtle: string;
  textPrimary: string;
  textMuted: string;
  onCancel: () => void;
  onSubmit: (payload: {
    name: string;
    expression: string;
    note: string;
    tags: string;
    category: FactorCategory | "auto";
  }) => void;
}) {
  const { t } = useLang();
  const [name, setName] = useState("");
  const [expression, setExpression] = useState("");
  const [note, setNote] = useState("");
  const [tags, setTags] = useState("");
  const [category, setCategory] = useState<FactorCategory | "auto">("auto");

  return (
    <form
      className={`rounded-xl border p-4 space-y-3 ${subtle}`}
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit({ name, expression, note, tags, category });
      }}
    >
      <p className={`text-sm font-medium ${textPrimary}`}>{t("fl_new_factor")}</p>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <label className="block">
          <span className={`text-xs ${textMuted}`}>{t("fl_name")}</span>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={t("fl_name_placeholder")}
            className={field}
          />
        </label>
        <label className="block">
          <span className={`text-xs ${textMuted}`}>{t("fl_category")}</span>
          <select value={category} onChange={(e) => setCategory(e.target.value as FactorCategory | "auto")} className={field}>
            <option value="auto">{t("fl_category_auto")}</option>
            {FACTOR_CATEGORIES.map((key) => (
              <option key={key} value={key}>
                {t(CATEGORY_LABEL_KEY[key])}
              </option>
            ))}
          </select>
        </label>
        <label className="block sm:col-span-2">
          <span className={`text-xs ${textMuted}`}>{t("fl_expression")}</span>
          <textarea
            value={expression}
            onChange={(e) => setExpression(e.target.value)}
            rows={2}
            placeholder="rank(ts_delta(close, 20))"
            className={`${field} font-mono`}
          />
        </label>
        <label className="block">
          <span className={`text-xs ${textMuted}`}>{t("fl_tags")}</span>
          <input value={tags} onChange={(e) => setTags(e.target.value)} className={field} />
        </label>
        <label className="block">
          <span className={`text-xs ${textMuted}`}>{t("fl_note")}</span>
          <input value={note} onChange={(e) => setNote(e.target.value)} className={field} />
        </label>
      </div>
      <div className="flex justify-end gap-2">
        <button
          type="button"
          onClick={onCancel}
          className={`px-3 py-1.5 rounded-lg text-sm ${textMuted} hover:bg-gray-100`}
        >
          {t("fl_cancel")}
        </button>
        <button
          type="submit"
          className="px-4 py-1.5 rounded-lg text-sm font-medium text-white bg-teal-600 hover:bg-teal-700"
        >
          {t("fl_create")}
        </button>
      </div>
    </form>
  );
}

function FactorCard({
  factor,
  expanded,
  editing,
  field,
  subtle,
  textPrimary,
  textMuted,
  onToggle,
  onEdit,
  onStopEditing,
  onDelete,
  onUpdate,
  onLinkReport,
}: {
  factor: SavedFactor;
  expanded: boolean;
  editing: boolean;
  field: string;
  subtle: string;
  textPrimary: string;
  textMuted: string;
  onToggle: () => void;
  onEdit: () => void;
  onStopEditing: () => void;
  onDelete: () => void;
  onUpdate: (payload: { name: string; note: string; tags: string; category: FactorCategory }) => void;
  onLinkReport: (taskId: string) => void;
}) {
  const { isDark } = useColorMode();
  const { t } = useLang();
  const [name, setName] = useState(factor.name ?? "");
  const [note, setNote] = useState(factor.note ?? "");
  const [tags, setTags] = useState((factor.tags ?? []).join(", "));
  const [category, setCategory] = useState<FactorCategory>(factor.category);
  const [taskId, setTaskId] = useState("");

  const metrics = factor.metrics as Record<string, unknown> | null;
  const summary = factor.backtest_summary as Record<string, unknown> | null;
  const sharpe = metrics ? toNumber(metrics.sharpe) : null;
  const cagr = metrics ? formatPercent(metrics.cagr) : null;
  const rankIc = summary ? toNumber(summary.rank_ic_mean) : null;
  const rating = typeof factor.rating === "string" ? factor.rating : null;

  return (
    <article className={`rounded-xl border ${subtle}`}>
      <div className="p-4 space-y-2">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h3 className={`text-sm font-semibold ${textPrimary}`}>
                {factor.name || factor.expression}
              </h3>
              <span className={`px-2 py-0.5 rounded-md text-[11px] font-medium border ${CATEGORY_BADGE[factor.category]}`}>
                {t(CATEGORY_LABEL_KEY[factor.category])}
              </span>
              <span className={`text-[11px] ${textMuted}`}>
                {t(factor.category_source === "manual" ? "cat_source_manual" : "cat_source_auto")}
              </span>
              {rating && (
                <span
                  className={`px-2 py-0.5 rounded-md text-[11px] font-bold border ${
                    RATING_BADGE[rating] ?? "bg-gray-100 text-gray-600 border-gray-200"
                  }`}
                >
                  {rating}
                </span>
              )}
            </div>
            <code
              className={`mt-1.5 block text-xs font-mono break-all ${
                isDark ? "text-amber-400" : "text-blue-700"
              }`}
              title={factor.expression}
            >
              {factor.expression}
            </code>
            {factor.tags && factor.tags.length > 0 && (
              <div className="mt-1.5 flex flex-wrap gap-1">
                {factor.tags.map((tag) => (
                  <span key={tag} className={`px-1.5 py-0.5 rounded text-[10px] ${textMuted} ${isDark ? "bg-gray-800" : "bg-gray-100"}`}>
                    {tag}
                  </span>
                ))}
              </div>
            )}
            {(sharpe != null || cagr != null || rankIc != null) && (
              <div className={`mt-2 flex flex-wrap gap-3 text-[11px] ${textMuted}`}>
                {sharpe != null && (
                  <span>
                    Sharpe <span className={`font-mono ${textPrimary}`}>{sharpe.toFixed(2)}</span>
                  </span>
                )}
                {cagr != null && (
                  <span>
                    CAGR <span className={`font-mono ${textPrimary}`}>{cagr}</span>
                  </span>
                )}
                {rankIc != null && (
                  <span>
                    Rank IC <span className={`font-mono ${textPrimary}`}>{rankIc.toFixed(4)}</span>
                  </span>
                )}
              </div>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            <span className={`text-[11px] ${textMuted}`}>
              {t("fl_reports")} {factor.report_count}
            </span>
            <button
              type="button"
              onClick={onToggle}
              className="px-2 py-1 rounded-lg text-[11px] text-teal-700 hover:bg-teal-50"
            >
              {expanded ? t("fl_hide_details") : t("fl_details")}
            </button>
            {!editing && (
              <button type="button" onClick={onEdit} className="p-1.5 rounded-lg text-gray-400 hover:text-blue-600" title={t("fl_edit")}>
                <Pencil className="h-3.5 w-3.5" />
              </button>
            )}
            <button type="button" onClick={onDelete} className="p-1.5 rounded-lg text-gray-400 hover:text-red-500" title={t("fl_delete")}>
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>

      {(expanded || editing) && (
        <div className={`border-t px-4 py-3 space-y-3 ${isDark ? "border-gray-700" : "border-gray-200"}`}>
          <p className={`text-[11px] ${textMuted}`}>
            {t("fl_auto_hint")
              .replace("%CATEGORY%", t(CATEGORY_LABEL_KEY[factor.auto_category]))
              .replace("%CONFIDENCE%", factor.auto_confidence.toFixed(2))}
          </p>

          {editing ? (
            <form
              className="space-y-3"
              onSubmit={(e) => {
                e.preventDefault();
                onUpdate({ name, note, tags, category });
              }}
            >
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label className="block">
                  <span className={`text-xs ${textMuted}`}>{t("fl_name")}</span>
                  <input value={name} onChange={(e) => setName(e.target.value)} className={field} />
                </label>
                <label className="block">
                  <span className={`text-xs ${textMuted}`}>{t("fl_category")}</span>
                  <select
                    value={category}
                    onChange={(e) => setCategory(e.target.value as FactorCategory)}
                    className={field}
                  >
                    {FACTOR_CATEGORIES.map((key) => (
                      <option key={key} value={key}>
                        {t(CATEGORY_LABEL_KEY[key])}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="block">
                  <span className={`text-xs ${textMuted}`}>{t("fl_tags")}</span>
                  <input value={tags} onChange={(e) => setTags(e.target.value)} className={field} />
                </label>
                <label className="block">
                  <span className={`text-xs ${textMuted}`}>{t("fl_note")}</span>
                  <input value={note} onChange={(e) => setNote(e.target.value)} className={field} />
                </label>
              </div>
              <div className="flex justify-end gap-2">
                <button type="button" onClick={onStopEditing} className={`px-3 py-1.5 rounded-lg text-sm ${textMuted}`}>
                  {t("fl_cancel")}
                </button>
                <button type="submit" className="px-4 py-1.5 rounded-lg text-sm font-medium text-white bg-teal-600 hover:bg-teal-700">
                  {t("fl_save")}
                </button>
              </div>
            </form>
          ) : (
            <>
              {factor.note && <p className={`text-xs ${textPrimary}`}>{factor.note}</p>}

              <div>
                <p className={`text-xs font-medium mb-1.5 ${textMuted}`}>{t("fl_reports")}</p>
                {factor.reports.length === 0 ? (
                  <p className={`text-xs ${textMuted}`}>{t("fl_no_reports")}</p>
                ) : (
                  <ul className="space-y-1">
                    {factor.reports.map((report) => (
                      <li key={report.id} className="flex items-center gap-2 text-xs">
                        <span className={`font-mono ${textPrimary}`}>{report.task_id}</span>
                        {report.report_url && (
                          <a
                            href={getReportUrl(report.report_url)}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 text-blue-600 hover:text-blue-700"
                          >
                            <ExternalLink className="h-3 w-3" />
                            {t("fl_open_report")}
                          </a>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="flex flex-wrap items-end gap-2">
                <label className="block">
                  <span className={`text-xs ${textMuted}`}>{t("fl_link_task_id")}</span>
                  <input
                    value={taskId}
                    onChange={(e) => setTaskId(e.target.value)}
                    placeholder={t("fl_link_report_hint")}
                    className={field}
                  />
                </label>
                <button
                  type="button"
                  onClick={() => {
                    onLinkReport(taskId);
                    setTaskId("");
                  }}
                  className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium text-white bg-teal-600 hover:bg-teal-700"
                >
                  <Link2 className="h-3.5 w-3.5" />
                  {t("fl_link_report")}
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </article>
  );
}
