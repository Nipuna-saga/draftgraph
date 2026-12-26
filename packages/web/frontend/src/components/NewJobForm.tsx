import { useState } from "react";
import { api } from "../api";
import { Collapsible } from "./Collapsible";
import { Spinner } from "./Spinner";
import { useAsync } from "../useAsync";

const WRITING_STRATEGIES: { value: "single" | "round_robin" | "competitive"; label: string; explain: string }[] = [
  {
    value: "single",
    label: "Single writer",
    explain: "One writer drafts each section, with a fallback model only if it fails. Fastest and cheapest.",
  },
  {
    value: "round_robin",
    label: "Round robin",
    explain: "Sections are distributed across several writer models in turn — different sections get different writers' styles, rather than one writer doing all of them.",
  },
  {
    value: "competitive",
    label: "Competitive",
    explain: "Every listed writer drafts every section independently, then a judge picks (or merges) the best version. Most thorough and most expensive — multiple full drafts per section.",
  },
];

const VOTING_STRATEGIES: { value: "average" | "unanimous" | "majority"; label: string; explain: string }[] = [
  {
    value: "average",
    label: "Average",
    explain: "A section passes if its supervisors' average score meets the approval threshold.",
  },
  {
    value: "unanimous",
    label: "Unanimous",
    explain: "A section only passes if every supervisor individually approves it — strictest option, more revision rounds.",
  },
  {
    value: "majority",
    label: "Majority",
    explain: "A section passes if more than half of the supervisors approve it, regardless of the others' scores.",
  },
];

// Style suggestions come from the API (GET /api/styles — the backend's
// STYLE_PRESETS, shared with Slack's /write form). They're suggestions, not a
// constraint: "Custom…" below opens a plain text field for anything else.
// The default shows until they load.
const DEFAULT_STYLES = [{ label: "Informative", value: "informative" }];
const CUSTOM_STYLE = "__custom__";

/** Create-job form mirroring the CLI's `run` options. On success the caller
 * navigates to the job detail, where the query gate appears once it parks. */
