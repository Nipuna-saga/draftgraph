import { useState } from "react";
import { api } from "../api";
import { Spinner } from "./Spinner";
import { useAsync } from "../useAsync";

/** Admin-only: the only place accounts get created, since there's no
 * self-serve signup. Only ever mounted from App's admin nav entry, which is
 * itself gated on the logged-in user's role — no gating logic duplicated
 * here. */
export function AdminUsers({ onBack }: { onBack: () => void }) {
  const users = useAsync(() => api.listUsers(), []);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<"admin" | "user">("user");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await api.createUser({ email: email.trim(), password, role });
      setEmail("");
      setPassword("");
      setRole("user");
      users.reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="admin-users">
      <button className="link" onClick={onBack}>
        ← All jobs
      </button>
      <h2>Manage users</h2>

      <form className="new-user-form" onSubmit={submit}>
        <label className="field">
          Email
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="off"
          />
        </label>
        <label className="field">
          Password
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="new-password"
            minLength={8}
          />
        </label>
        <label className="field">
          Role
          <select value={role} onChange={(e) => setRole(e.target.value as "admin" | "user")}>
            <option value="user">User</option>
            <option value="admin">Admin</option>
          </select>
        </label>
        {error && <p className="error">{error}</p>}
        <button type="submit" disabled={submitting || !email.trim() || password.length < 8}>
          {submitting && <Spinner />}
          {submitting ? "Creating…" : "Create user"}
        </button>
      </form>

      {users.loading && <p className="muted">Loading…</p>}
      {users.error && <p className="error">{users.error}</p>}
      {users.data && (
        <table>
          <thead>
            <tr>
              <th>Email</th>
              <th>Role</th>
              <th>Created</th>
            </tr>
          </thead>
          <tbody>
            {users.data.map((u) => (
              <tr key={u.id}>
                <td>{u.email}</td>
                <td>
                  <span className={`badge status-${u.role === "admin" ? "completed" : "running"}`}>
                    {u.role}
                  </span>
                </td>
                <td className="muted">{new Date(u.created_at).toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
