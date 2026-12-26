import { useEffect, useState } from "react";
import { api } from "../api";
import { useAsync } from "../useAsync";
import { useJobSocket } from "../useJobSocket";
import { ArticleView } from "./ArticleView";
import { Collapsible } from "./Collapsible";
import { useConfirm } from "./ConfirmDialog";
import { GatePanel } from "./GatePanel";
import { PublishPanel } from "./PublishPanel";
import { ReviewPanel } from "./ReviewPanel";
import { Spinner } from "./Spinner";
import { StageTimeline } from "./StageTimeline";
import { TaskGraph } from "./TaskGraph";

// While a job is running or parked, its status/gate/graph change out from
// under the page. Terminal states don't, so neither the socket nor the
// fallback poll below bother running for them.
const ACTIVE = new Set(["created", "running", "awaiting_input"]);

export function JobDetail({
  jobId,
  isAdmin,
  onBack,
}: {
  jobId: string;
  isAdmin: boolean;
  onBack: () => void;
}) {
  const confirm = useConfirm();
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [resuming, setResuming] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const job = useAsync(() => api.getJob(jobId), [jobId], { pollMs: 3000 });
  const active = job.data != null && ACTIVE.has(job.data.status);

  // Primary channel while active: pushed the instant the backend checkpoints,
  // not up to 3s late. The REST poll below only fills the gap before the
  // socket connects and takes back over automatically if it drops.
  const live = useJobSocket(jobId, active);

  const gate = useAsync(() => api.getGate(jobId), [jobId], {
    pollMs: active && !live.connected ? 3000 : null,
  });
  const tasks = useAsync(() => api.getTasks(jobId).catch(() => []), [jobId], {
    pollMs: active && !live.connected ? 3000 : null,
  });
  const stages = useAsync(() => api.getStages(jobId), [jobId]);
  const cost = useAsync(() => api.getCost(jobId), [jobId]);
  const review = useAsync(() => api.getReview(jobId), [jobId]);

  // A live status transition (e.g. into awaiting_input) means there may be a
  // fresh gate to show right now — don't wait for the next poll tick. This is
  // the only trigger once the socket is connected: the gate poll below turns
  // itself off at that point, so without this a parked job would only show
  // its gate after a manual refresh.
  useEffect(() => {
    if (live.jobStatus && job.data && live.jobStatus !== job.data.status) {
      job.reload();
      gate.reload();
    }
    // job.data/gate.data and their reload()s are deliberately excluded:
    // reload() is stable and re-running this because job.data just changed
    // (from the reload this effect itself triggered) would loop.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live.jobStatus]);

  useEffect(() => {
    if (live.doneCount === 0) return;
    // The run just ended — one refetch each for the artifacts that only
    // exist once it's over (article, final cost) plus the job record itself.
    job.reload();
    cost.reload();
    stages.reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live.doneCount]);

  const taskData = live.tasks ?? tasks.data;
  const displayStatus = job.data?.status === "running" ? live.jobStatus ?? job.data.status : job.data?.status;

  const resume = async () => {
    setResuming(true);
    setResumeError(null);
    try {
      await api.resumeJob(jobId);
      job.reload();
    } catch (err) {
      setResumeError(err instanceof Error ? err.message : String(err));
    } finally {
      setResuming(false);
    }
  };

  const cancel = async () => {
    const ok = await confirm("Stop this job? It'll pause at the next checkpoint, not instantly.", {
      title: "Stop job",
      confirmLabel: "Stop job",
      danger: true,
    });
    if (!ok) return;
    setCancelling(true);
    setCancelError(null);
    try {
      await api.cancelJob(jobId);
      job.reload();
    } catch (err) {
      setCancelError(err instanceof Error ? err.message : String(err));
    } finally {
      setCancelling(false);
    }
  };

  const deleteArticle = async () => {
    if (!job.data) return;
    const ok = await confirm(`Permanently delete "${job.data.topic}"? This can't be undone.`, {
      title: "Delete article",
      confirmLabel: "Delete article",
      danger: true,
    });
    if (!ok) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await api.deleteJob(jobId);
      onBack();
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : String(err));
      setDeleting(false);
    }
  };

  return (
    <div>
      <button className="link" onClick={onBack}>
        ← All jobs
      </button>

      {job.loading && <p className="muted">Loading…</p>}
      {job.error && <p className="error">{job.error}</p>}

      {job.data && (
        <>
          <div className="job-detail-header">
            <h2>{job.data.topic}</h2>
            <div className="job-detail-actions">
              {job.data.status === "running" && (
                <button className="secondary small danger" disabled={cancelling} onClick={cancel}>
                  {cancelling && <Spinner />}
                  {cancelling ? "Stopping…" : "Stop"}
                </button>
              )}
              {isAdmin && (
                <button
                  className="secondary small danger"
                  disabled={deleting || job.data.status === "running"}
                  title={
                    job.data.status === "running"
                      ? "Cancel or wait for the job to finish before deleting"
                      : undefined
                  }
                  onClick={deleteArticle}
                >
                  {deleting && <Spinner />}
                  {deleting ? "Deleting…" : "Delete article"}
                </button>
              )}
            </div>
          </div>
          {deleteError && <p className="error">{deleteError}</p>}
          {cancelError && <p className="error">{cancelError}</p>}
          <p className="meta">
            <span className={`badge status-${displayStatus}`}>{displayStatus}</span>
            {active && (
              <span className={`live-dot ${live.connected ? "live-on" : "live-off"}`} title={live.connected ? "Live" : "Reconnecting…"} />
            )}
            <code>{job.data.short_id}</code>
            {job.data.word_count ? ` · ${job.data.word_count} words` : ""}
            {job.data.style ? ` · ${job.data.style}` : ""}
            {job.data.revision_count ? ` · ${job.data.revision_count} revisions` : ""}
            {live.liveCostUsd != null ? ` · $${live.liveCostUsd.toFixed(4)} so far` : ""}
          </p>
          {job.data.error && <p className="error">{job.data.error}</p>}
          {(job.data.status === "paused" || job.data.status === "failed") && (
            <div className="gate-actions">
              <button disabled={resuming} onClick={resume}>
                {resuming && <Spinner />}
                {resuming ? "Resuming…" : "Resume from checkpoint"}
              </button>
              {resumeError && <span className="error">{resumeError}</span>}
            </div>
          )}
        </>
      )}

      {gate.data && (
        <GatePanel
          jobId={jobId}
          gate={gate.data}
          onAnswered={() => {
            gate.reload();
            job.reload();
          }}
        />
      )}

      {job.data?.status === "completed" && (
        <Collapsible title="Article">
          <ArticleView jobId={jobId} />
        </Collapsible>
      )}

      {job.data?.status === "completed" && (
        <Collapsible title="Publish">
          <PublishPanel jobId={jobId} isAdmin={isAdmin} />
        </Collapsible>
      )}

      {review.data &&
        (review.data.verdicts.length > 0 || review.data.revision_history.length > 0) && (
          <Collapsible title="Review & Revisions" defaultOpen={false}>
            <ReviewPanel review={review.data} />
          </Collapsible>
        )}

      {cost.data && cost.data.per_model.length > 0 && (
        <Collapsible title="Cost" right={<span className="muted">${cost.data.total_cost_usd.toFixed(4)}</span>}>
          <table>
            <thead>
              <tr>
                <th>Provider</th>
                <th>Model</th>
                <th className="num">Calls</th>
                <th className="num">In</th>
                <th className="num">Out</th>
                <th className="num">Cost</th>
              </tr>
            </thead>
            <tbody>
              {cost.data.per_model.map((m) => (
                <tr key={`${m.provider}:${m.model}`}>
                  <td>{m.provider}</td>
                  <td>
                    <code>{m.model}</code>
                  </td>
                  <td className="num">{m.calls}</td>
                  <td className="num">{m.input_tokens.toLocaleString()}</td>
                  <td className="num">{m.output_tokens.toLocaleString()}</td>
                  <td className="num">${m.cost_usd.toFixed(4)}</td>
                </tr>
              ))}
              {cost.data.images.generated > 0 && (
                <tr>
                  <td>google</td>
                  <td>
                    <code>{cost.data.images.model || "imagen"}</code>
                  </td>
                  <td className="num">{cost.data.images.generated} img</td>
                  <td className="num">—</td>
                  <td className="num">—</td>
                  <td className="num">${cost.data.images.cost_usd.toFixed(4)}</td>
                </tr>
              )}
            </tbody>
          </table>
        </Collapsible>
      )}

      {taskData && taskData.length > 0 && (
        <Collapsible title="Task graph">
          <TaskGraph
            tasks={taskData}
            imagesRequested={Boolean(
              job.data?.preferences?.main_image || job.data?.preferences?.content_images,
            )}
          />
          {taskData.some((t) => t.error) && (
            <ul className="task-errors">
              {taskData
                .filter((t) => t.error)
                .map((t) => (
                  <li key={t.id}>
                    <code>{t.id}</code> <span className="error">{t.error}</span>
                  </li>
                ))}
            </ul>
          )}
        </Collapsible>
      )}

      {taskData?.length === 0 && (
        <p className="muted">
          No task graph — this job ran before task-graph checkpointing. See stages below.
        </p>
      )}

      {stages.data && stages.data.length > 0 && (
        <Collapsible
          title="Timeline"
          right={<span className="muted">{stages.data.length} stages</span>}
          defaultOpen={false}
        >
          <StageTimeline jobId={jobId} stages={stages.data} />
        </Collapsible>
      )}
    </div>
  );
}
