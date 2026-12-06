/**
 * 评价口径编辑器（T24/P4，计划 v2 §6 API + §9「前端完整化」）。
 *
 * 一份口径 = 后端 `eval_profile.EvalProfile.payload()`；这里**不复制任何默认值**：
 * - 新建时空着不填 = 不提交该字段，由后端按内置默认补齐（所以前端不需要 DEFAULT_PROFILE 副本）；
 * - 编辑时表单的值一律来自 GET /api/v1/eval-profiles 返回的 payload；
 * - 指纹一律用后端返回的 fingerprint，前端不自算、不写死。
 *
 * 三个页签：
 * - 列表：GET /api/v1/eval-profiles（含 active_id / builtin_default_fingerprint 标识）；
 * - 编辑：新建（POST）/ 修改（PUT），只提交改动过的字段；本地校验镜像后端 §3 规则，
 *   非法先在前端说明，省一次 422；
 * - 对比（preview）：POST /api/v1/eval-profiles/preview，task_id 自动带入当前结果任务，
 *   也可以手填历史任务 ID。**只按已存结果重算评分/评级：不重跑、不碰回撤、不写回。**
 *
 * 删除保护：默认口径与被任务引用的口径都是 409，直接展示后端的中英双语原因。
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { Check, Copy, Pencil, Plus, Scale, Trash2, X } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import {
  activateEvalProfile,
  createEvalProfile,
  deleteEvalProfile,
  fetchEvalProfiles,
  previewEvalProfile,
  updateEvalProfile,
} from "../api/evalProfile";
import type {
  EvalProfilePayload,
  EvalProfileRecord,
  EvalProfilesResponse,
  ProfilePreviewResult,
} from "../api/evalProfile";

type Tab = "list" | "edit" | "preview";
/** 点号路径 → 原始输入；空串 = 不改这一项（不提交，由后端按默认补）。 */
type FormState = Record<string, string>;

interface Notice {
  tone: "ok" | "err";
  text: string;
}

/** 字段形状与后端 payload 一一对应；kind 决定输入控件与解析方式。 */
interface FieldSpec {
  path: string;
  labelKey: string;
  kind: "num" | "bool" | "select" | "text" | "csv" | "csvnum" | "pairdict";
  step?: string;
  hintKey?: string;
  options?: readonly string[];
}

const GRADES = ["A", "B", "C", "D"] as const;
const NAME_RE = /^[a-z0-9_]{1,64}$/;

const SECTION_FIELDS: { sectionKey: string; fields: FieldSpec[] }[] = [
  {
    sectionKey: "eval_sec_weights",
    fields: [
      { path: "scoring.weights.ic_mean", labelKey: "fld_ic_mean", kind: "num", step: "0.05" },
      { path: "scoring.weights.ic_ir", labelKey: "fld_ic_ir", kind: "num", step: "0.05" },
      { path: "scoring.weights.stability", labelKey: "fld_stability", kind: "num", step: "0.05" },
      { path: "scoring.weights.anti_overfit", labelKey: "fld_anti_overfit", kind: "num", step: "0.05" },
      { path: "scoring.weights.group_backtest", labelKey: "fld_group_backtest", kind: "num", step: "0.05" },
    ],
  },
  {
    sectionKey: "eval_sec_grade_bands",
    fields: [
      { path: "scoring.grade_bands.A", labelKey: "fld_grade_a", kind: "num", step: "1" },
      { path: "scoring.grade_bands.B", labelKey: "fld_grade_b", kind: "num", step: "1" },
      { path: "scoring.grade_bands.C", labelKey: "fld_grade_c", kind: "num", step: "1" },
    ],
  },
  {
    sectionKey: "eval_sec_negative_nav_cap",
    fields: [
      { path: "scoring.negative_nav_cap.enabled", labelKey: "fld_cap_enabled", kind: "bool" },
      { path: "scoring.negative_nav_cap.cap_score", labelKey: "fld_cap_score", kind: "num", step: "0.1" },
      {
        path: "scoring.negative_nav_cap.demote_to",
        labelKey: "fld_cap_demote",
        kind: "select",
        options: GRADES,
      },
    ],
  },
  {
    sectionKey: "eval_sec_anchors",
    fields: [
      { path: "scoring.anchors.ic_mean", labelKey: "fld_ic_mean", kind: "num", step: "0.01" },
      { path: "scoring.anchors.ic_ir", labelKey: "fld_ic_ir", kind: "num", step: "0.1" },
      { path: "scoring.anchors.ls_consistency", labelKey: "fld_ls_consistency", kind: "num", step: "0.1" },
      { path: "scoring.anchors.ls_group", labelKey: "fld_ls_group", kind: "num", step: "0.1" },
      { path: "scoring.anchors.ic_win_rate_excess", labelKey: "fld_ic_win_rate_excess", kind: "num", step: "0.05" },
    ],
  },
  {
    sectionKey: "eval_sec_anti_overfit",
    fields: [
      { path: "anti_overfit.ic_positive_rate_min", labelKey: "fld_ic_positive_rate_min", kind: "num", step: "0.05" },
      { path: "anti_overfit.ic_abs_min", labelKey: "fld_ic_abs_min", kind: "num", step: "0.01" },
      { path: "anti_overfit.forbid_yearly_reversal", labelKey: "fld_forbid_yearly_reversal", kind: "bool" },
      { path: "anti_overfit.recommend_bands", labelKey: "fld_recommend_bands", kind: "csvnum", hintKey: "eval_hint_three_desc" },
    ],
  },
  {
    sectionKey: "eval_sec_report_metrics",
    fields: [
      { path: "report_metrics.risk_free", labelKey: "fld_risk_free", kind: "num", step: "0.01" },
      { path: "report_metrics.periods_per_year", labelKey: "fld_periods_per_year", kind: "num", step: "1" },
    ],
  },
  {
    sectionKey: "eval_sec_benchmark_policy",
    fields: [
      {
        path: "benchmark_policy.pairing",
        labelKey: "fld_pairing",
        kind: "pairdict",
        hintKey: "eval_hint_pairing",
      },
      { path: "benchmark_policy.reference_only", labelKey: "fld_reference_only", kind: "csv", hintKey: "eval_hint_names" },
      { path: "benchmark_policy.fallback_when_unpaired", labelKey: "fld_fallback", kind: "text", hintKey: "eval_hint_fallback" },
    ],
  },
  {
    sectionKey: "eval_sec_drawdown_policy",
    fields: [
      { path: "drawdown_policy.display", labelKey: "fld_dd_display", kind: "csv", hintKey: "eval_hint_names" },
      { path: "drawdown_policy.gate", labelKey: "fld_dd_gate", kind: "csvnum", hintKey: "eval_hint_gate_empty" },
      { path: "drawdown_policy.optional_gates", labelKey: "fld_dd_optional", kind: "csv", hintKey: "eval_hint_names" },
    ],
  },
];

