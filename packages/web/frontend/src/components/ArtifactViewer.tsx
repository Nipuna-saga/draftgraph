import ReactMarkdown from "react-markdown";
import { api } from "../api";
import { useAsync } from "../useAsync";

/** Inline viewer for one stage's output file — fetched on demand rather than
 * eagerly for every stage, since most of the time nobody looks at most of
 * them. .md renders as markdown; everything else (mostly .json) shows as
 * preformatted text. */
export function ArtifactViewer({
  jobId,
  path,
  onClose,
}: {
  jobId: string;
  path: string;
  onClose: () => void;
}) {
  const artifact = useAsync(() => api.getArtifact(jobId, path), [jobId, path]);
  const isMarkdown = path.endsWith(".md");

  return (
    <div className="artifact-viewer">
      <div className="artifact-header">
        <code>{path}</code>
        <button className="link" onClick={onClose}>
          close
        </button>
      </div>
      {artifact.loading && <p className="muted">Loading…</p>}
      {artifact.error && <p className="error">{artifact.error}</p>}
      {artifact.data &&
        (isMarkdown ? (
          <div className="artifact-markdown">
            <ReactMarkdown>{artifact.data.content}</ReactMarkdown>
          </div>
        ) : (
          <pre className="artifact-raw">{artifact.data.content}</pre>
        ))}
    </div>
  );
}