export function NewJobForm({
  onCreated,
  onCancel,
}: {
  onCreated: (jobId: string) => void;
  onCancel: () => void;
}) {
  const [topic, setTopic] = useState("");
  const [wordCount, setWordCount] = useState(1200);
  const [style, setStyle] = useState("informative");
  const [customStyle, setCustomStyle] = useState("");
  const [mainImage, setMainImage] = useState(false);
  const [contentImages, setContentImages] = useState(0);
  const [imageStyle, setImageStyle] = useState("photorealistic");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [suggestions, setSuggestions] = useState<string[] | null>(null);
  // Which button is in flight — Suggest and Brew share the endpoint (just a
  // different hint) but need independent labels/spinners since either can
  // be clicked at any time.
  const [suggesting, setSuggesting] = useState<"fresh" | "brew" | null>(null);
  const [suggestError, setSuggestError] = useState<string | null>(null);
  // "" means "use the deployment's config default" for all three — never
  // defaults to a specific strategy here, so an admin's config change is
  // still what most articles get unless someone deliberately overrides it.
  const [writingStrategy, setWritingStrategy] = useState<"" | "single" | "round_robin" | "competitive">("");
  const [votingStrategy, setVotingStrategy] = useState<"" | "average" | "unanimous" | "majority">("");
  const [supervisorThreshold, setSupervisorThreshold] = useState("");

  const wantsImages = mainImage || contentImages > 0;
  const isCustomStyle = style === CUSTOM_STYLE;
  const resolvedStyle = isCustomStyle ? customStyle.trim() : style;

  // null data means either "still loading" or "no completed articles yet" —
  // both render as no estimate, so the distinction doesn't matter here.
  const { data: estimate } = useAsync(() => api.getJobCostEstimate(wordCount), [wordCount]);
  const { data: styles } = useAsync(() => api.getStyles(), []);

  const suggestTopics = async () => {
    setSuggesting("fresh");
    setSuggestError(null);
    try {
      const { topics } = await api.suggestTopics({ count: 5 });
      setSuggestions(topics);
    } catch (err) {
      setSuggestError(err instanceof Error ? err.message : String(err));
    } finally {
      setSuggesting(null);
    }
  };

  const brewTopic = async () => {
    setSuggesting("brew");
    setSuggestError(null);
    try {
      const { topics } = await api.suggestTopics({
        count: 5,
        hint: `Rewrite/refine this draft topic into more compelling, specific alternatives, staying recognizably close to the original idea rather than replacing it: "${topic.trim()}"`,
      });
      setSuggestions(topics);
    } catch (err) {
      setSuggestError(err instanceof Error ? err.message : String(err));
    } finally {
      setSuggesting(null);
    }
  };

  const submit = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const job = await api.createJob({
        topic: topic.trim(),
        word_count: wordCount,
        style: resolvedStyle,
        main_image: mainImage,
        content_images: contentImages,
        image_style: imageStyle,
        writing_strategy: writingStrategy || undefined,
        voting_strategy: votingStrategy || undefined,
        supervisor_approval_threshold:
          supervisorThreshold.trim() === "" ? undefined : Number(supervisorThreshold),
      });
      onCreated(job.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSubmitting(false);
    }
  };

  return (
    <div className="new-job">
      <button className="link" onClick={onCancel}>
        ← All jobs
      </button>
      <h2>New article</h2>

      <section className="form-section">
        <h3>Topic</h3>
        <label className="field">
          Topic
          <input
            autoFocus
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            placeholder="e.g. How heat pumps actually work"
          />
        </label>

        <div className="topic-suggestions">
          <div className="topic-suggestion-actions">
            <button
              type="button"
              className="secondary small"
              disabled={suggesting !== null}
              onClick={suggestTopics}
            >
              {suggesting === "fresh" && <Spinner />}
              {suggesting === "fresh" ? "Thinking of ideas…" : "✨ Suggest a topic"}
            </button>
            <button
              type="button"
              className="secondary small"
              disabled={suggesting !== null || topic.trim().length < 3}
              title={
                topic.trim().length < 3
                  ? "Type a draft topic first"
                  : "Refine what you've already typed"
              }
              onClick={brewTopic}
            >
              {suggesting === "brew" && <Spinner />}
              {suggesting === "brew" ? "Brewing…" : "🍵 Brew my topic"}
            </button>
          </div>
          {suggestError && <p className="error">{suggestError}</p>}
          {suggestions && (
            <ul className="topic-suggestion-list">
              {suggestions.map((s) => (
                <li key={s}>
                  <button type="button" className="secondary small" onClick={() => setTopic(s)}>
                    {s}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </section>

      <section className="form-section">
        <h3>Format</h3>
        <div className="field-row">
          <label className="field">
            Word count
            <input
              type="number"
              min={100}
              max={10000}
              step={100}
              value={wordCount}
              onChange={(e) => setWordCount(Number(e.target.value))}
            />
          </label>
          <label className="field">
            Style
            <select value={style} onChange={(e) => setStyle(e.target.value)}>
              {(styles ?? DEFAULT_STYLES).map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
              <option value={CUSTOM_STYLE}>Custom…</option>
            </select>
          </label>
        </div>

        {isCustomStyle && (
          <label className="field">
            Custom style
            <input
              value={customStyle}
              onChange={(e) => setCustomStyle(e.target.value)}
              placeholder="e.g. pirate captain's log, grandma's bedtime story, 1920s newsreel"
              maxLength={100}
            />
          </label>
        )}
      </section>

      <section className="form-section">
        <h3>Images</h3>
        <div className="field-row">
          <label className="field checkbox">
            <input
              type="checkbox"
              checked={mainImage}
              onChange={(e) => setMainImage(e.target.checked)}
            />
            Main image
          </label>
          <label className="field">
            Content images
            <input
              type="number"
              min={0}
              max={10}
              value={contentImages}
              onChange={(e) => setContentImages(Number(e.target.value))}
            />
          </label>
          {wantsImages && (
            <label className="field">
              Image style
              <select value={imageStyle} onChange={(e) => setImageStyle(e.target.value)}>
                <option value="photorealistic">photorealistic</option>
                <option value="illustration">illustration</option>
                <option value="minimalist">minimalist</option>
                <option value="3d render">3d render</option>
              </select>
            </label>
          )}
        </div>
      </section>

      <section className="form-section">
        <Collapsible title="Advanced settings" defaultOpen={false}>
          <p className="muted small-note">
            Leave any of these as "Default" to use the deployment's configured behavior — only
            set one if you specifically want this article to work differently.
          </p>

          <label className="field">
            Writing strategy
            <select
              value={writingStrategy}
              onChange={(e) => setWritingStrategy(e.target.value as typeof writingStrategy)}
            >
              <option value="">Default</option>
              {WRITING_STRATEGIES.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
          </label>
          {writingStrategy !== "" && (
            <p className="muted small-note">
              {WRITING_STRATEGIES.find((s) => s.value === writingStrategy)?.explain}
            </p>
          )}

          <div className="field-row">
            <label className="field">
              Voting strategy
              <select
                value={votingStrategy}
                onChange={(e) => setVotingStrategy(e.target.value as typeof votingStrategy)}
              >
                <option value="">Default</option>
                {VOTING_STRATEGIES.map((s) => (
                  <option key={s.value} value={s.value}>
                    {s.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              Approval threshold
              <input
                type="number"
                min={0}
                max={10}
                step={0.5}
                placeholder="Default"
                value={supervisorThreshold}
                onChange={(e) => setSupervisorThreshold(e.target.value)}
              />
            </label>
          </div>
          {votingStrategy !== "" && (
            <p className="muted small-note">
              {VOTING_STRATEGIES.find((s) => s.value === votingStrategy)?.explain}
            </p>
          )}
          <p className="muted small-note">
            Approval threshold is the score out of 10 a section needs from supervisors to pass
            review without a revision round.
          </p>
        </Collapsible>
      </section>

      <section className="form-section form-section-submit">
        {estimate && (
          <p className="muted cost-estimate">
            Est. ~${estimate.avg_cost_usd.toFixed(2)}, ~
            {Math.round(estimate.avg_input_tokens + estimate.avg_output_tokens).toLocaleString()}{" "}
            tokens ({estimate.matched_by_word_count ? "avg of" : "avg of all"}{" "}
            {estimate.sample_size}{" "}
            {estimate.matched_by_word_count ? "similar past article" : "past article"}
            {estimate.sample_size === 1 ? "" : "s"}
            {estimate.matched_by_word_count ? "" : ", none matched this word count closely"})
          </p>
        )}

        {error && <p className="error">{error}</p>}

        <div className="gate-actions">
          <button
            disabled={submitting || topic.trim().length < 3 || resolvedStyle.length === 0}
            onClick={submit}
          >
            {submitting && <Spinner />}
            {submitting ? "Starting…" : "Start writing"}
          </button>
        </div>
        <p className="muted">
          The pipeline pauses for your review before research, before writing, and (if images are
          on) before generation.
        </p>
      </section>
    </div>
  );
}
