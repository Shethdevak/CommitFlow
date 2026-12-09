import { useState } from "react";
import { api } from "../api";

/** True while the typed number differs from the parent that would be written. */
export function hasPendingParent(todo) {
  return todo._parentDraft != null && todo._parentDraft !== String(todo.parent_issue_id || "");
}

/** Accepts "46294", "#46294", "Feature #46294" or a pasted issue URL. */
function parseIssueNumber(raw) {
  const value = raw.trim();
  const match =
    value.match(/\/issues\/(\d+)/) || value.match(/^(?:feature\s*)?#?\s*(\d+)$/i);
  return match ? match[1] : value;
}

export default function ParentFeatureField({ todo, redmineUrl, disabled, onChange }) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const applied = String(todo.parent_issue_id || "");
  const value = todo._parentDraft ?? applied;
  const pending = hasPendingParent(todo);
  const valid = /^[1-9]\d*$/.test(value);
  const inputId = `parent-${todo._uid}`;

  function edit(raw) {
    setError("");
    onChange({ _parentDraft: parseIssueNumber(raw) });
  }

  function reset() {
    setError("");
    onChange({ _parentDraft: undefined });
  }

  async function fetchFeature() {
    if (!valid || loading || disabled) return;
    setLoading(true);
    setError("");
    try {
      const feature = await api(
        `/api/redmine/features/${value}?project_id=${todo.project_id}`
      );
      onChange({
        parent_issue_id: feature.id,
        feature_name: feature.subject,
        planning_id: null,
        planning_name: null,
        _parentDraft: undefined,
      });
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }

  function onKeyDown(e) {
    if (e.key === "Enter") fetchFeature();
    if (e.key === "Escape") reset();
  }

  return (
    <div className="parent-field">
      <div className="parent-controls">
        <label htmlFor={inputId}>Parent feature</label>
        <span className="parent-input">
          <span aria-hidden="true">#</span>
          <input
            id={inputId}
            type="text"
            inputMode="numeric"
            autoComplete="off"
            placeholder="number"
            value={value}
            disabled={disabled || loading}
            onChange={(e) => edit(e.target.value)}
            onKeyDown={onKeyDown}
            aria-invalid={Boolean(error) || (pending && !valid)}
          />
        </span>
        <button
          type="button"
          className="btn-parent"
          onClick={fetchFeature}
          disabled={disabled || loading || !valid}
        >
          {loading ? "Fetching…" : "Fetch"}
        </button>
        {pending && (
          <button type="button" className="btn-parent ghost" onClick={reset} disabled={loading}>
            Reset
          </button>
        )}
      </div>
      <p className={`parent-status ${error ? "is-error" : ""}`} aria-live="polite">
        {error ? (
          error
        ) : pending ? (
          valid ? (
            "Click Fetch to apply this number."
          ) : (
            "Enter a Feature number."
          )
        ) : applied && redmineUrl ? (
          <a href={`${redmineUrl}/issues/${applied}`} target="_blank" rel="noreferrer">
            {todo.feature_name} ↗
          </a>
        ) : (
          todo.feature_name
        )}
      </p>
    </div>
  );
}
