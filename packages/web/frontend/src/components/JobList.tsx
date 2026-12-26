import { useState } from "react";
import { api, type JobSummary } from "../api";
import { useAsync } from "../useAsync";

const STATUSES = [
  "",
  "created",
  "running",
  "awaiting_input",
  "paused",
  "completed",
  "failed",
];

export function JobList({ onSelect }: { onSelect: (id: string) => void }) {
  const [status, setStatus] = useState("");
  const [search, setSearch] = useState("");
  const { data, loading, error } = useAsync(
    () => api.listJobs({ status: status || undefined, search: search || undefined }),
    [status, search],
  );

  return (
    <div>
      <div className="toolbar">
        <input
          type="search"
          placeholder="Search topics…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {s === "" ? "All statuses" : s}
            </option>
          ))}
        </select>
        {data && <span className="muted">{data.length} jobs</span>}
      </div>

      {loading && <p className="muted">Loading…</p>}
      {error && <p className="error">{error}</p>}
      {data?.length === 0 && <p className="muted">No jobs match.</p>}

      <ul className="job-list">
        {data?.map((job) => (
          <JobRow key={job.id} job={job} onSelect={onSelect} />
        ))}
      </ul>
    </div>
  );
}

function JobRow({ job, onSelect }: { job: JobSummary; onSelect: (id: string) => void }) {
  return (
    <li>
      <button className="job-row" onClick={() => onSelect(job.id)}>
        <span className={`badge status-${job.status}`}>{job.status}</span>
        <span className="topic">{job.topic}</span>
        <span className="meta">
          <code>{job.short_id}</code>
          {job.word_count ? ` · ${job.word_count}w` : ""}
          {job.style ? ` · ${job.style}` : ""}
          {` · ${new Date(job.created_at).toLocaleDateString()}`}
        </span>
      </button>
    </li>
  );
}
