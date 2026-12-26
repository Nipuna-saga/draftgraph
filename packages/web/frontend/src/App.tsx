import { useEffect, useState } from "react";
import { api } from "./api";
import { AdminUsers } from "./components/AdminUsers";
import { JobDetail } from "./components/JobDetail";
import { JobList } from "./components/JobList";
import { LoginForm } from "./components/LoginForm";
import { ModelSettings } from "./components/ModelSettings";
import { NewJobForm } from "./components/NewJobForm";
import { StatsBar } from "./components/StatsBar";
import { Workers } from "./components/Workers";
import { useAsync } from "./useAsync";

type View =
  | { name: "list" }
  | { name: "new" }
  | { name: "job"; id: string }
  | { name: "admin" }
  | { name: "model-settings" }
  | { name: "workers" };

/** Each view has a URL, so a job can be linked to directly — from a Slack
 * message or a publish PR — and back/forward work. The web server must serve
 * index.html for every path, so any of these loads the app. */
function pathFor(view: View): string {
  if (view.name === "job") return `/jobs/${encodeURIComponent(view.id)}`;
  return view.name === "list" ? "/" : `/${view.name}`;
}

function viewFromPath(path: string): View {
  const job = path.match(/^\/jobs\/([^/]+)\/?$/);
  if (job) return { name: "job", id: decodeURIComponent(job[1]) };
  const name = path.replace(/^\/|\/$/g, "");
  if (name === "new" || name === "admin" || name === "model-settings" || name === "workers") {
    return { name };
  }
  return { name: "list" };
}

export function App() {
  // Read once at load, so a deep link survives the login form too.
  const [view, setViewState] = useState<View>(() => viewFromPath(window.location.pathname));
  const setView = (next: View) => {
    const path = pathFor(next);
    if (path !== window.location.pathname) window.history.pushState(null, "", path);
    setViewState(next);
  };
  useEffect(() => {
    const onPopState = () => setViewState(viewFromPath(window.location.pathname));
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);
  // api.me() rejecting (401, or any other error) means "not logged in" —
  // there's nothing useful to distinguish here, the login form is the right
  // response either way.
  const me = useAsync(() => api.me(), []);

  const logout = async () => {
    await api.logout();
    setView({ name: "list" });
    me.reload();
  };

  if (me.loading) return null;
  if (!me.data) return <LoginForm onLoggedIn={() => me.reload()} />;

  return (
    <div className="app">
      <header>
        <h1>draftgraph</h1>
        <div className="header-actions">
          {view.name === "list" && (
            <button className="primary" onClick={() => setView({ name: "new" })}>
              New article
            </button>
          )}
          {me.data.role === "admin" && view.name !== "admin" && (
            <button className="secondary" onClick={() => setView({ name: "admin" })}>
              Manage users
            </button>
          )}
          {me.data.role === "admin" && view.name !== "model-settings" && (
            <button className="secondary" onClick={() => setView({ name: "model-settings" })}>
              Model settings
            </button>
          )}
          {me.data.role === "admin" && view.name !== "workers" && (
            <button className="secondary" onClick={() => setView({ name: "workers" })}>
              Workers
            </button>
          )}
          <span className="muted">{me.data.email}</span>
          <button className="link" onClick={logout}>
            Log out
          </button>
        </div>
      </header>
      {view.name !== "admin" && view.name !== "model-settings" && view.name !== "workers" && (
        <StatsBar />
      )}
      <main>
        {view.name === "new" && (
          <NewJobForm
            onCreated={(id) => setView({ name: "job", id })}
            onCancel={() => setView({ name: "list" })}
          />
        )}
        {view.name === "job" && (
          <JobDetail
            jobId={view.id}
            isAdmin={me.data.role === "admin"}
            onBack={() => setView({ name: "list" })}
          />
        )}
        {view.name === "list" && <JobList onSelect={(id) => setView({ name: "job", id })} />}
        {view.name === "admin" && <AdminUsers onBack={() => setView({ name: "list" })} />}
        {view.name === "model-settings" && (
          <ModelSettings onBack={() => setView({ name: "list" })} />
        )}
        {view.name === "workers" && <Workers onBack={() => setView({ name: "list" })} />}
      </main>
    </div>
  );
}
