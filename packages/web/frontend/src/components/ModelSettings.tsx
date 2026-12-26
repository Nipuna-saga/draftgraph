import { useState } from "react";
import { api, type ModelProfile, type ModelSetting, type ModelUsageHistory, type OpenRouterModel } from "../api";
import { useConfirm } from "./ConfirmDialog";
import { Spinner } from "./Spinner";
import { useAsync } from "../useAsync";

// deepseek/qwen were dropped as native providers — route those through
// OpenRouter instead (see the pipeline's ModelRouter/_create_provider).
const NATIVE_PROVIDERS = ["anthropic", "openai", "google"] as const;

function formatPrice(pricePerToken: number): string {
  return (pricePerToken * 1_000_000).toFixed(2);
}

/** Estimated $/call for one catalog entry, using this role's historical
 * average input/output tokens — an approximation (OpenRouter's reference
 * pricing, not necessarily what a native call actually costs), not exact
 * billing. Undefined when there's no history yet, so callers can hide the
 * estimate rather than show a misleading $0.00. */
function estimateCost(
  usage: ModelUsageHistory | null | undefined,
  entry: OpenRouterModel,
): number | undefined {
  if (!usage || usage.sample_calls === 0) return undefined;
  return usage.avg_input_tokens * entry.prompt_price + usage.avg_output_tokens * entry.completion_price;
}

/** Best-effort catalog match for the currently assigned model, so the main
 * table can show its cost without requiring the "Compare models" panel to be
 * open. Exact id match for OpenRouter (that's the real model called); for a
 * native provider, a suffix match against every "{provider}/{model}" entry
 * since OpenRouter's naming isn't guaranteed to match exactly. */
function findCatalogEntry(
  openRouterModels: OpenRouterModel[],
  provider: string,
  model: string,
): OpenRouterModel | undefined {
  if (provider === "openrouter") return openRouterModels.find((m) => m.id === model);
  return openRouterModels.find((m) => m.id.endsWith(`/${model}`));
}

/** One role's own edit state — each role saves independently, not as one big
 * form, since there's no reason changing one role should block another. */
