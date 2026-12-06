import { useCallback, useState, useEffect } from "react";
import type { Task } from "./types/backtest";
import { useBacktest } from "./hooks/useBacktest";
import { useTaskHistory } from "./hooks/useTaskHistory";
import { useSession } from "./hooks/useSession";
import { useColorMode } from "./contexts/ColorModeContext";
import Header from "./components/Header";
import BacktestForm from "./components/BacktestForm";
import ProgressTracker from "./components/ProgressTracker";
import ResultsDashboard from "./components/ResultsDashboard";
import IterationPanel from "./components/IterationPanel";
import CompositeBuilder from "./components/CompositeBuilder";
import FactorComparison from "./components/FactorComparison";
import ResearchDashboard from "./components/ResearchDashboard";
import FactorLibraryPage from "./components/FactorLibraryPage";
import DataHealth from "./components/DataHealth";
import GuidePage from "./components/GuidePage";
import TabNavigation, { TABS } from "./components/TabNavigation";
import type { MainTab } from "./components/TabNavigation";
import AppSidebar from "./components/AppSidebar";
import { saveFactor, fetchFactors } from "./api/factorLibrary";
import { submitCompositeBacktest } from "./api/composite";
import { useLang } from "./contexts/LangContext";
import type { CompositeBacktestPayload } from "./api/composite";

