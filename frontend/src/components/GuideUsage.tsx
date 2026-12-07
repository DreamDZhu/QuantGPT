import { useState, type ReactNode } from "react";
import { GUIDE_CHAPTERS, nextGuideChapter, type GuideChapter } from "../utils/guideChapters";
import { BookOpen, ExternalLink, Link2 } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import CodeBlock from "./CodeBlock";
import { uiTheme } from "../utils/uiTheme";
import {
  AGENT_CHAIN,
  COMMON_ERRORS,
  DOC_MINING_URL,
  DOC_QUICKSTART_URL,
  EXAMPLES,
  EXPRESSION_LIMITS,
  FIELD_GROUPS,
  MANUAL_STEPS,
  MCP_CLIENT_CONFIG,
  MCP_TOOLS,
  MCP_URL,
  OPENAPI_URL,
  OPERATOR_GROUPS,
  PLAN_JSON_SAMPLE,
  RESEARCH_SKILLS,
  RUN_BATCH_ARGS,
  RUN_BATCH_INTRO,
  RUN_BATCH_NOTES,
  RUN_BATCH_RETURN,
  TROUBLESHOOT,
  type Bi,
} from "../content/guideContent";

/**
 * 子页 1「使用指南」（T30）。
 * 长文正文与表格行来自 content/guideContent.ts（zh/en 双份），标题与列名走 LangContext；
 * 深浅色沿用 uiTheme（与数据健康页同一套色板），宽表一律包在 overflow-x-auto 里，窄屏不撑破。
 */
