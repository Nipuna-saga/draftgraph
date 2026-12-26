import { useEffect, useRef, useState } from "react";
import { jobSocketUrl, type JobUpdate, type Task } from "./api";

export type JobSocketState = {
  connected: boolean;
  jobStatus: string | null;
  tasks: Task[] | null;
  liveCostUsd: number | null;
  liveInputTokens: number | null;
  liveOutputTokens: number | null;
  /** Increments on every "done" message — callers use this to trigger one
   * final REST refetch (article, cost, stage list) once the run settles. */
  doneCount: number;
};

/**
 * Live job updates over WebSocket, replacing polling: the checkpoint hook on
 * the backend pushes after every task, so the page updates the moment
 * something happens instead of waiting up to one poll interval — and stays
 * current even while the tab is in the background, where browsers throttle
 * timers but not open sockets.
 *
 * `active` gates the connection so a finished job's page doesn't hold one
 * open forever. Reconnects with backoff on drop; the caller's own initial
 * REST fetch (useAsync elsewhere on the page) covers the gap before the first
 * message and stays authoritative if the socket never connects at all — this
 * hook only ever adds information, never removes it.
 */
export function useJobSocket(jobId: string, active: boolean): JobSocketState {
  const [state, setState] = useState<JobSocketState>({
    connected: false,
    jobStatus: null,
    tasks: null,
    liveCostUsd: null,
    liveInputTokens: null,
    liveOutputTokens: null,
    doneCount: 0,
  });
  const retryDelay = useRef(1000);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;

    const connect = () => {
      if (cancelled) return;
      ws = new WebSocket(jobSocketUrl(jobId));

      ws.onopen = () => {
        retryDelay.current = 1000;
        setState((s) => ({ ...s, connected: true }));
      };

      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data) as JobUpdate;
        if (msg.type === "checkpoint") {
          setState((s) => ({
            ...s,
            jobStatus: msg.job_status,
            tasks: msg.tasks,
            liveCostUsd: msg.live_cost_usd,
            liveInputTokens: msg.live_input_tokens,
            liveOutputTokens: msg.live_output_tokens,
          }));
        } else if (msg.type === "done") {
          setState((s) => ({ ...s, doneCount: s.doneCount + 1 }));
        }
      };

      ws.onclose = () => {
        setState((s) => ({ ...s, connected: false }));
        if (cancelled) return;
        retryTimer = setTimeout(connect, retryDelay.current);
        retryDelay.current = Math.min(retryDelay.current * 2, 15000);
      };

      ws.onerror = () => ws?.close();
    };

    connect();

    return () => {
      cancelled = true;
      if (retryTimer) clearTimeout(retryTimer);
      ws?.close();
    };
  }, [jobId, active]);

  return state;
}
