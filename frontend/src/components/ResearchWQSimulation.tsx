import { useEffect, useState } from "react";
import { authFetch, parseError } from "../api/client";
import { useLang } from "../contexts/LangContext";

interface Preview {
  eligible: boolean;
  reason: string | null;
  region: string;
  universe: string;
  task_id: string | null;
  expression?: string | null;
}

interface Simulation {
  status: string;
  error?: string;
  result?: { alpha_id?: string; simulation_id?: string; is_metrics?: { sharpe?: number; fitness?: number } };
}

export default function ResearchWQSimulation({ taskId }: { taskId: string }) {
  const { t } = useLang();
  const url = `/api/v1/wq-brain/research/${taskId}`;
  const [preview, setPreview] = useState<Preview>();
  const [simulation, setSimulation] = useState<Simulation>();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void authFetch(url, { signal: controller.signal }).then(async (res) => {
      if (!res.ok) throw new Error(await parseError(res));
      setPreview(await res.json());
    }).catch((reason) => { if (!controller.signal.aborted) setError(String(reason)); });
    return () => controller.abort();
  }, [url]);

  const remoteId = preview?.task_id;
  const settled = simulation?.status === "completed" || simulation?.status === "failed";
  useEffect(() => {
    if (!remoteId || settled) return;
    const controller = new AbortController();
    const refresh = async () => {
      try {
        const res = await authFetch(`/api/v1/tasks/${remoteId}`, { signal: controller.signal });
        if (!res.ok) throw new Error(await parseError(res));
        const task = await res.json() as Simulation;
        if (!controller.signal.aborted) { setSimulation(task); setError(""); }
      } catch (reason) {
        if (!controller.signal.aborted) setError(String(reason));
      }
    };
    void refresh();
    const interval = setInterval(() => void refresh(), 3000);
    return () => { clearInterval(interval); controller.abort(); };
  }, [remoteId, settled]);

  async function submit() {
    if (!preview?.eligible || submitting || remoteId) return;
    setSubmitting(true);
    setError("");
    try {
      const res = await authFetch(url, { method: "POST" });
      if (!res.ok) throw new Error(await parseError(res));
      const payload = await res.json();
      setPreview({ ...preview, task_id: payload.task_id });
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="space-y-2 rounded-lg border border-current/20 p-3 text-sm">
      <h3 className="font-semibold">{t("wq_remote_simulation")}</h3>
      {preview && <p>{preview.region} / {preview.universe}</p>}
      {preview?.reason && <p>{preview.reason}</p>}
      {preview?.expression && <code className="block break-all">{preview.expression}</code>}
      {preview?.eligible && !remoteId && (
        <button type="button" onClick={() => void submit()} disabled={submitting} className="rounded border px-3 py-1 disabled:opacity-50">
          {t("wq_remote_submit")}
        </button>
      )}
      {remoteId && (
        <p role="status">
          {t(simulation?.status === "completed" ? "wq_remote_ready"
            : simulation?.status === "failed" ? "wq_remote_failed" : "wq_remote_pending")}
          {": "}{simulation?.result?.alpha_id ?? simulation?.result?.simulation_id ?? remoteId}
        </p>
      )}
      {simulation?.result?.is_metrics && (
        <p>{t("m_wq_sharpe")}: {simulation.result.is_metrics.sharpe?.toFixed(2) ?? "—"}
          {" · "}{t("m_wq_fitness")}: {simulation.result.is_metrics.fitness?.toFixed(3) ?? "—"}</p>
      )}
      {(error || simulation?.error) && <p role="alert">{error || simulation?.error}</p>}
    </section>
  );
}
