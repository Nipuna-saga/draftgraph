import { api } from "../api";
import { useAsync } from "../useAsync";

/** Two different totals side by side, easy to mistake for one number:
 * - "Your usage": this account's own spend/tokens/jobs (api.getStats(),
 *   scoped server-side to the caller — everything for an admin).
 * - "Shared budget": the whole deployment's spend against AGENTIC_BUDGET_USD,
 *   the ceiling that blocks *anyone* from starting a job once it's hit — not
 *   a per-user allowance, so it's deliberately not scoped to this account.
 * Labeled explicitly since a user with $0/0 jobs of their own otherwise has
 * no way to tell why the budget pill still shows other people's spend.
 * Polls slowly — this isn't the page a running job's own live cost belongs
 * on (that's the per-job WS channel), it's the "how much is left" glance. */
export function StatsBar() {
  const stats = useAsync(() => api.getStats(), [], { pollMs: 10_000 });
  const budget = useAsync(() => api.getBudget(), [], { pollMs: 10_000 });

  if (!stats.data) return null;

  const b = budget.data;
  const fraction = b?.allocated_usd ? Math.min(b.spent_usd / b.allocated_usd, 1) : null;
  const low = fraction != null && fraction >= 0.9;

  return (
    <div className="stats-bar">
      <span className="stats-group" title="Your own jobs only">
        <span className="stats-group-label">Your usage</span>
        <span>
          <strong>${stats.data.total_cost_usd.toFixed(2)}</strong> spent
        </span>
        <span className="muted">
          {(stats.data.total_input_tokens + stats.data.total_output_tokens).toLocaleString()}{" "}
          tokens
        </span>
        <span className="muted">
          {stats.data.job_count} {stats.data.job_count === 1 ? "job" : "jobs"}
        </span>
      </span>
      {b?.allocated_usd != null && (
        <span
          className="stats-group"
          title="Shared across every user on this deployment — the ceiling that blocks new jobs once it's hit"
        >
          <span className="stats-group-label">Shared budget</span>
          <span className={`budget-pill ${low ? "budget-low" : ""}`}>
            <span
              className="budget-fill"
              style={{ width: `${Math.round((fraction ?? 0) * 100)}%` }}
            />
            <span className="budget-label">
              ${b.remaining_usd!.toFixed(2)} left of ${b.allocated_usd.toFixed(2)}
            </span>
          </span>
        </span>
      )}
    </div>
  );
}
