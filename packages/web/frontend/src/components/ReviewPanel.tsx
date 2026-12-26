import type { Review } from "../api";

/** Reviewer voting and revision history — the "why" behind a
 * review_round/revise_sections node in the task graph: every supervisor's
 * score and feedback per section, and which sections got revised and why
 * (the average score that missed the approval threshold). */
export function ReviewPanel({ review }: { review: Review }) {
  const { verdicts, revision_history } = review;

  // Group verdicts by section so each section's reviewers sit together.
  const bySection = new Map<string, typeof verdicts>();
  for (const v of verdicts) {
    const existing = bySection.get(v.section_id);
    if (existing) existing.push(v);
    else bySection.set(v.section_id, [v]);
  }

  return (
    <div>
      {revision_history.length > 0 && (
        <div className="revision-history">
          {revision_history.map((r) => (
            <div key={r.round} className="revision-round">
              <strong>Round {r.round}:</strong> revised{" "}
              {r.revised_sections.map((sid, i) => (
                <span key={sid}>
                  {i > 0 ? ", " : ""}
                  <code>{sid}</code>{" "}
                  <span className="muted">
                    ({(r.avg_scores[sid] ?? 0).toFixed(1)}/10)
                  </span>
                </span>
              ))}
            </div>
          ))}
        </div>
      )}

      {bySection.size > 0 && (
        <ul className="verdict-list">
          {[...bySection.entries()].map(([sectionId, sectionVerdicts]) => (
            <li key={sectionId}>
              <div className="verdict-section-header">
                <code>{sectionId}</code>
                <span className="muted">
                  avg {(sectionVerdicts.reduce((s, v) => s + v.score, 0) / sectionVerdicts.length).toFixed(1)}/10
                </span>
              </div>
              <ul className="verdict-votes">
                {sectionVerdicts.map((v, i) => (
                  <li key={i} className={`vote vote-${v.verdict}`}>
                    <span className="vote-header">
                      <strong>{v.supervisor_id}</strong>
                      <span className={`badge ${v.verdict === "approve" ? "status-completed" : "status-running"}`}>
                        {v.score.toFixed(1)}/10 · {v.verdict}
                      </span>
                      {!v.plan_adherence && <span className="tag">off-plan</span>}
                    </span>
                    <p className="muted">{v.feedback}</p>
                  </li>
                ))}
              </ul>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