const ALL_FIELDS: FieldSpec[] = SECTION_FIELDS.flatMap((s) => s.fields);
const FIELD_BY_PATH: Record<string, FieldSpec> = Object.fromEntries(
  ALL_FIELDS.map((f) => [f.path, f]),
);
const WEIGHT_PATHS = [
  "scoring.weights.ic_mean",
  "scoring.weights.ic_ir",
  "scoring.weights.stability",
  "scoring.weights.anti_overfit",
  "scoring.weights.group_backtest",
];
const BAND_PATHS = ["scoring.grade_bands.A", "scoring.grade_bands.B", "scoring.grade_bands.C"];

// ─── 取值 / 填表 / 组装 payload ─────────────────────────────────────────────

function getPath(source: unknown, path: string): unknown {
  let node: unknown = source;
  for (const part of path.split(".")) {
    if (node == null || typeof node !== "object") return undefined;
    node = (node as Record<string, unknown>)[part];
  }
  return node;
}

function assignPath(target: Record<string, unknown>, path: string, value: unknown): void {
  const parts = path.split(".");
  let node: Record<string, unknown> = target;
  for (let i = 0; i < parts.length - 1; i += 1) {
    const key = parts[i];
    const child = node[key];
    if (child == null || typeof child !== "object") node[key] = {};
    node = node[key] as Record<string, unknown>;
  }
  node[parts[parts.length - 1]] = value;
}

function parseNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

