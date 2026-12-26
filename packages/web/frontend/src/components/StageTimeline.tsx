import { useState } from "react";
import type { Stage } from "../api";
import { ArtifactViewer } from "./ArtifactViewer";

/**
 * Gantt-style view of stage execution: one row per stage, bar position and
 * width from real started/completed timestamps. Parallel work is visible as
 * bars sharing the same horizontal span — the honest view of what the flat
 * stages table makes look sequential.
 *
 * Zoomable (pixels-per-second), because a run spans anywhere from ~30s (query
 * planning alone) to several minutes (a full article) and no single fixed
 * width reads well at both ends. Bars for stages that wrote an output file
 * (research notes, merged research, the angle/plan JSON, ...) are clickable —
 * answers "what did Research: researcher_2 actually produce" without needing
 * filesystem access to the job folder.
 */
export function StageTimeline({ jobId, stages }: { jobId: string; stages: Stage[] }) {
  const [pxPerSec, setPxPerSec] = useState(DEFAULT_PX_PER_SEC);
  const [selected, setSelected] = useState<string | null>(null);

  const timed = stages
    .filter((s) => s.started_at != null)
    .sort((a, b) => Date.parse(a.started_at!) - Date.parse(b.started_at!));
  if (timed.length === 0) return null;

  const t0 = Date.parse(timed[0].started_at!);
  const t1 = Math.max(
    ...timed.map((s) => (s.completed_at ? Date.parse(s.completed_at) : Date.parse(s.started_at!))),
  );
  const spanSec = Math.max((t1 - t0) / 1000, 1);

  const axisH = 22;
  const chartW = Math.max(spanSec * pxPerSec, 200);
  const height = timed.length * ROW_H + axisH;
  // Full label always visible — sized to the longest one rather than a fixed
  // column that ellipsizes and hides which stage a bar belongs to.
  const labelW = Math.min(
    360,
    Math.max(120, ...timed.map((s) => s.stage_label.length * 6.4 + 16)),
  );

  const x = (ms: number) => ((ms - t0) / 1000) * pxPerSec;

  return (
    <div>
      <div className="timeline-toolbar">
        <button
          className="secondary small"
          disabled={pxPerSec <= MIN_PX_PER_SEC}
          onClick={() => setPxPerSec((z) => Math.max(MIN_PX_PER_SEC, z / 1.6))}
        >
          −
        </button>
        <button
          className="secondary small"
          disabled={pxPerSec >= MAX_PX_PER_SEC}
          onClick={() => setPxPerSec((z) => Math.min(MAX_PX_PER_SEC, z * 1.6))}
        >
          +
        </button>
        <button className="secondary small" onClick={() => setPxPerSec(DEFAULT_PX_PER_SEC)}>
          Reset zoom
        </button>
        <span className="muted">{spanSec < 60 ? `${spanSec.toFixed(0)}s total` : `${(spanSec / 60).toFixed(1)}m total`}</span>
      </div>
      <div className="graph-scroll">
        <div className="timeline" style={{ minWidth: chartW + labelW }}>
          <div className="timeline-labels" style={{ width: labelW }}>
            {timed.map((s) => (
              <div key={s.id} className="timeline-label">
                {s.stage_label}
              </div>
            ))}
          </div>
          <svg
            width={chartW}
            height={height}
            viewBox={`0 0 ${chartW} ${height}`}
            role="img"
            aria-label="Stage execution timeline"
          >
            {ticks(spanSec * 1000).map((ms) => (
              <g key={ms}>
                <line
                  className="tick"
                  x1={x(t0 + ms)}
                  y1={0}
                  x2={x(t0 + ms)}
                  y2={height - axisH}
                />
                <text className="tick-text" x={x(t0 + ms) + 3} y={height - 8}>
                  {formatOffset(ms)}
                </text>
              </g>
            ))}
            {timed.map((s, i) => {
              const start = Date.parse(s.started_at!);
              const end = s.completed_at ? Date.parse(s.completed_at) : start;
              const w = Math.max(x(end) - x(start), 2);
              const clickable = s.output_path != null;
              return (
                <g
                  key={s.id}
                  className={clickable ? "bar-clickable" : ""}
                  onClick={() => clickable && setSelected(s.output_path)}
                >
                  <rect
                    className={`bar bar-${s.status}`}
                    x={x(start)}
                    y={i * ROW_H + 3}
                    width={w}
                    height={ROW_H - 6}
                    rx={3}
                  >
                    <title>
                      {s.stage_label}
                      {s.agent_role ? ` — ${s.agent_role}` : ""}
                      {s.duration_seconds != null ? ` — ${s.duration_seconds.toFixed(1)}s` : ""}
                      {s.error ? ` — ${s.error}` : ""}
                      {clickable ? " — click to view output" : ""}
                    </title>
                  </rect>
                  {s.duration_seconds != null && s.duration_seconds >= 1 && w > 34 && (
                    <text className="bar-text" x={x(start) + w - 4} y={i * ROW_H + ROW_H / 2 + 1}>
                      {s.duration_seconds.toFixed(0)}s
                    </text>
                  )}
                  {clickable && w > 10 && (
                    // Left edge, away from the right-aligned duration label.
                    <circle
                      className="bar-artifact-dot"
                      cx={x(start) + 6}
                      cy={i * ROW_H + ROW_H / 2}
                      r={2.5}
                    />
                  )}
                </g>
              );
            })}
          </svg>
        </div>
      </div>
      {selected && (
        <ArtifactViewer jobId={jobId} path={selected} onClose={() => setSelected(null)} />
      )}
    </div>
  );
}

const ROW_H = 18;
const MIN_PX_PER_SEC = 2;
const MAX_PX_PER_SEC = 200;
const DEFAULT_PX_PER_SEC = 10;

/** Tick spacing that keeps 4–8 gridlines regardless of total runtime. */
function ticks(spanMs: number): number[] {
  const steps = [1, 2, 5, 10, 30, 60, 120, 300, 600, 1800, 3600].map((s) => s * 1000);
  const step = steps.find((s) => spanMs / s <= 8) ?? steps[steps.length - 1];
  const out: number[] = [];
  for (let ms = step; ms < spanMs; ms += step) out.push(ms);
  return out;
}

function formatOffset(ms: number): string {
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${s % 60 ? ` ${s % 60}s` : ""}`;
}
