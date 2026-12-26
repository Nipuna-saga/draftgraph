import { api } from "../api";
import { useAsync } from "../useAsync";

/** Admin-only: what each procrastinate worker process is doing right now —
 * idle, or which account's job it's running, which job, and which stage of
 * it. High-level status, not logs. Only ever mounted from App's admin nav
 * entry, itself gated on role. */
export function Workers({ onBack }: { onBack: () => void }) {
  const workers = useAsync(() => api.listWorkers(), [], { pollMs: 5000 });

  return (
    <div className="workers">
      <button className="link" onClick={onBack}>
        ← All jobs
      </button>
      <h2>Workers</h2>
      <p className="muted">
        Live status of each worker process. Empty on a SQLite deployment — jobs run in-process
        there, with no separate worker fleet.
      </p>

      {workers.loading && <p className="muted">Loading…</p>}
      {workers.error && <p className="error">{workers.error}</p>}
      {workers.data && workers.data.length === 0 && (
        <p className="muted">No worker processes reporting.</p>
      )}
      {workers.data && workers.data.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Worker</th>
              <th>Status</th>
              <th>Account</th>
              <th>Job</th>
              <th>Stage</th>
              <th>Last heartbeat</th>
            </tr>
          </thead>
          <tbody>
            {workers.data.map((w) => (
              <tr key={w.worker_id}>
                <td>
                  <code>#{w.worker_id}</code>
                </td>
                <td>
                  <span className={`badge status-${w.alive ? "running" : "failed"}`}>
                    {w.alive ? "alive" : "stale"}
                  </span>
                </td>
                <td>{w.current_job?.owner_email ?? <span className="muted">—</span>}</td>
                <td>
                  {w.current_job ? (
                    <>
                      <code>({w.current_job.short_id})</code> {w.current_job.topic}
                    </>
                  ) : (
                    <span className="muted">idle</span>
                  )}
                </td>
                <td>{w.current_job?.current_stage ?? "—"}</td>
                <td className="muted">{new Date(w.last_heartbeat).toLocaleTimeString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
