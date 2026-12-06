import { useCallback, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import { uiTheme } from "../utils/uiTheme";

interface Props {
  code: string;
  /** 代码块上方的一行说明（已按当前语言取好） */
  caption?: string;
  /** 语言标签，仅作提示（shell / json / text） */
  langTag?: string;
}

/** 可复制的代码块：窄屏横向滚动，不撑破布局。 */
export default function CodeBlock({ code, caption, langTag }: Props) {
  const { isDark } = useColorMode();
  const { t } = useLang();
  const th = uiTheme(isDark);
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  const codeRef = useRef<HTMLElement | null>(null);

  const fallbackCopy = (text: string): boolean => {
    // 非安全上下文（http 且非 127.0.0.1）或部分浏览器不给 clipboard 权限：退回选中 + execCommand
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "0";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  };

  const copy = useCallback(async () => {
    setFailed(false);
    let ok = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(code);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok) ok = fallbackCopy(code);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
      return;
    }
    // 两条路都不通（例如文档没有焦点、剪贴板被策略拒绝）：把代码整段选中，Ctrl+C 直接可用
    const el = codeRef.current;
    const selection = window.getSelection();
    if (el && selection) {
      const range = document.createRange();
      range.selectNodeContents(el);
      selection.removeAllRanges();
      selection.addRange(range);
    }
    setFailed(true);
  }, [code]);

  return (
    <div className={`mt-2 overflow-hidden rounded-lg border ${th.border} ${th.inner}`}>
      <div className={`flex items-center justify-between gap-2 px-3 py-1.5 border-b ${th.border}`}>
        <span className={`min-w-0 truncate text-[10px] font-semibold uppercase tracking-wider ${th.textSecondary}`}>
          {langTag || "text"}
          {caption ? <span className="ml-2 font-normal normal-case tracking-normal">{caption}</span> : null}
        </span>
        <button
          type="button"
          onClick={copy}
          className={`inline-flex shrink-0 items-center gap-1 rounded border px-2 py-0.5 text-[10px] font-semibold transition-colors ${
            copied
              ? "border-emerald-300 text-emerald-600"
              : isDark
                ? "border-[#30363d] text-gray-400 hover:text-gray-200"
                : "border-gray-300 text-gray-500 hover:text-gray-700"
          }`}
        >
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
          {copied ? t("guide_copied") : failed ? t("guide_copy_failed") : t("guide_copy")}
        </button>
      </div>
      <pre className="overflow-x-auto px-3 py-2">
        <code ref={codeRef} className={`block whitespace-pre font-mono text-[11px] leading-relaxed ${th.textPrimary}`}>{code}</code>
      </pre>
    </div>
  );
}
