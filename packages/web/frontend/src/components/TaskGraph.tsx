import type { Task } from "../api";

// Task types that pause the graph for a human decision — the pipeline's
// TaskType enum names these query_gate/angle_gate/image_gate. Marked
// distinctly (pill shape, 👤 icon) so it's visually obvious which nodes are
// "waiting on you" versus doing agent work, without having to read every id.
const GATE_TYPES = new Set(["query_gate", "angle_gate", "image_gate"]);

// These three no-op immediately when the job didn't ask for images (see
// _images_requested in the pipeline's handlers.py) — they still run and
// report "completed", indistinguishable from real work unless marked.
const IMAGE_TYPES = new Set(["plan_images", "image_gate", "generate_images"]);

// Plain-English name per TaskType — the raw ids (propose_angles, angle_gate:r2,
// research:researcher_1) are the scheduler's internal identifiers, not
// something a reader should have to decode. The raw id is still available in
// a title/tooltip for anyone who wants it.
const TYPE_LABELS: Record<string, string> = {
  plan_queries: "Plan Queries",
  query_gate: "Query Review",
  search: "Search",
  research: "Research",
  merge_research: "Merge Research",
  propose_angles: "Propose Angles",
  angle_gate: "Angle Review",
  build_plan: "Build Plan",
  write_sections: "Write Sections",
  seo: "SEO Analysis",
  review_round: "Review",
  revise_sections: "Revise",
  harmonize: "Harmonize Tone",
  plan_images: "Plan Images",
  image_gate: "Image Review",
  generate_images: "Generate Images",
  export: "Export",
};

/** "research:researcher_2" -> {round: undefined, suffix: "researcher_2"};
 * "angle_gate:r2" -> {round: 2, suffix: undefined}; "export" -> {}. The `:rN`
 * convention marks a regenerate/revision round; anything else after `:` is a
 * role or index (research workers, review rounds keep their own numbering
 * inside the id, e.g. "review:r1" — treated as a round like the others). */
function parseSuffix(id: string): { round?: number; role?: string } {
  const i = id.indexOf(":");
  if (i === -1) return {};
  const suffix = id.slice(i + 1);
  const roundMatch = /^r(\d+)$/.exec(suffix);
  return roundMatch ? { round: Number(roundMatch[1]) } : { role: suffix };
}

function friendlyLabel(task: Task): string {
  const base = TYPE_LABELS[task.type] ?? task.type;
  const { round, role } = parseSuffix(task.id);
  if (role) return `${base}: ${role}`;
  if (round && round > 1) return `${base} (round ${round})`;
  return base;
}

/**
 * The scheduler's task graph, drawn as the DAG it actually is.
 *
 * Layout is longest-path layering: a task's row is one below its deepest
 * dependency, so the pipeline reads top-to-bottom and fan-outs (researchers,
 * seo alongside write_sections) sit side by side. Hand-rolled SVG rather than a
 * graph library — the graph is ~20 nodes and the layout is fully determined by
 * depends_on, so a dependency would be all cost and no control.
 */
export function TaskGraph({
  tasks,
  imagesRequested = true,
}: {
  tasks: Task[];
  /** Whether this job asked for a main/content image. When false, the three
   * image tasks no-op immediately — rendered distinctly rather than looking
   * like completed work. Defaults true so callers that don't know (or don't
   * care) see the graph exactly as before. */
  imagesRequested?: boolean;
}) {
  const layout = computeLayout(tasks, imagesRequested);
  const hasGate = tasks.some((t) => GATE_TYPES.has(t.type));
  const hasSkipped = !imagesRequested && tasks.some((t) => IMAGE_TYPES.has(t.type));

  return (
    <div>
      <div className="graph-scroll">
        <svg
          width={layout.width}
          height={layout.height}
          viewBox={`0 0 ${layout.width} ${layout.height}`}
          role="img"
          aria-label="Task dependency graph"
        >
          {layout.edges.map((e) => (
            <path
              key={`${e.from}->${e.to}`}
              className={`edge ${e.done ? "edge-done" : ""}`}
              d={e.path}
            />
          ))}
          {layout.nodes.map((n) => {
            const isGate = GATE_TYPES.has(n.task.type);
            const isSkipped = !imagesRequested && IMAGE_TYPES.has(n.task.type);
            return (
              <g
                key={n.task.id}
                className={`node node-${n.task.status} ${isGate ? "node-gate" : ""} ${isSkipped ? "node-skipped" : ""}`}
              >
                <rect
                  x={n.x}
                  y={n.y}
                  width={n.w}
                  height={NODE_H}
                  rx={isGate ? NODE_H / 2 : 7}
                />
                <text x={n.x + n.w / 2} y={n.y + NODE_H / 2 + 1}>
                  {isGate && !isSkipped ? "👤 " : ""}
                  {n.label}
                </text>
                <title>
                  {n.task.id}
                  {isSkipped ? " — no images requested, no-ops immediately" : ""}
                  {n.task.emitted_by ? ` — emitted by ${n.task.emitted_by}` : ""}
                  {n.task.error ? ` — ${n.task.error}` : ""}
                </title>
              </g>
            );
          })}
        </svg>
      </div>
      {(hasGate || hasSkipped) && (
        <p className="graph-legend">
          {hasGate && (
            <span>
              <span className="legend-dot legend-gate" /> 👤 human gate
            </span>
          )}
          {hasSkipped && (
            <span>
              <span className="legend-dot legend-skipped" /> skipped — no images requested
            </span>
          )}
        </p>
      )}
    </div>
  );
}