function ModelSettingRow({
  setting,
  openRouterModels,
  onSaved,
}: {
  setting: ModelSetting;
  openRouterModels: OpenRouterModel[];
  onSaved: () => void;
}) {
  const [provider, setProvider] = useState(setting.provider);
  const [model, setModel] = useState(setting.model);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [comparing, setComparing] = useState(false);
  // Price filter, $ per 1M tokens — blank means "no limit". Applied to both
  // the quick-pick dropdown and the comparison table, since browsing 300+
  // catalog entries to find something under a budget is otherwise tedious.
  const [maxInPrice, setMaxInPrice] = useState("");
  const [maxOutPrice, setMaxOutPrice] = useState("");

  const usageHistory = useAsync(() => api.getModelUsageHistory(setting.role), [setting.role]);

  const isOpenRouter = provider === "openrouter";
  const dirty = provider !== setting.provider || model !== setting.model;
  const hasOverride = setting.updated_at != null;

  // Every provider gets the same browsable, priced catalog — OpenRouter
  // tracks pricing for every major provider's models, not just its own
  // routed calls, so it's a fine reference regardless of which provider a
  // role ultimately calls through. "openrouter" itself isn't a namespace
  // prefix in the catalog (ids are namespaced by the *underlying* provider,
  // e.g. "anthropic/...", "qwen/...") — show the full catalog in that case,
  // filter by prefix only for a specific native provider.
  const maxIn = maxInPrice.trim() === "" ? null : Number(maxInPrice) / 1_000_000;
  const maxOut = maxOutPrice.trim() === "" ? null : Number(maxOutPrice) / 1_000_000;

  const unfilteredForProvider = isOpenRouter
    ? openRouterModels
    : openRouterModels.filter((m) => m.id.startsWith(`${provider}/`));

  const catalogForProvider = unfilteredForProvider
    .filter((m) => (maxIn === null || m.prompt_price <= maxIn) && (maxOut === null || m.completion_price <= maxOut))
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name));

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await api.updateModelSetting(setting.role, { provider, model });
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const reset = async () => {
    setResetting(true);
    setError(null);
    try {
      const restored = await api.resetModelSetting(setting.role);
      setProvider(restored.provider);
      setModel(restored.model);
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setResetting(false);
    }
  };

  const pickFromCatalog = (entry: OpenRouterModel) => {
    // OpenRouter's own id for openrouter-routed models; for a native
    // provider it's only a suggestion (naming isn't guaranteed to match the
    // provider's own API exactly) — pre-fills the editable field below.
    setModel(isOpenRouter ? entry.id : entry.id.split("/").slice(1).join("/"));
    setComparing(false);
  };

  // Current model's cost, for the dedicated table columns — matched against
  // the (possibly-edited, unsaved) provider/model in this row's local state,
  // so the columns update live as someone browses the comparison table.
  const currentEntry = findCatalogEntry(openRouterModels, provider, model);
  const currentEst = currentEntry ? estimateCost(usageHistory.data, currentEntry) : undefined;
  const currentTotal =
    currentEst !== undefined && usageHistory.data ? currentEst * usageHistory.data.sample_calls : undefined;

  return (
    <>
      <tr>
        <td>
          <code>{setting.role}</code>
        </td>
        <td>
          <select
            value={provider}
            onChange={(e) => {
              setProvider(e.target.value);
              // A native model string and an OpenRouter id are different
              // formats — starting from a blank field avoids saving one
              // provider's id under the other by accident.
              setModel("");
              setComparing(false);
            }}
          >
            {NATIVE_PROVIDERS.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
            <option value="openrouter">OpenRouter</option>
          </select>
        </td>
        <td>
          {isOpenRouter ? (
            <select value={model} onChange={(e) => setModel(e.target.value)}>
              <option value="">Select a model…</option>
              {model && !catalogForProvider.some((m) => m.id === model) && (
                // Keep a saved model selectable even if it later drops out
                // of the catalog fetch (rate limit, transient error, etc).
                <option value={model}>{model}</option>
              )}
              {catalogForProvider.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          ) : (
            <input
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="e.g. claude-sonnet-5"
            />
          )}
          <button
            type="button"
            className="link small-note"
            onClick={() => setComparing((c) => !c)}
          >
            {comparing ? "Hide comparison" : "Compare models"}
          </button>
          {usageHistory.data && usageHistory.data.sample_calls > 0 && (
            <p className="muted small-note">
              Based on {usageHistory.data.sample_calls} historical call
              {usageHistory.data.sample_calls === 1 ? "" : "s"} to the current model (avg{" "}
              {Math.round(usageHistory.data.avg_input_tokens)} in /{" "}
              {Math.round(usageHistory.data.avg_output_tokens)} out tokens).
            </p>
          )}
        </td>
        <td>{currentEst !== undefined ? `~$${currentEst.toFixed(4)}` : "—"}</td>
        <td>{currentTotal !== undefined ? `~$${currentTotal.toFixed(2)}` : "—"}</td>
        <td className="muted">{hasOverride ? new Date(setting.updated_at!).toLocaleString() : "default"}</td>
        <td>
          <button
            className="secondary small"
            disabled={!dirty || saving || !model.trim()}
            onClick={save}
          >
            {saving && <Spinner />}
            {saving ? "Saving…" : "Save"}
          </button>
          {hasOverride && (
            <button className="secondary small" disabled={resetting} onClick={reset}>
              {resetting && <Spinner />}
              {resetting ? "Resetting…" : "Reset to default"}
            </button>
          )}
          {error && <span className="error">{error}</span>}
        </td>
      </tr>
      {comparing && (
        <tr>
          <td colSpan={7}>
            <div className="price-filter">
              <label>
                Max $/1M in
                <input
                  type="number"
                  min={0}
                  step="0.1"
                  placeholder="no limit"
                  value={maxInPrice}
                  onChange={(e) => setMaxInPrice(e.target.value)}
                />
              </label>
              <label>
                Max $/1M out
                <input
                  type="number"
                  min={0}
                  step="0.1"
                  placeholder="no limit"
                  value={maxOutPrice}
                  onChange={(e) => setMaxOutPrice(e.target.value)}
                />
              </label>
              {(maxInPrice.trim() !== "" || maxOutPrice.trim() !== "") && (
                <>
                  <span className="muted small-note">
                    {catalogForProvider.length} of {unfilteredForProvider.length} models
                  </span>
                  <button
                    type="button"
                    className="link small-note"
                    onClick={() => {
                      setMaxInPrice("");
                      setMaxOutPrice("");
                    }}
                  >
                    Clear
                  </button>
                </>
              )}
            </div>
            {catalogForProvider.length === 0 ? (
              <p className="muted small-note">No catalog entries within that price range.</p>
            ) : (
              <table className="compare-models">
                <thead>
                  <tr>
                    <th>Model</th>
                    <th>Price/1M in</th>
                    <th>Price/1M out</th>
                    <th>Est. $/call</th>
                    <th>Est. total</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {catalogForProvider.map((m) => {
                    const est = estimateCost(usageHistory.data, m);
                    const total =
                      est !== undefined && usageHistory.data ? est * usageHistory.data.sample_calls : undefined;
                    return (
                      <tr key={m.id}>
                        <td>{m.name}</td>
                        <td>${formatPrice(m.prompt_price)}</td>
                        <td>${formatPrice(m.completion_price)}</td>
                        <td>{est !== undefined ? `~$${est.toFixed(4)}` : "—"}</td>
                        <td>{total !== undefined ? `~$${total.toFixed(2)}` : "—"}</td>
                        <td>
                          <button className="secondary small" onClick={() => pickFromCatalog(m)}>
                            Use this model
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {!isOpenRouter && (
              <p className="muted small-note">
                Suggested from OpenRouter's catalog — check it matches your provider's exact model id.
              </p>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

/** Save/apply/delete named snapshots of every role's model assignment —
 * lets an admin switch the whole deployment between combinations (e.g.
 * "cheap", "highest quality") in one action instead of editing each role
 * individually. */
function ModelProfiles({ onApplied }: { onApplied: () => void }) {
  const confirm = useConfirm();
  const profiles = useAsync(() => api.listModelProfiles(), []);
  const [name, setName] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  // Which profile is mid-action, so only that row's buttons disable/spin.
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const save = async () => {
    setSaving(true);
    setSaveError(null);
    try {
      await api.createModelProfile(name.trim());
      setName("");
      profiles.reload();
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const apply = async (profile: ModelProfile) => {
    const ok = await confirm(
      `Apply "${profile.name}"? This overwrites every role's current model assignment.`,
      { title: "Apply model profile", confirmLabel: "Apply" },
    );
    if (!ok) return;
    setBusyId(profile.id);
    setActionError(null);
    try {
      await api.applyModelProfile(profile.id);
      onApplied();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyId(null);
    }
  };

  const remove = async (profile: ModelProfile) => {
    const ok = await confirm(`Delete the saved profile "${profile.name}"?`, {
      title: "Delete profile",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    setBusyId(profile.id);
    setActionError(null);
    try {
      await api.deleteModelProfile(profile.id);
      profiles.reload();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="model-profiles">
      <h3>Profiles</h3>
      <p className="muted small-note">
        Save the current model assignments as a named combination, or apply/delete a saved one.
      </p>

      <div className="new-profile-form">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. Cheap, Highest quality"
          maxLength={100}
        />
        <button
          type="button"
          className="secondary small"
          disabled={saving || name.trim().length === 0}
          onClick={save}
        >
          {saving && <Spinner />}
          {saving ? "Saving…" : "Save current as…"}
        </button>
      </div>
      {saveError && <p className="error">{saveError}</p>}
      {actionError && <p className="error">{actionError}</p>}

      {profiles.loading && <p className="muted small-note">Loading…</p>}
      {profiles.error && <p className="error">{profiles.error}</p>}
      {profiles.data && profiles.data.length === 0 && (
        <p className="muted small-note">No saved profiles yet.</p>
      )}
      {profiles.data && profiles.data.length > 0 && (
        <ul className="profile-list">
          {profiles.data.map((p) => (
            <li key={p.id}>
              <span>
                {p.name}{" "}
                <span className="muted small-note">
                  ({Object.keys(p.assignments).length} roles, saved{" "}
                  {new Date(p.created_at).toLocaleDateString()})
                </span>
              </span>
              <span className="profile-actions">
                <button
                  type="button"
                  className="secondary small"
                  disabled={busyId !== null}
                  onClick={() => apply(p)}
                >
                  {busyId === p.id && <Spinner />}
                  Apply
                </button>
                <button
                  type="button"
                  className="secondary small danger"
                  disabled={busyId !== null}
                  onClick={() => remove(p)}
                >
                  Delete
                </button>
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Admin-only: per-role provider/model assignment, overriding config/
 * default.yaml at runtime. Only ever mounted from App's admin nav entry,
 * itself gated on the logged-in user's role. */
export function ModelSettings({ onBack }: { onBack: () => void }) {
  const settings = useAsync(() => api.listModelSettings(), []);
  const openRouterModels = useAsync(() => api.listOpenRouterModels(), []);

  return (
    <div className="model-settings">
      <button className="link" onClick={onBack}>
        ← All jobs
      </button>
      <h2>Model settings</h2>
      <p className="muted">
        Per-role provider/model assignment. Every provider's models and pricing come from
        OpenRouter's catalog — for OpenRouter itself that's the model actually called; for a
        native provider it's a reference (price, suggested id) since OpenRouter's naming isn't
        guaranteed to match the provider's own exactly. Estimates use this role's own historical
        average tokens per call.
      </p>

      <ModelProfiles onApplied={settings.reload} />

      {settings.loading && <p className="muted">Loading…</p>}
      {settings.error && <p className="error">{settings.error}</p>}
      {openRouterModels.error && (
        <p className="error">OpenRouter catalog: {openRouterModels.error}</p>
      )}
      {settings.data && (
        <table>
          <thead>
            <tr>
              <th>Role</th>
              <th>Provider</th>
              <th>Model</th>
              <th>Est. $/call</th>
              <th>Est. total</th>
              <th>Updated</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {settings.data.map((s) => (
              <ModelSettingRow
                key={s.role}
                setting={s}
                openRouterModels={openRouterModels.data ?? []}
                onSaved={settings.reload}
              />
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
