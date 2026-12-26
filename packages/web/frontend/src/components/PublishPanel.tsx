import { useState } from "react";
import { api, type Publication } from "../api";
import { useConfirm } from "./ConfirmDialog";
import { Spinner } from "./Spinner";
import { useAsync } from "../useAsync";

/** Completed job → the site, in two human steps:
 * 1. "Open preview" commits the article to a branch on the site repo and
 *    opens a PR; Vercel builds a preview deployment of it.
 * 2. "Publish to site" merges that PR, which is what puts it live.
 * Both are admin-only server-side; a non-admin only ever sees the status of
 * a publication that already exists. Polls only while the preview is still
 * building — after that nothing changes without someone clicking. */
export function PublishPanel({ jobId, isAdmin }: { jobId: string; isAdmin: boolean }) {
  const confirm = useConfirm();
  const [busy, setBusy] = useState<"open" | "merge" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [opened, setOpened] = useState<Publication | null>(null);

  const [pollPreview, setPollPreview] = useState(false);
  const fetched = useAsync(
    async () => {
      const p = await api.getPublication(jobId);
      setPollPreview(p?.status === "open" && p.preview_url == null);
      return p;
    },
    [jobId],
    { pollMs: pollPreview ? 10_000 : null },
  );
  const pub = fetched.data ?? opened;

  if (fetched.loading && !pub) return null;
  if (!pub && !isAdmin) return null;

  const run = async (kind: "open" | "merge") => {
    if (kind === "merge") {
      const ok = await confirm(
        "This merges the pull request and puts the article live on the site.",
        { title: "Publish to site?", confirmLabel: "Publish" },
      );
      if (!ok) return;
    }
    setBusy(kind);
    setError(null);
    try {
      const result =
        kind === "open" ? await api.openPublication(jobId) : await api.mergePublication(jobId);
      if (kind === "open") setWarnings(result.warnings);
      setOpened(result);
      fetched.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  };

  const openButton = (label: string) => (
    <button disabled={busy !== null} onClick={() => run("open")}>
      {busy === "open" && <Spinner />}
      {busy === "open" ? "Opening pull request…" : label}
    </button>
  );

  return (
    <div className="publish-panel">
      {!pub && (
        <>
          <p className="muted">
            Opens a pull request on the site repo. Vercel builds a preview first — nothing goes
            live until you publish it.
          </p>
          <div className="gate-actions">{openButton("Open preview")}</div>
        </>
      )}

      {pub?.status === "open" && (
        <>
          <p>
            <span className="badge status-running">preview</span>{" "}
            <a href={pub.pr_url} target="_blank" rel="noreferrer">
              PR #{pub.pr_number}
            </a>
            {" · "}
            {pub.preview_url ? (
              <a href={pub.preview_url} target="_blank" rel="noreferrer">
                View preview
              </a>
            ) : (
              <span className="muted">
                <Spinner /> Vercel is building the preview…
              </span>
            )}
          </p>
          {isAdmin && (
            <div className="gate-actions">
              <button disabled={busy !== null} onClick={() => run("merge")}>
                {busy === "merge" && <Spinner />}
                {busy === "merge" ? "Publishing…" : "Publish to site"}
              </button>
              {/* Re-renders the article onto the PR's branch if it changed
                  (e.g. a publisher fix); a no-op otherwise. */}
              {openButton("Update preview")}
            </div>
          )}
        </>
      )}

      {pub?.status === "merged" && (
        <p>
          <span className="badge status-completed">live</span>{" "}
          {pub.live_url ? (
            <a href={pub.live_url} target="_blank" rel="noreferrer">
              {pub.live_url}
            </a>
          ) : (
            <a href={pub.pr_url} target="_blank" rel="noreferrer">
              PR #{pub.pr_number}
            </a>
          )}
          {pub.merged_at && (
            <span className="muted"> · published {new Date(pub.merged_at).toLocaleString()}</span>
          )}
        </p>
      )}

      {pub?.status === "closed" && (
        <>
          <p className="muted">
            <a href={pub.pr_url} target="_blank" rel="noreferrer">
              PR #{pub.pr_number}
            </a>{" "}
            was closed without publishing.
          </p>
          {isAdmin && <div className="gate-actions">{openButton("Open a new preview")}</div>}
        </>
      )}

      {warnings.length > 0 && (
        <ul className="publish-warnings muted">
          {warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      {error && <p className="error">{error}</p>}
    </div>
  );
}