const NODE_H = 30;
const ROW_GAP = 34;
const COL_GAP = 18;
const PAD = 12;

type Node = { task: Task; label: string; x: number; y: number; w: number };
type Edge = { from: string; to: string; path: string; done: boolean };

function computeLayout(tasks: Task[], imagesRequested: boolean) {
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const labels = new Map(
    tasks.map((t) => [
      t.id,
      friendlyLabel(t) + (!imagesRequested && IMAGE_TYPES.has(t.type) ? " (skipped)" : ""),
    ]),
  );

  // Longest-path layer per task, memoized; cycles can't occur (the scheduler
  // validates the graph), but unknown deps are treated as layer -1.
  const layers = new Map<string, number>();
  const layerOf = (id: string): number => {
    const cached = layers.get(id);
    if (cached !== undefined) return cached;
    const t = byId.get(id);
    if (!t) return -1;
    layers.set(id, 0); // guard against pathological input
    const layer =
      t.depends_on.length === 0 ? 0 : Math.max(...t.depends_on.map(layerOf)) + 1;
    layers.set(id, layer);
    return layer;
  };
  tasks.forEach((t) => layerOf(t.id));

  const rows: Task[][] = [];
  for (const t of tasks) {
    const l = layerOf(t.id);
    (rows[l] ??= []).push(t);
  }

  const widthOf = (t: Task) => {
    const label = labels.get(t.id) ?? t.id;
    return Math.max(96, label.length * 7.4 + 26 + (GATE_TYPES.has(t.type) ? 20 : 0));
  };
  const rowWidth = (row: Task[]) =>
    row.reduce((sum, t) => sum + widthOf(t), 0) + COL_GAP * (row.length - 1);
  const maxRow = Math.max(...rows.map(rowWidth));
  const width = maxRow + PAD * 2;

  const nodes = new Map<string, Node>();
  rows.forEach((row, layer) => {
    let x = PAD + (maxRow - rowWidth(row)) / 2;
    for (const t of row) {
      const w = widthOf(t);
      nodes.set(t.id, {
        task: t,
        label: labels.get(t.id) ?? t.id,
        x,
        y: PAD + layer * (NODE_H + ROW_GAP),
        w,
      });
      x += w + COL_GAP;
    }
  });

  const edges: Edge[] = [];
  for (const t of tasks) {
    const to = nodes.get(t.id);
    if (!to) continue;
    for (const dep of t.depends_on) {
      const from = nodes.get(dep);
      if (!from) continue;
      const x1 = from.x + from.w / 2;
      const y1 = from.y + NODE_H;
      const x2 = to.x + to.w / 2;
      const y2 = to.y;
      const bend = Math.max(14, (y2 - y1) / 2);
      edges.push({
        from: dep,
        to: t.id,
        path: `M ${x1} ${y1} C ${x1} ${y1 + bend}, ${x2} ${y2 - bend}, ${x2} ${y2}`,
        done: from.task.status === "completed",
      });
    }
  }

  return {
    width,
    height: PAD * 2 + rows.length * NODE_H + (rows.length - 1) * ROW_GAP,
    nodes: [...nodes.values()],
    edges,
  };
}