// hash 形状：#<tab> 或 #<tab>/<子页>（T30 使用指南页有两个子页，子页由 GuidePage 自己维护）
function getTabFromHash(): MainTab {
  const head = window.location.hash.replace(/^#/, "").split("/")[0];
  const validIds = TABS.map((tab) => tab.id);
  if (validIds.includes(head as MainTab)) return head as MainTab;
  return "dashboard";
}

export default function App() {
  const { isDark } = useColorMode();
  const [activeTab, setActiveTab] = useState<MainTab>(getTabFromHash);
  const [sidebarTab, setSidebarTab] = useState<"sessions" | "factors">("sessions");
  const [factorLibKey, setFactorLibKey] = useState(0);
  const [saving, setSaving] = useState(false);
  const [savedExpressions, setSavedExpressions] = useState<Set<string>>(new Set());

  // Sync activeTab with URL hash（同一 Tab 内的子页标记 #guide/pit 由 GuidePage 维护，这里不覆写）
  useEffect(() => {
    const head = window.location.hash.replace(/^#/, "").split("/")[0];
    if (head !== activeTab) window.location.hash = activeTab;
  }, [activeTab]);

  useEffect(() => {
    const onHashChange = () => {
      const tab = getTabFromHash();
      setActiveTab(tab);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  useEffect(() => {
    fetchFactors().then((data) => {
      setSavedExpressions(new Set(data.factors.map((f) => f.expression)));
    }).catch(() => {});
  }, [factorLibKey]);

  const {
    sessions,
    activeSessionId,
    createSession,
    switchSession,
    renameSession,
    deleteSession,
    refreshSessions,
  } = useSession();

  const { tasks, addTask } = useTaskHistory(activeSessionId);
  // T13：组合回测报告语言同样跟随界面语言
  const { lang } = useLang();

  const onComplete = useCallback(
    (task: Task) => {
      addTask(task);
      refreshSessions();
    },
    [addTask, refreshSessions]
  );

  const {
    activeTask,
    isLoading,
    submit,
    cancel,
    setActiveTask,
    iterationTask,
    isIterating,
    iterate,
    handleSelectCandidate,
  } = useBacktest(onComplete, activeSessionId);

  const handleSubmit = useCallback(
    (req: Parameters<typeof submit>[0]) => {
      submit(req);
    },
    [submit]
  );

  const handleSwitchSession = useCallback(
    (id: string) => {
      switchSession(id);
      setActiveTask(null);
    },
    [switchSession, setActiveTask]
  );

  const handleCreateSession = useCallback(async () => {
    await createSession();
    setActiveTask(null);
  }, [createSession, setActiveTask]);

  const handleCompositeSubmit = useCallback(
    async (payload: CompositeBacktestPayload) => {
      setActiveTab("backtest");
      try {
        const { task_id } = await submitCompositeBacktest({
          ...payload,
          lang,
          session_id: activeSessionId ?? undefined,
        });
        const { streamTask } = await import("./api/client");
        const initial: Task = { task_id, status: "pending", task_type: "composite" as Task["task_type"] };
        setActiveTask(initial);
        streamTask(
          task_id,
          (task) => {
            setActiveTask(task);
            if (task.status === "completed" || task.status === "failed") {
              onComplete(task);
            }
          },
          () => {},
          () => {},
        );
      } catch (err) {
        alert(err instanceof Error ? err.message : "组合回测失败");
      }
    },
    [activeSessionId, setActiveTask, onComplete]
  );

  const handleSaveFactor = useCallback(async () => {
    if (!activeTask?.result || saving) return;
    const expr = activeTask.result.params.expression;
    if (savedExpressions.has(expr)) return;
    setSaving(true);
    try {
      // 评级快照一起存：因子库卡片要显示保存当时的评级
      const summary = { ...((activeTask.result.backtest_summary as unknown as Record<string, unknown>) ?? {}) };
      const rating = activeTask.result.interpretation?.rating;
      if (rating) summary.rating = rating;
      await saveFactor({
        task_id: activeTask.task_id,
        expression: expr,
        metrics: activeTask.result.metrics as unknown as Record<string, unknown>,
        backtest_summary: summary,
        params: activeTask.result.params as unknown as Record<string, unknown>,
        report_url: activeTask.result.report_url,
      });
      setSavedExpressions((prev) => new Set(prev).add(expr));
      setFactorLibKey((k) => k + 1);
      setSidebarTab("factors");
    } catch (e) {
      const msg = e instanceof Error ? e.message : "未知错误";
      if (msg.includes("已收藏")) {
        setSavedExpressions((prev) => new Set(prev).add(expr));
      } else {
        alert("收藏失败: " + msg);
      }
    } finally {
      setSaving(false);
    }
  }, [activeTask, saving, savedExpressions]);

  const showProgress =
    activeTask &&
    activeTask.status !== "pending" &&
    activeTask.status !== "completed" &&
    activeTask.status !== "failed";
  const showResults = activeTask?.status === "completed" && activeTask.result;
  const showError = activeTask?.status === "failed";


  return (
    <div className={`min-h-screen ${isDark ? "bg-gray-950" : "bg-[#f9fafb]"}`}>
      <Header />

      {/* Main navigation tabs */}
      <TabNavigation activeTab={activeTab} onTabChange={setActiveTab} isDark={isDark} />

      <div className="mx-auto max-w-7xl px-6 py-6 flex gap-6">
        {/* Main content area — changes per tab */}
        <main className={`min-w-0 space-y-4 ${activeTab === "backtest" ? "flex-1" : "w-full"}`}>
          {activeTab === "dashboard" && (
            <ResearchDashboard />
          )}

          {activeTab === "backtest" && (
            <>
              <BacktestForm onSubmit={handleSubmit} isLoading={isLoading} />

              {showProgress && (
                <ProgressTracker status={activeTask.status} expression={activeTask.expression} onCancel={cancel} />
              )}

              {showError && activeTask && (
                <div className="rounded-xl border border-red-200 bg-red-50 p-4">
                  <p className="text-sm font-medium text-red-700">回测失败</p>
                  <p className="mt-1 text-sm text-red-600">{typeof activeTask.error === "string" ? activeTask.error : (activeTask.error && typeof activeTask.error === "object" ? JSON.stringify(activeTask.error) : "未知错误")}</p>
                  {activeTask.expression && (
                    <p className="mt-2 text-xs text-red-500 font-mono">表达式: {activeTask.expression}</p>
                  )}
                </div>
              )}

              {showResults && activeTask.result && (
                <ResultsDashboard
                  result={activeTask.result}
                  taskId={activeTask.task_id}
                  onSaveFactor={handleSaveFactor}
                  isSaving={saving}
                  isSaved={savedExpressions.has(activeTask.result.params.expression)}
                  iterationSlot={
                    <IterationPanel
                      parentTaskId={activeTask.task_id}
                      iterationTask={iterationTask}
                      isIterating={isIterating}
                      onIterate={iterate}
                      onSelectCandidate={handleSelectCandidate}
                    />
                  }
                />
              )}
            </>
          )}

          {activeTab === "composite" && (
            <CompositeBuilder
              onSubmit={handleCompositeSubmit}
              isLoading={isLoading}
              savedExpressions={Array.from(savedExpressions)}
            />
          )}

          {activeTab === "comparison" && (
            <FactorComparison savedExpressions={Array.from(savedExpressions)} />
          )}

          {activeTab === "factors" && (
            <FactorLibraryPage onChanged={() => setFactorLibKey((k) => k + 1)} />
          )}

          {activeTab === "health" && (
            <DataHealth />
          )}

          {activeTab === "guide" && (
            <GuidePage />
          )}

        </main>

        {activeTab === "backtest" && (
          <AppSidebar
            sidebarTab={sidebarTab}
            onSidebarTabChange={setSidebarTab}
            sessions={sessions}
            activeSessionId={activeSessionId}
            tasks={tasks}
            activeTaskId={activeTask?.task_id}
            onCreateSession={handleCreateSession}
            onSwitchSession={handleSwitchSession}
            onRenameSession={renameSession}
            onDeleteSession={deleteSession}
            onSelectTask={(task) => setActiveTask(task)}
            factorLibKey={factorLibKey}
          />
        )}
      </div>
    </div>
  );
}