function parseCsv(raw: string): string[] {
  return raw
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function parsePairDict(raw: string): Record<string, string> | null {
  const out: Record<string, string> = {};
  for (const item of parseCsv(raw)) {
    const [key, value] = item.split("=").map((s) => s.trim());
    if (!key || !value) return null;
    out[key] = value;
  }
  return Object.keys(out).length > 0 ? out : null;
}

function formatFieldValue(spec: FieldSpec, value: unknown): string {
  if (value == null) return "";
  if (spec.kind === "bool") return value ? "true" : "false";
  if (spec.kind === "pairdict" && typeof value === "object") {
    return Object.entries(value as Record<string, unknown>)
      .map(([k, v]) => `${k}=${String(v)}`)
      .join(", ");
  }
  if (spec.kind === "csv" || spec.kind === "csvnum") {
    if (Array.isArray(value)) return value.map((v) => String(v)).join(", ");
    return String(value);
  }
  return String(value);
}

/** 编辑已有口径：把它的 payload 摊进表单（值全部来自 API，不是前端默认值）。 */
function formFromPayload(payload: EvalProfilePayload): FormState {
  const form: FormState = {};
  for (const spec of ALL_FIELDS) {
    const value = getPath(payload, spec.path);
    if (value === undefined) continue;
    form[spec.path] = formatFieldValue(spec, value);
  }
  return form;
}

/** 只提交改过（非空）的字段；空 = 让后端按内置默认补，前端因此不需要默认值副本。 */
function buildPayload(form: FormState): Partial<EvalProfilePayload> {
  const raw: Record<string, unknown> = {};
  for (const spec of ALL_FIELDS) {
    const text = (form[spec.path] ?? "").trim();
    if (!text) continue;
    if (spec.kind === "num") {
      const n = parseNumber(text);
      if (n != null) assignPath(raw, spec.path, n);
    } else if (spec.kind === "bool") {
      assignPath(raw, spec.path, text === "true");
    } else if (spec.kind === "csv") {
      const list = parseCsv(text);
      if (list.length > 0) assignPath(raw, spec.path, list);
    } else if (spec.kind === "csvnum") {
      const list = parseCsv(text).map(parseNumber).filter((n): n is number => n != null);
      if (list.length > 0) assignPath(raw, spec.path, list);
    } else if (spec.kind === "pairdict") {
      const dict = parsePairDict(text);
      if (dict) assignPath(raw, spec.path, dict);
    } else {
      assignPath(raw, spec.path, text);
    }
  }
  return raw as Partial<EvalProfilePayload>;
}

interface LocalError {
  key: string;
  params?: Record<string, string>;
}

/** 本地校验：只做后端 §3 里与本页字段对应的那几条，早一步把原因说清楚。 */
function validateForm(form: FormState): LocalError[] {
  const errors: LocalError[] = [];
  const filled = (path: string) => (form[path] ?? "").trim() !== "";
  const valueOf = (path: string) => parseNumber(form[path] ?? "");

  const weightFilled = WEIGHT_PATHS.filter(filled);
  if (weightFilled.length > 0) {
    if (weightFilled.length !== WEIGHT_PATHS.length) {
      errors.push({ key: "eval_err_weights_partial" });
    } else {
      const total = WEIGHT_PATHS.reduce((sum, p) => sum + (valueOf(p) ?? 0), 0);
      if (Math.abs(total - 1) > 1e-6) {
        errors.push({ key: "eval_err_weights_sum", params: { "%SUM%": total.toFixed(4) } });
      }
      for (const p of WEIGHT_PATHS) {
        const v = valueOf(p);
        if (v == null || v < 0 || v > 1) errors.push({ key: "eval_err_weight_range" });
      }
    }
  }

  for (const spec of ALL_FIELDS) {
    if (spec.kind !== "num" || !filled(spec.path)) continue;
    if (spec.path.startsWith("scoring.weights.")) continue;
    const v = valueOf(spec.path);
    if (v == null) {
      errors.push({ key: "eval_err_not_number", params: { "%FIELD%": spec.path } });
      continue;
    }
    if (spec.path.startsWith("scoring.anchors.") && v <= 0) {
      errors.push({ key: "eval_err_positive", params: { "%FIELD%": spec.path } });
    }
    if (spec.path.startsWith("scoring.grade_bands.") && (v < 0 || v > 100)) {
      errors.push({ key: "eval_err_range_0_100", params: { "%FIELD%": spec.path } });
    }
    if (spec.path === "scoring.negative_nav_cap.cap_score" && (v < 0 || v > 100)) {
      errors.push({ key: "eval_err_range_0_100", params: { "%FIELD%": spec.path } });
    }
    if (spec.path === "anti_overfit.ic_positive_rate_min" && (v < 0 || v > 1)) {
      errors.push({ key: "eval_err_range_0_1", params: { "%FIELD%": spec.path } });
    }
    if (spec.path === "anti_overfit.ic_abs_min" && v <= 0) {
      errors.push({ key: "eval_err_positive", params: { "%FIELD%": spec.path } });
    }
    if (spec.path === "report_metrics.periods_per_year" && v <= 0) {
      errors.push({ key: "eval_err_positive", params: { "%FIELD%": spec.path } });
    }
  }

  const bands = BAND_PATHS.filter(filled);
  if (bands.length > 0) {
    if (bands.length !== BAND_PATHS.length) {
      errors.push({ key: "eval_err_bands_partial" });
    } else {
      const values = BAND_PATHS.map(valueOf);
      if (!values.every((v) => v != null && v >= 0 && v <= 100)) {
        errors.push({ key: "eval_err_range_0_100", params: { "%FIELD%": "scoring.grade_bands" } });
      } else if (!(values[0]! > values[1]! && values[1]! > values[2]!)) {
        errors.push({ key: "eval_err_descending", params: { "%FIELD%": "A > B > C" } });
      }
    }
  }

  if (filled("anti_overfit.recommend_bands")) {
    const list = parseCsv(form["anti_overfit.recommend_bands"]).map(parseNumber);
    const ok = list.length === 3 && list.every((v) => v != null);
    if (!ok) {
      errors.push({ key: "eval_err_three_numbers" });
    } else {
      const values = list as number[];
      const inRange = values.every((v) => v >= 0 && v <= 100);
      const descending = values[0] > values[1] && values[1] > values[2];
      if (!inRange) errors.push({ key: "eval_err_range_0_100", params: { "%FIELD%": "anti_overfit.recommend_bands" } });
      else if (!descending) errors.push({ key: "eval_err_descending", params: { "%FIELD%": "1st > 2nd > 3rd" } });
    }
  }

  for (const path of ["benchmark_policy.reference_only", "drawdown_policy.display", "drawdown_policy.optional_gates"]) {
    if (!filled(path)) continue;
    const bad = parseCsv(form[path]).filter((name) => !NAME_RE.test(name));
    if (bad.length > 0) {
      errors.push({ key: "eval_err_bad_name", params: { "%NAMES%": bad.join(", ") } });
    }
  }

  if (filled("benchmark_policy.pairing")) {
    const dict = parsePairDict(form["benchmark_policy.pairing"]);
    if (!dict) {
      errors.push({ key: "eval_err_bad_pairing" });
    } else {
      const bad = Object.entries(dict).filter(
        ([k, v]) => !NAME_RE.test(k) || !NAME_RE.test(v),
      );
      if (bad.length > 0) {
        errors.push({ key: "eval_err_bad_name", params: { "%NAMES%": bad.map(([k, v]) => `${k}=${v}`).join(", ") } });
      }
    }
  }

  if (filled("benchmark_policy.fallback_when_unpaired")) {
    const fallback = (form["benchmark_policy.fallback_when_unpaired"] ?? "").trim();
    const allowed = new Set<string>(["auto"]);
    const pairing = parsePairDict(form["benchmark_policy.pairing"] ?? "");
    if (pairing) Object.values(pairing).forEach((v) => allowed.add(v));
    parseCsv(form["benchmark_policy.reference_only"] ?? "").forEach((v) => allowed.add(v));
    if (!allowed.has(fallback)) {
      errors.push({ key: "eval_err_fallback_allowed", params: { "%ALLOWED%": [...allowed].sort().join(", ") } });
    }
  }

  if (filled("drawdown_policy.gate")) {
    const gate = parseCsv(form["drawdown_policy.gate"]).map(parseNumber);
    if (gate.length === 0 || gate.some((v) => v == null || v <= 0)) {
      errors.push({ key: "eval_err_positive", params: { "%FIELD%": "drawdown_policy.gate" } });
    }
  }

  return errors;
}

function substitute(template: string, params?: Record<string, string>): string {
  let text = template;
  for (const [key, value] of Object.entries(params ?? {})) {
    text = text.split(key).join(value);
  }
  return text;
}

function fmtScore(value: number | null | undefined): string {
  return value == null ? "—" : value.toFixed(2);
}

export default function EvalProfileEditor({
  taskId,
  onClose,
}: {
  taskId?: string | null;
  onClose: () => void;
}) {
  const { isDark } = useColorMode();
  const { t } = useLang();

  const [data, setData] = useState<EvalProfilesResponse | null>(null);
  const [tab, setTab] = useState<Tab>("list");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [form, setForm] = useState<FormState>({});
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busy, setBusy] = useState(false);
  const [previewTaskId, setPreviewTaskId] = useState(taskId ?? "");
  const [previewProfileId, setPreviewProfileId] = useState("");
  const [previewResult, setPreviewResult] = useState<ProfilePreviewResult | null>(null);

  const load = useCallback(async () => {
    try {
      const fresh = await fetchEvalProfiles();
      setData(fresh);
      return fresh;
    } catch (err) {
      setNotice({
        tone: "err",
        text: substitute(t("eval_editor_fetch_failed"), { "%REASON%": String((err as Error).message) }),
      });
      return null;
    }
  }, [t]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    setPreviewTaskId((prev) => prev || taskId || "");
  }, [taskId]);

  const profiles = data?.profiles ?? [];
  const recordById = useMemo(() => {
    const map = new Map<string, EvalProfileRecord>();
    profiles.forEach((p) => map.set(p.id, p));
    return map;
  }, [profiles]);

  const cardBorder = isDark ? "border-gray-700" : "border-gray-200";
  const cardBg = isDark ? "bg-gray-900" : "bg-white";
  const titleText = isDark ? "text-gray-100" : "text-gray-900";
  const mutedText = isDark ? "text-gray-400" : "text-gray-500";
  const faintText = isDark ? "text-gray-500" : "text-gray-400";
  const fieldClass = `mt-1 block w-full rounded-lg border px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 ${
    isDark
      ? "border-gray-700 bg-gray-800 text-gray-100 focus:ring-blue-500/20 focus:border-blue-500"
      : "border-gray-200 bg-white focus:ring-blue-500/20 focus:border-blue-500"
  }`;
  const btnBase = "px-3 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:opacity-50";
  const btnPrimary = `${btnBase} bg-blue-600 text-white hover:bg-blue-700`;
  const btnGhost = `${btnBase} ${isDark ? "bg-gray-800 text-gray-200 hover:bg-gray-700" : "bg-gray-100 text-gray-700 hover:bg-gray-200"}`;

  const openNew = (template?: EvalProfileRecord) => {
    setEditingId(null);
    setName("");
    setForm(template ? formFromPayload(template.payload) : {});
    setNotice({
      tone: "ok",
      text: template
        ? substitute(t("eval_editor_seed_from"), { "%NAME%": template.name })
        : t("eval_editor_seed_builtin"),
    });
    setTab("edit");
  };

  const openEdit = (record: EvalProfileRecord) => {
    setEditingId(record.id);
    setName(record.name);
    setForm(formFromPayload(record.payload));
    setNotice(null);
    setTab("edit");
  };

  const cloneAsNew = (record: EvalProfileRecord) => {
    setEditingId(null);
    setName(`${record.name} (copy)`);
    setForm(formFromPayload(record.payload));
    setNotice({ tone: "ok", text: t("eval_editor_cloned") });
    setTab("edit");
  };

  const setField = (path: string, value: string) => setForm((prev) => ({ ...prev, [path]: value }));

  const weightTotal = WEIGHT_PATHS.reduce((sum, p) => {
    const n = parseNumber(form[p] ?? "");
    return sum + (n ?? 0);
  }, 0);
  const weightsTouched = WEIGHT_PATHS.some((p) => (form[p] ?? "").trim() !== "");
  const localErrors = validateForm(form);

  const save = async () => {
    if (!name.trim()) {
      setNotice({ tone: "err", text: t("eval_editor_name_required") });
      return;
    }
    if (localErrors.length > 0) {
      setNotice({
        tone: "err",
        text: localErrors.map((e) => substitute(t(e.key), e.params)).join("; "),
      });
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const payload = buildPayload(form);
      const saved = editingId
        ? await updateEvalProfile(editingId, { name: name.trim(), payload })
        : await createEvalProfile(name.trim(), payload);
      setEditingId(saved.id);
      setName(saved.name);
      setForm(formFromPayload(saved.payload));
      setNotice({
        tone: "ok",
        text: substitute(t("eval_editor_saved"), {
          "%NAME%": saved.name,
          "%VERSION%": saved.fingerprint,
        }),
      });
      await load();
    } catch (err) {
      setNotice({
        tone: "err",
        text: substitute(t("eval_editor_save_failed"), { "%REASON%": String((err as Error).message) }),
      });
    } finally {
      setBusy(false);
    }
  };

  const activate = async (id: string) => {
    setBusy(true);
    try {
      const res = await activateEvalProfile(id);
      setNotice({
        tone: "ok",
        text: substitute(t("eval_editor_activated"), {
          "%NAME%": res.profile.name,
          "%VERSION%": res.active_fingerprint,
        }),
      });
      await load();
    } catch (err) {
      setNotice({
        tone: "err",
        text: substitute(t("eval_editor_activate_failed"), { "%REASON%": String((err as Error).message) }),
      });
    } finally {
      setBusy(false);
    }
  };

  const remove = async (record: EvalProfileRecord) => {
    if (!window.confirm(substitute(t("eval_editor_delete_confirm"), { "%NAME%": record.name }))) return;
    setBusy(true);
    try {
      await deleteEvalProfile(record.id);
      setNotice({ tone: "ok", text: t("eval_editor_delete_ok") });
      if (editingId === record.id) {
        setEditingId(null);
        setTab("list");
      }
      await load();
    } catch (err) {
      // 409 = 默认口径 / 被任务引用：后端已经给了中英双语原因，直接展示，不改写
      setNotice({
        tone: "err",
        text: substitute(t("eval_editor_delete_failed"), { "%REASON%": String((err as Error).message) }),
      });
    } finally {
      setBusy(false);
    }
  };

  const runPreview = async () => {
    if (!previewTaskId.trim() || !previewProfileId) {
      setNotice({ tone: "err", text: t("eval_editor_preview_need_inputs") });
      return;
    }
    setBusy(true);
    setNotice(null);
    setPreviewResult(null);
    try {
      const res = await previewEvalProfile(previewTaskId.trim(), previewProfileId);
      setPreviewResult(res);
    } catch (err) {
      setNotice({
        tone: "err",
        text: substitute(t("eval_editor_preview_failed"), { "%REASON%": String((err as Error).message) }),
      });
    } finally {
      setBusy(false);
    }
  };

  const badge = (labelKey: string, tone: "active" | "builtin" | "custom") => {
    const tones = {
      active: isDark ? "bg-emerald-500/15 text-emerald-300" : "bg-emerald-50 text-emerald-700",
      builtin: isDark ? "bg-sky-500/15 text-sky-300" : "bg-sky-50 text-sky-700",
      custom: isDark ? "bg-gray-700 text-gray-300" : "bg-gray-100 text-gray-600",
    };
    return (
      <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${tones[tone]}`}>{t(labelKey)}</span>
    );
  };

  const copyText = (value: string) => {
    void navigator.clipboard?.writeText(value);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 overflow-y-auto py-6" onClick={onClose}>
      <div
        className={`w-full max-w-4xl mx-3 rounded-2xl shadow-xl ${cardBg} max-h-[88vh] flex flex-col`}
        data-testid="eval-editor"
        onClick={(e) => e.stopPropagation()}
      >
        <div className={`flex items-center justify-between px-4 py-3 border-b ${cardBorder}`}>
          <div>
            <h2 className={`text-base font-semibold ${titleText}`}>{t("eval_editor_title")}</h2>
            <p className={`text-[11px] ${faintText}`}>{t("eval_editor_subtitle")}</p>
          </div>
          <button onClick={onClose} className={`p-1.5 rounded-lg ${mutedText}`} aria-label={t("eval_editor_close")}>
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className={`px-4 flex gap-1 border-b ${cardBorder}`}>
          {([
            ["list", "eval_editor_tab_list"],
            ["edit", "eval_editor_tab_edit"],
            ["preview", "eval_editor_tab_preview"],
          ] as [Tab, string][]).map(([key, labelKey]) => (
            <button
              key={key}
              onClick={() => setTab(key)}
              className={`px-3 py-2 text-xs font-medium ${
                tab === key
                  ? isDark
                    ? "text-blue-300 border-b-2 border-blue-500"
                    : "text-blue-700 border-b-2 border-blue-600"
                  : `${mutedText} hover:opacity-80`
              }`}
            >
              {t(labelKey)}
            </button>
          ))}
        </div>

        {notice && (
          <div className={`mx-4 mt-3 px-3 py-2 rounded-lg text-xs ${
            notice.tone === "err"
              ? isDark ? "bg-red-500/10 text-red-300" : "bg-red-50 text-red-700"
              : isDark ? "bg-emerald-500/10 text-emerald-300" : "bg-emerald-50 text-emerald-700"
          }`} data-testid="eval-editor-notice">
            {notice.text}
          </div>
        )}

        <div className="px-4 py-3 overflow-y-auto flex-1">
          {tab === "list" && (
            <div className="space-y-3" data-testid="eval-editor-list">
              <div className="flex items-center justify-between">
                <p className={`text-xs ${mutedText}`}>
                  {substitute(t("eval_editor_count"), { "%COUNT%": String(profiles.length) })}
                  {data?.active_fingerprint
                    ? ` · ${t("eval_editor_active_version")} v${data.active_fingerprint}`
                    : ` · ${t("eval_editor_active_version")} ${t("eval_editor_builtin_fallback")}`}
                </p>
                <div className="flex gap-2">
                  <button className={btnPrimary} onClick={() => openNew()} data-testid="eval-editor-new">
                    <Plus className="h-3.5 w-3.5 inline mr-1" />
                    {t("eval_editor_new")}
                  </button>
                  <button className={btnGhost} onClick={() => void load()}>{t("eval_editor_reload")}</button>
                </div>
              </div>
              <p className={`text-[11px] ${faintText}`}>{t("eval_editor_list_note")}</p>
              {profiles.length === 0 && <p className={`text-sm ${mutedText}`}>{t("eval_editor_empty")}</p>}
              {profiles.map((record) => {
                const isActive = data?.active_id === record.id || record.is_default;
                return (
                  <div
                    key={record.id}
                    className={`rounded-xl border p-3 ${cardBorder} ${cardBg}`}
                    data-testid="eval-editor-row"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className={`text-sm font-medium ${titleText}`}>{record.name}</span>
                      <span className={`text-[11px] font-mono ${faintText}`} data-testid="eval-editor-fingerprint">
                        v{record.fingerprint}
                      </span>
                      <button
                        className={`text-[10px] ${mutedText} hover:underline`}
                        onClick={() => copyText(record.fingerprint)}
                        title={t("eval_editor_copy_fp")}
                      >
                        <Copy className="h-3 w-3 inline" />
                      </button>
                      {isActive && badge("eval_editor_badge_active", "active")}
                      {record.is_builtin_default && badge("eval_editor_badge_builtin", "builtin")}
                      {!record.is_builtin_default && badge("eval_editor_badge_custom", "custom")}
                      <span className="flex-1" />
                      <button className={btnGhost} onClick={() => openEdit(record)} data-testid="eval-editor-edit">
                        <Pencil className="h-3 w-3 inline mr-1" />
                        {t("eval_editor_edit")}
                      </button>
                      <button
                        className={btnGhost}
                        onClick={() => cloneAsNew(record)}
                        title={t("eval_editor_clone")}
                      >
                        <Copy className="h-3 w-3 inline mr-1" />
                        {t("eval_editor_clone_short")}
                      </button>
                      {!isActive && (
                        <button className={btnGhost} onClick={() => void activate(record.id)} data-testid="eval-editor-activate">
                          <Check className="h-3 w-3 inline mr-1" />
                          {t("eval_editor_activate")}
                        </button>
                      )}
                      <button className={`${btnBase} bg-red-50 text-red-700 hover:bg-red-100`} onClick={() => void remove(record)} data-testid="eval-editor-delete">
                        <Trash2 className="h-3 w-3 inline mr-1" />
                        {t("eval_editor_delete")}
                      </button>
                    </div>
                    <p className={`mt-1 text-[11px] ${faintText}`}>
                      {t("eval_editor_updated_at")} {record.updated_at ?? record.created_at ?? "—"}
                      {" · "}
                      <button
                        className="hover:underline"
                        onClick={() => {
                          setPreviewProfileId(record.id);
                          setTab("preview");
                        }}
                      >
                        {t("eval_editor_preview_this")}
                      </button>
                    </p>
                  </div>
                );
              })}
            </div>
          )}

          {tab === "edit" && (
            <div className="space-y-4" data-testid="eval-editor-form">
              <div className="flex flex-wrap items-end gap-2">
                <label className="block flex-1 min-w-[220px]">
                  <span className={`text-xs ${mutedText}`}>{t("eval_editor_name")}</span>
                  <input
                    className={fieldClass}
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    placeholder={t("eval_editor_name_placeholder")}
                    data-testid="eval-editor-name"
                  />
                </label>
                <button className={btnGhost} onClick={() => openNew(recordById.get(data?.active_id ?? "") ?? profiles[0])}>
                  <Copy className="h-3 w-3 inline mr-1" />
                  {t("eval_editor_start_from_active")}
                </button>
                <button className={btnGhost} onClick={() => openNew()}>{t("eval_editor_start_from_builtin")}</button>
                <button className={btnPrimary} onClick={() => void save()} disabled={busy} data-testid="eval-editor-save">
                  {t(editingId ? "eval_editor_save" : "eval_editor_create")}
                </button>
              </div>
              <p className={`text-[11px] ${faintText}`}>{t("eval_editor_form_note")}</p>
              {editingId && (
                <p className={`text-[11px] ${faintText}`}>
                  {t("eval_editor_current_fp")} v{recordById.get(editingId)?.fingerprint ?? "—"}
                  {" · "}
                  {t("eval_editor_fp_after_save")}
                </p>
              )}
              {localErrors.length > 0 && (
                <ul className={`text-[11px] ${isDark ? "text-red-300" : "text-red-700"} list-disc pl-4`}>
                  {localErrors.map((e, i) => (
                    <li key={i}>{substitute(t(e.key), e.params)}</li>
                  ))}
                </ul>
              )}
              {SECTION_FIELDS.map((section) => (
                <div key={section.sectionKey} className={`rounded-xl border p-3 ${cardBorder} ${cardBg}`}>
                  <p className={`text-xs font-semibold ${titleText} mb-2`}>{t(section.sectionKey)}</p>
                  <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                    {section.fields.map((spec) => (
                      <label key={spec.path} className="block min-w-0">
                        <span className={`text-[11px] ${mutedText}`}>{t(spec.labelKey)}</span>
                        {spec.kind === "select" || spec.kind === "bool" ? (
                          <select
                            className={fieldClass}
                            value={form[spec.path] ?? ""}
                            onChange={(e) => setField(spec.path, e.target.value)}
                          >
                            <option value="">{t("eval_editor_keep_default")}</option>
                            {(spec.options ?? ["true", "false"]).map((opt) => (
                              <option key={opt} value={opt}>
                                {opt === "true" ? t("eval_editor_on") : opt === "false" ? t("eval_editor_off") : opt}
                              </option>
                            ))}
                          </select>
                        ) : spec.kind === "csv" || spec.kind === "csvnum" || spec.kind === "pairdict" ? (
                          <textarea
                            className={`${fieldClass} font-mono`}
                            rows={2}
                            value={form[spec.path] ?? ""}
                            onChange={(e) => setField(spec.path, e.target.value)}
                            placeholder={t("eval_editor_placeholder_list")}
                          />
                        ) : (
                          <input
                            className={fieldClass}
                            type="number"
                            step={spec.step ?? "any"}
                            value={form[spec.path] ?? ""}
                            onChange={(e) => setField(spec.path, e.target.value)}
                          />
                        )}
                        {spec.hintKey && <span className={`block text-[10px] ${faintText}`}>{t(spec.hintKey)}</span>}
                      </label>
                    ))}
                  </div>
                  {section.sectionKey === "eval_sec_weights" && (
                    <p className={`mt-2 text-[11px] ${weightsTouched && Math.abs(weightTotal - 1) > 1e-6 ? (isDark ? "text-red-300" : "text-red-700") : faintText}`}>
                      {substitute(t("eval_editor_weights_sum"), { "%SUM%": weightTotal.toFixed(4) })}
                    </p>
                  )}
                  {section.sectionKey === "eval_sec_drawdown_policy" && (
                    <p className={`mt-2 text-[11px] ${faintText}`}>{t("eval_editor_drawdown_note")}</p>
                  )}
                  {section.sectionKey === "eval_sec_benchmark_policy" && (
                    <p className={`mt-2 text-[11px] ${faintText}`}>{t("eval_editor_benchmark_note")}</p>
                  )}
                </div>
              ))}
            </div>
          )}

          {tab === "preview" && (
            <div className="space-y-3" data-testid="eval-editor-preview">
              <p className={`text-[11px] ${faintText}`}>{t("eval_editor_preview_note")}</p>
              <div className="flex flex-wrap items-end gap-2">
                <label className="block flex-1 min-w-[220px]">
                  <span className={`text-xs ${mutedText}`}>{t("eval_editor_preview_task_id")}</span>
                  <input
                    className={`${fieldClass} font-mono`}
                    value={previewTaskId}
                    onChange={(e) => setPreviewTaskId(e.target.value)}
                    placeholder={t("eval_editor_preview_task_id_placeholder")}
                    data-testid="eval-editor-preview-task"
                  />
                </label>
                <label className="block flex-1 min-w-[220px]">
                  <span className={`text-xs ${mutedText}`}>{t("eval_editor_preview_profile")}</span>
                  <select
                    className={fieldClass}
                    value={previewProfileId}
                    onChange={(e) => setPreviewProfileId(e.target.value)}
                    data-testid="eval-editor-preview-profile"
                  >
                    <option value="">{t("eval_editor_preview_pick")}</option>
                    {profiles.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name} · v{p.fingerprint}
                      </option>
                    ))}
                  </select>
                </label>
                <button className={btnPrimary} onClick={() => void runPreview()} disabled={busy} data-testid="eval-editor-preview-run">
                  <Scale className="h-3.5 w-3.5 inline mr-1" />
                  {t("eval_editor_preview_run")}
                </button>
              </div>
              {previewResult && (
                <div className={`rounded-xl border p-3 ${cardBorder} ${cardBg}`} data-testid="eval-editor-preview-result">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={`text-xs font-medium ${titleText}`}>{previewResult.profile_name}</span>
                    <span className={`text-[11px] font-mono ${faintText}`}>
                      {t("eval_editor_preview_new_version")} v{previewResult.profile_version}
                    </span>
                    <span className={`text-[11px] font-mono ${faintText}`}>
                      {t("eval_editor_preview_old_version")}{" "}
                      {previewResult.old_profile_version ? `v${previewResult.old_profile_version}` : t("eval_editor_legacy")}
                    </span>
                    {previewResult.changed
                      ? badge("eval_editor_preview_differs", "custom")
                      : badge("eval_editor_preview_same", "builtin")}
                  </div>
                  <div className="mt-2 overflow-x-auto">
                    <table className="w-full text-xs">
                      <thead>
                        <tr className={`text-left ${mutedText}`}>
                          <th className="py-1 pr-2">{t("eval_editor_preview_col_item")}</th>
                          <th className="py-1 pr-2">{t("eval_editor_preview_col_old")}</th>
                          <th className="py-1 pr-2">{t("eval_editor_preview_col_new")}</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr className={`border-t ${cardBorder}`}>
                          <td className="py-1 pr-2">{t("eval_editor_preview_score")}</td>
                          <td className="py-1 pr-2 font-mono">{fmtScore(previewResult.old_score)}</td>
                          <td className={`py-1 pr-2 font-mono font-semibold ${previewResult.new_score >= (previewResult.old_score ?? 0) ? "text-emerald-600" : "text-red-600"}`}>
                            {fmtScore(previewResult.new_score)}
                          </td>
                        </tr>
                        <tr className={`border-t ${cardBorder}`}>
                          <td className="py-1 pr-2">{t("eval_editor_preview_grade")}</td>
                          <td className="py-1 pr-2 font-mono">{previewResult.old_grade ?? "—"}</td>
                          <td className="py-1 pr-2 font-mono font-semibold">{previewResult.new_grade}</td>
                        </tr>
                        <tr className={`border-t ${cardBorder}`}>
                          <td className="py-1 pr-2">{t("eval_editor_preview_capped")}</td>
                          <td className="py-1 pr-2 font-mono">{String(previewResult.capped_old ?? "—")}</td>
                          <td className="py-1 pr-2 font-mono">{String(previewResult.capped_new)}</td>
                        </tr>
                        {Object.keys({
                          ...previewResult.components_old,
                          ...previewResult.components_new,
                        }).map((component) => {
                          const oldV = previewResult.components_old[component];
                          const newV = previewResult.components_new[component];
                          const differs = oldV !== newV;
                          return (
                            <tr key={component} className={`border-t ${cardBorder}`}>
                              <td className="py-1 pr-2">
                                {FIELD_BY_PATH[`scoring.weights.${component}`] ? t(FIELD_BY_PATH[`scoring.weights.${component}`].labelKey) : component}
                              </td>
                              <td className="py-1 pr-2 font-mono">{oldV == null ? "—" : fmtScore(oldV)}</td>
                              <td className={`py-1 pr-2 font-mono ${differs ? "font-semibold" : ""}`}>{newV == null ? "—" : fmtScore(newV)}</td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                  <p className={`mt-2 text-[11px] ${faintText}`}>{t("eval_editor_preview_no_writeback")}</p>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
