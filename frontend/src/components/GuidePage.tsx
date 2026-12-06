import { BookOpen, Database } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import GuideUsage from "./GuideUsage";
import GuidePitPanel from "./GuidePitPanel";

/**
 * 顶级 Tab「使用指南」（T30）：同一页面内切换两个子页，不新增顶级 Tab。
 * 子页状态写进 hash（#guide 与 #guide/pit），刷新/直链都能落到同一子页；
 * App 只在 Tab 真的换了时才覆写 hash，所以这里的子页标记不会被冲掉。
 */
type GuideSub = "usage" | "pit";

const SUBS: { id: GuideSub; labelKey: string; icon: typeof BookOpen }[] = [
  { id: "usage", labelKey: "guide_sub_usage", icon: BookOpen },
  { id: "pit", labelKey: "guide_sub_pit", icon: Database },
];

function readSubFromHash(): GuideSub {
  const parts = window.location.hash.replace(/^#/, "").split("/");
  return parts[1] === "pit" ? "pit" : "usage";
}

export default function GuidePage() {
  const { isDark } = useColorMode();
  const { t, lang, setLang } = useLang();
  const [sub, setSubState] = useState<GuideSub>(readSubFromHash);

  const setSub = useCallback((next: GuideSub) => {
    setSubState(next);
    window.location.hash = next === "pit" ? "guide/pit" : "guide";
  }, []);

  useEffect(() => {
    const onHashChange = () => setSubState(readSubFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  return (
    <div className="space-y-4">
      <div
        className={`flex flex-wrap items-center gap-1 rounded-xl border px-2 py-2 ${
          isDark ? "border-[#21262d] bg-[#0d1117]" : "border-gray-200 bg-white"
        }`}
      >
        {SUBS.map((item) => {
          const Icon = item.icon;
          const active = sub === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setSub(item.id)}
              className={`flex items-center gap-2 rounded-lg px-3 py-1.5 text-[13px] font-medium transition-colors ${
                active
                  ? isDark
                    ? "bg-[#161b22] text-indigo-300"
                    : "bg-indigo-50 text-indigo-700"
                  : isDark
                    ? "text-gray-400 hover:text-gray-200"
                    : "text-gray-500 hover:text-gray-700"
              }`}
            >
              <Icon className="h-4 w-4" />
              {t(item.labelKey)}
            </button>
          );
        })}
        {/* 与「研究总览」同一套语言切换：本页正文全部双语，就地切换最直接 */}
        <div className="ml-auto flex items-center gap-1.5">
          <span className={`text-[11px] ${isDark ? "text-gray-500" : "text-gray-400"}`}>{t("lang_switch")}</span>
          {(["zh", "en"] as const).map((l) => (
            <button
              key={l}
              type="button"
              onClick={() => setLang(l)}
              className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                lang === l
                  ? isDark
                    ? "bg-blue-500/15 text-blue-400"
                    : "bg-blue-50 text-blue-700"
                  : isDark
                    ? "text-gray-400 hover:bg-[#1c2128] hover:text-gray-200"
                    : "text-gray-500 hover:bg-gray-100 hover:text-gray-900"
              }`}
            >
              {l === "zh" ? "中文" : "English"}
            </button>
          ))}
        </div>
      </div>

      <p className={`text-[12px] leading-relaxed ${isDark ? "text-gray-500" : "text-gray-500"}`}>{t("guide_lead")}</p>

      {sub === "usage" ? <GuideUsage /> : <GuidePitPanel />}
    </div>
  );
}
