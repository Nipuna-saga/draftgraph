import { useState } from "react";
import { api, type Gate, type GateAnswer } from "../api";
import { Spinner } from "./Spinner";

/**
 * The decision screen for a parked job: one rendering per gate kind.
 * Submitting records the answer and triggers the background resume; the parent
 * polls, so the panel disappears once the pipeline consumes the answer.
 */
export function GatePanel({
  jobId,
  gate,
  onAnswered,
}: {
  jobId: string;
  gate: Gate;
  onAnswered: () => void;
}) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (answer: GateAnswer) => {
    setSubmitting(true);
    setError(null);
    try {
      await api.answerGate(jobId, answer);
      onAnswered();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="gate">
      <h3>Waiting on you</h3>
      {gate.kind === "query" && (
        <QueryGate queries={gate.payload.queries ?? []} submitting={submitting} onSubmit={submit} />
      )}
      {gate.kind === "angle" && (
        <AngleGate angles={gate.payload.angles ?? []} submitting={submitting} onSubmit={submit} />
      )}
      {gate.kind === "image" && (
        <ImageGate prompts={gate.payload.prompts ?? []} submitting={submitting} onSubmit={submit} />
      )}
      {error && <p className="error">{error}</p>}
    </section>
  );
}

function QueryGate({
  queries,
  submitting,
  onSubmit,
}: {
  queries: string[];
  submitting: boolean;
  onSubmit: (a: GateAnswer) => void;
}) {
  // One query per line — the closest browser equivalent of the CLI's editor.
  const [text, setText] = useState(queries.join("\n"));
  const parsed = text
    .split("\n")
    .map((q) => q.trim())
    .filter(Boolean);

  return (
    <div>
      <p>Review the search queries. Edit, add, or remove lines before research begins.</p>
      <textarea
        rows={Math.max(4, parsed.length + 1)}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      <div className="gate-actions">
        <button
          disabled={submitting || parsed.length === 0}
          onClick={() => onSubmit({ queries: parsed })}
        >
          {submitting && <Spinner />}
          Run research with {parsed.length} {parsed.length === 1 ? "query" : "queries"}
        </button>
      </div>
    </div>
  );
}

function AngleGate({
  angles,
  submitting,
  onSubmit,
}: {
  angles: NonNullable<Gate["payload"]["angles"]>;
  submitting: boolean;
  onSubmit: (a: GateAnswer) => void;
}) {
  const [chosen, setChosen] = useState<number | null>(null);
  const [showHint, setShowHint] = useState(false);
  const [hint, setHint] = useState("");

  return (
    <div>
      <p>Pick the angle the article should take, or ask for a different set.</p>
      <ul className="angle-list">
        {angles.map((a) => (
          <li key={a.id}>
            <label className={chosen === a.id ? "angle chosen" : "angle"}>
              <input
                type="radio"
                name="angle"
                checked={chosen === a.id}
                onChange={() => setChosen(a.id)}
              />
              <span>
                <strong>{a.title}</strong>
                <span className="muted"> — {a.description}</span>
                <span className="meta">
                  Audience: {a.target_audience} · Tone: {a.tone}
                </span>
              </span>
            </label>
          </li>
        ))}
      </ul>
      <div className="gate-actions">
        <button
          disabled={submitting || chosen === null}
          onClick={() => chosen !== null && onSubmit({ angle_id: chosen })}
        >
          {submitting && <Spinner />}
          Build the plan on this angle
        </button>
        <button
          className="secondary"
          disabled={submitting}
          onClick={() => setShowHint((s) => !s)}
        >
          None of these — try again
        </button>
      </div>
      {showHint && (
        <div className="hint-box">
          <label className="field">
            What should the new angles focus on instead? (optional)
            <input
              value={hint}
              onChange={(e) => setHint(e.target.value)}
              placeholder="e.g. focus on cost of living, not AI"
              maxLength={500}
            />
          </label>
          <div className="gate-actions">
            <button
              disabled={submitting}
              onClick={() =>
                onSubmit({ action: "regenerate", hint: hint.trim() || undefined })
              }
            >
              {submitting && <Spinner />}
              Get different angles
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function ImageGate({
  prompts,
  submitting,
  onSubmit,
}: {
  prompts: NonNullable<Gate["payload"]["prompts"]>;
  submitting: boolean;
  onSubmit: (a: GateAnswer) => void;
}) {
  const [edited, setEdited] = useState(prompts);

  const setPrompt = (id: string, prompt: string) =>
    setEdited((ps) => ps.map((p) => (p.id === id ? { ...p, prompt } : p)));

  return (
    <div>
      <p>Review the image prompts. Edit freely, then approve — or skip images entirely.</p>
      <ul className="prompt-list">
        {edited.map((p) => (
          <li key={p.id}>
            <div className="meta">
              <strong>{p.title}</strong>
              <span className="muted">
                {" "}
                · {p.id} · {p.aspect_ratio} · {p.placement}
              </span>
            </div>
            <textarea
              rows={3}
              value={p.prompt}
              onChange={(e) => setPrompt(p.id, e.target.value)}
            />
          </li>
        ))}
      </ul>
      <div className="gate-actions">
        <button
          disabled={submitting}
          onClick={() => onSubmit({ action: "approve", prompts: edited })}
        >
          {submitting && <Spinner />}
          Generate {edited.length} {edited.length === 1 ? "image" : "images"}
        </button>
        <button
          className="secondary"
          disabled={submitting}
          onClick={() => onSubmit({ action: "regenerate" })}
        >
          Ask for different ideas
        </button>
        <button
          className="secondary"
          disabled={submitting}
          onClick={() => onSubmit({ action: "skip" })}
        >
          Skip images
        </button>
      </div>
    </div>
  );
}
