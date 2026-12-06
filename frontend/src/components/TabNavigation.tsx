import { FlaskConical, Layers, BarChart3, LayoutDashboard, Activity, Library, BookOpen } from "lucide-react";
import { useLang } from "../contexts/LangContext";

export type MainTab = "backtest" | "composite" | "comparison" | "factors" | "dashboard" | "health" | "guide";

export const TABS: { id: MainTab; label: string; icon: typeof FlaskConical; color: string }[] = [
  { id: "dashboard", label: "研究总览", icon: LayoutDashboard, color: "amber" },
  { id: "backtest", label: "单因子回测", icon: FlaskConical, color: "blue" },
  { id: "composite", label: "多因子组合", icon: Layers, color: "purple" },
  { id: "comparison", label: "因子对比", icon: BarChart3, color: "emerald" },
  // T11: 因子库 Tab —— 固定在「因子对比」之后、「数据健康」之前
  { id: "factors", label: "因子库", icon: Library, color: "teal" },
  { id: "health", label: "数据健康", icon: Activity, color: "rose" },
  // T30: 使用指南 Tab —— 固定在「数据健康」之后，现有 6 个 Tab 的顺序不变
  { id: "guide", label: "使用指南", icon: BookOpen, color: "indigo" },
];

interface Props {
  activeTab: MainTab;
  onTabChange: (tab: MainTab) => void;
  isDark: boolean;
}

export default function TabNavigation({ activeTab, onTabChange, isDark }: Props) {
  const { t } = useLang();
  return (
    <div className={`border-b ${isDark ? "border-gray-800 bg-gray-900" : "border-gray-200 bg-white"}`}>
      <div className="mx-auto max-w-7xl px-6">
        {/* T30 起 7 个 Tab：窄屏时横向滚动，不撑破容器 */}
        <nav className="flex items-center gap-1 -mb-px overflow-x-auto">
          {/* Tab buttons */}
          {TABS.map((tab) => {
            const Icon = tab.icon;
            const isActive = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                onClick={() => onTabChange(tab.id)}
                className={`flex shrink-0 items-center gap-1.5 whitespace-nowrap px-2.5 py-3 text-sm font-medium border-b-2 transition-colors md:gap-2 md:px-4 ${
                  isActive
                    ? isDark
                      ? "border-blue-400 text-blue-400"
                      : `border-${tab.color}-600 text-${tab.color}-600`
                    : isDark
                      ? "border-transparent text-gray-500 hover:text-gray-300 hover:border-gray-700"
                      : "border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300"
                }`}
                style={isActive && !isDark ? {
                  borderBottomColor: tab.color === "blue" ? "#2563eb"
                    : tab.color === "rose" ? "#e11d48"
                    : tab.color === "indigo" ? "#4f46e5"
                    : tab.color === "amber" ? "#d97706"
                    : tab.color === "purple" ? "#9333ea"
                    : tab.color === "teal" ? "#0d9488"
                    : "#059669",
                  color: tab.color === "blue" ? "#2563eb"
                    : tab.color === "rose" ? "#e11d48"
                    : tab.color === "indigo" ? "#4f46e5"
                    : tab.color === "amber" ? "#d97706"
                    : tab.color === "purple" ? "#9333ea"
                    : tab.color === "teal" ? "#0d9488"
                    : "#059669",
                } : isActive && isDark ? {
                  borderBottomColor: "#60a5fa",
                  color: "#93bbfd",
                } : undefined}
              >
                <Icon className="h-4 w-4" />
                {t(`tab_${tab.id}`)}
              </button>
            );
          })}
        </nav>
      </div>
    </div>
  );
}