export default function GuideUsage() {
  const { isDark } = useColorMode();
  const { t, lang } = useLang();
  const th = uiTheme(isDark);
  const [chapter, setChapter] = useState<GuideChapter>("manual");
  const pick = (b: Bi) => (lang === "en" ? b.en : b.zh);
  const linkClass = `font-medium hover:underline ${isDark ? "text-blue-400" : "text-blue-600"}`;

  const paragraph = (text: string, key?: string) => (
    <p key={key} className={`mt-2 text-[13px] leading-relaxed ${th.textSecondary}`}>
      {text}
    </p>
  );

  const linkRow = (href: string, label: string) => (
    <a key={href} href={href} target="_blank" rel="noreferrer" className={`inline-flex items-center gap-1 text-[12px] ${linkClass}`}>
      <ExternalLink className="h-3.5 w-3.5" />
      {label}
    </a>
  );

  const card = (children: ReactNode) => (
    <section role="tabpanel" tabIndex={0} id={`guide-panel-${chapter}`} aria-labelledby={`guide-tab-${chapter}`}
      className={`rounded-xl border p-3 sm:p-5 ${th.surface} ${th.border}`}>{children}</section>
  );

  const heading = (text: string) => (
    <h2 className={`flex items-center gap-2 text-[15px] font-semibold ${th.textPrimary}`}>
      <BookOpen className="h-4 w-4 text-indigo-500" />
      {text}
    </h2>
  );

  const subhead = (text: string) => (
    <h3 className={`mb-1 mt-5 border-b pb-1 text-[11px] font-semibold uppercase tracking-wider ${th.border} ${th.textSecondary}`}>
      {text}
    </h3>
  );

  const dataTable = (cols: string[], rows: { key: string; cells: ReactNode[] }[], minWidth: number) => (
    <div className="mt-2 overflow-x-auto">
      <table className={`w-full border-collapse ${th.divide}`} style={{ minWidth }}>
        <thead className={th.inner}>
          <tr>
            {cols.map((c) => (
              <th key={c} className={th.th}>
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key}>
              {row.cells.map((cell, i) => (
                <td key={i} className={th.td}>
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );

  const monoCell = (text: string) => <span className="whitespace-nowrap font-mono text-[12px]">{text}</span>;
  const mutedCell = (text: string, mono = false) => (
    <span className={`text-[11px] ${th.textSecondary} ${mono ? "whitespace-nowrap font-mono" : ""}`}>{text}</span>
  );
  const textCell = (text: string) => <span className={`text-[12px] ${th.textSecondary}`}>{text}</span>;

  const localOps = OPERATOR_GROUPS.find((g) => g.local) ?? OPERATOR_GROUPS[0];
  const wqOps = OPERATOR_GROUPS.find((g) => !g.local) ?? OPERATOR_GROUPS[1];

  return (
    <div className="space-y-4">
      <div role="tablist" aria-label={t("guide_sub_usage")} className={`flex flex-wrap gap-1 rounded-xl border p-2 ${th.surface} ${th.border}`}>
        {GUIDE_CHAPTERS.map((id) => (
          <button key={id} type="button" role="tab" id={`guide-tab-${id}`}
            aria-selected={chapter === id} aria-controls={`guide-panel-${id}`}
            tabIndex={chapter === id ? 0 : -1}
            className={`rounded-lg px-3 py-2 text-left text-xs font-medium ${chapter === id ? th.inner : th.textSecondary}`}
            onClick={() => setChapter(id)}
            onKeyDown={(event) => {
              const next = nextGuideChapter(id, event.key);
              if (!next) return;
              event.preventDefault();
              setChapter(next);
              event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(`#guide-tab-${next}`)?.focus();
            }}>
            {t(`guide_sec_${id}`)}
          </button>
        ))}
      </div>
      {/* ─── 1. 手动使用 ─── */}
      {chapter === "manual" && card(
        <>
          {heading(t("guide_sec_manual"))}
          {MANUAL_STEPS.map((step) => (
            <div key={step.title.zh}>
              {subhead(pick(step.title))}
              {step.body.map((p, i) => paragraph(pick(p), `${step.title.zh}-${i}`))}
              {step.code ? <CodeBlock code={pick(step.code)} langTag="shell" /> : null}
            </div>
          ))}
        </>
      )}

      {/* ─── 2. Agent 使用（推荐）─── */}
      {chapter === "agent" && card(
        <>
          {heading(t("guide_sec_agent"))}

          {subhead(t("guide_mcp_endpoint"))}
          <div className="mt-1 flex flex-wrap items-center gap-2">
            <a
              href={MCP_URL}
              target="_blank"
              rel="noreferrer"
              className={`inline-flex max-w-full items-center gap-1 rounded border px-2 py-1 font-mono text-[12px] ${th.border} ${th.inner} ${linkClass}`}
            >
              <Link2 className="h-3.5 w-3.5 shrink-0" />
              {MCP_URL}
            </a>
            <span className={`text-[11px] ${th.textSecondary}`}>
              {lang === "en" ? "streamable-http · REST and MCP share port 8003" : "streamable-http · REST 与 MCP 共用 8003"}
            </span>
          </div>
          <div className="mt-2 flex flex-wrap gap-4">
            {linkRow(DOC_MINING_URL, t("guide_link_mining"))}
            {linkRow(DOC_QUICKSTART_URL, t("guide_link_quickstart"))}
            {linkRow(OPENAPI_URL, t("guide_link_openapi"))}
          </div>
          {paragraph(t("guide_repo_docs_note"))}

          {subhead(t("guide_chain_title"))}
          <ol className="mt-2 space-y-1">
            {AGENT_CHAIN.map((step, i) => (
              <li key={i} className="flex gap-2 text-[13px]">
                <span className={`w-4 shrink-0 text-right font-mono text-[11px] ${th.textSecondary}`}>{i + 1}</span>
                <span className={th.textPrimary}>{pick(step)}</span>
              </li>
            ))}
          </ol>

          {subhead(t("guide_skills_title"))}
          {dataTable(
            [t("guide_col_tool"), t("guide_col_use")],
            RESEARCH_SKILLS.map((s) => ({ key: s.name, cells: [monoCell(s.name), textCell(pick(s.desc))] })),
            560
          )}
          <CodeBlock code={MCP_CLIENT_CONFIG} langTag="shell" />

          {subhead(t("guide_tools_title").replace("%COUNT%", String(MCP_TOOLS.length)))}
          {dataTable(
            [t("guide_col_tool"), t("guide_col_use")],
            MCP_TOOLS.map((tool) => ({ key: tool.name, cells: [monoCell(tool.name), textCell(pick(tool.desc))] })),
            560
          )}
        </>
      )}

      {/* ─── 3. 因子表达式 ─── */}
      {chapter === "expr" && card(
        <>
          {heading(t("guide_sec_expr"))}
          {paragraph(t("guide_fields_summary"))}

          {subhead(t("guide_fields_title"))}
          {FIELD_GROUPS.map((group) => (
            <div key={group.title.zh}>
              {subhead(pick(group.title))}
              {paragraph(pick(group.note))}
              {dataTable(
                [t("guide_col_name"), t("guide_col_meaning")],
                group.items.map((item) => ({ key: item.name, cells: [monoCell(item.name), textCell(pick(item.desc))] })),
                520
              )}
            </div>
          ))}

          {subhead(
            t("guide_ops_title")
              .replace("%TOTAL%", String(localOps.items.length + wqOps.items.length))
              .replace("%LOCAL%", String(localOps.items.length))
              .replace("%WQONLY%", String(wqOps.items.length))
          )}
          {OPERATOR_GROUPS.map((group) => (
            <div key={group.title.zh} className="mt-2">
              <span
                className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                  group.local
                    ? isDark
                      ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
                      : "border-emerald-200 bg-emerald-50 text-emerald-700"
                    : isDark
                      ? "border-amber-500/30 bg-amber-500/10 text-amber-400"
                      : "border-amber-200 bg-amber-50 text-amber-700"
                }`}
              >
                {`${group.local ? t("guide_ops_local_badge") : t("guide_ops_wq_badge")} · ${group.items.length}`}
              </span>
              {paragraph(pick(group.note))}
              <CodeBlock code={group.items.join("   ")} langTag="operators" />
            </div>
          ))}

          {subhead(t("guide_limits_title"))}
          {paragraph(pick(EXPRESSION_LIMITS))}

          {subhead(t("guide_examples_title"))}
          {EXAMPLES.map((example) => (
            <CodeBlock key={example.expr} code={example.expr} langTag="expression" caption={pick(example.note)} />
          ))}

          {subhead(t("guide_errors_title"))}
          {dataTable(
            [t("guide_err_symptom"), t("guide_err_cause"), t("guide_err_fix")],
            COMMON_ERRORS.map((row) => ({
              key: row.symptom.zh,
              cells: [mutedCell(pick(row.symptom), true), textCell(pick(row.cause)), textCell(pick(row.fix))],
            })),
            760
          )}
        </>
      )}

      {/* ─── 4. MCP run_batch ─── */}
      {chapter === "batch" && card(
        <>
          {heading(t("guide_sec_batch"))}
          {paragraph(pick(RUN_BATCH_INTRO))}
          {paragraph(t("guide_no_cli"))}

          {subhead(t("guide_plan_title"))}
          <CodeBlock code={`run_batch(${PLAN_JSON_SAMPLE.replace(/\n/g, "\n  ")})`} langTag="mcp · json" />

          {subhead(t("guide_args_title"))}
          {dataTable(
            [t("guide_col_name"), t("guide_col_type"), t("guide_col_default"), t("guide_col_meaning")],
            RUN_BATCH_ARGS.map((arg) => ({
              key: arg.name,
              cells: [monoCell(arg.name), mutedCell(arg.type, true), mutedCell(arg.def), textCell(pick(arg.desc))],
            })),
            760
          )}

          {subhead(t("guide_return_title"))}
          {dataTable(
            [t("guide_col_name"), t("guide_col_meaning")],
            RUN_BATCH_RETURN.map((row) => ({ key: row.name, cells: [monoCell(row.name), textCell(pick(row.desc))] })),
            640
          )}

          {subhead(t("guide_batch_notes_title"))}
          <ul className="mt-2 list-disc space-y-1 pl-5">
            {RUN_BATCH_NOTES.map((note, i) => (
              <li key={i} className={`text-[13px] ${th.textSecondary}`}>
                {pick(note)}
              </li>
            ))}
          </ul>
        </>
      )}

      {/* ─── 5. 排障 ─── */}
      {chapter === "trouble" && card(
        <>
          {heading(t("guide_sec_trouble"))}
          {TROUBLESHOOT.map((item) => (
            <div key={item.title.zh}>
              {subhead(pick(item.title))}
              {item.body.map((p, i) => paragraph(pick(p), `${item.title.zh}-${i}`))}
              {item.code ? <CodeBlock code={pick(item.code)} langTag="shell" /> : null}
            </div>
          ))}
        </>
      )}
    </div>
  );
}
