import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { FieldError, focusFirstInvalid, hasProblems, invalidProps, onlyProblems, type FieldProblems } from "../fieldErrors";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { HoldAction } from "../../components/HoldAction";
import { PageLoading } from "../../components/Loading";
import { PageError } from "../../components/PageError";
import { useRepoAlerts, type AlertUpdate, type Repo } from "../../lib/repos";
import { toast } from "../../lib/toasts";

const choices = [
  ["on_push", "Pushes"],
  ["on_schedule", "Scheduled runs"],
  ["on_failed", "Failures"],
  ["on_timed_out", "Timeouts"],
  ["notify_on_recovery", "First passing run after a failure"],
] as const;

export function RepoAlerts({ repo }: { repo: Repo }) {
  // Start fresh after a save, so React retains no old secret fields or action variables.
  const [reset, setReset] = useState(0);
  return <AlertForm key={reset} repo={repo} focus={reset > 0} onReset={() => setReset((n) => n + 1)} />;
}

function AlertForm({ repo, focus, onReset }: { repo: Repo; focus: boolean; onReset: () => void }) {
  const id = useId();
  const { rule, save, test, remove } = useRepoAlerts(String(repo.id));
  const title = useRef<HTMLHeadingElement>(null);
  const [problems, setProblems] = useState<FieldProblems<"url" | "token" | "filters" | "branches">>({});
  const [changes, setChanges] = useState<Partial<AlertUpdate>>({});
  useEffect(() => {
    if (focus) title.current?.focus({ preventScroll: true });
  }, [focus]);
  const saved = rule.data;
  if (!saved) {
    return rule.isError ? (
      <PageError error={rule.error} onRetry={() => void rule.refetch()} retrying={rule.isFetching} />
    ) : (
      <PageLoading lines={3} />
    );
  }
  const busy = save.pending || test.pending || remove.pending;
  const { configured, has_token, ...filters } = saved;
  const fields: AlertUpdate = { ...filters, url: "", bearer_token: "", clear_token: false, ...changes };
  const changed = Object.keys(changes).length > 0;
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busy) return;
    remove.reset();
    test.reset();
    const url = fields.url.trim();
    const token = fields.bearer_token.trim();
    const found = onlyProblems({
      url: !url && !configured ? "Enter the webhook URL." :
        url && !/^https?:\/\/[^\s]+$/i.test(url) ? "Enter an HTTP or HTTPS URL." : null,
      token: token && !/^[!-~]{3,2048}$/.test(token) ? "Enter a bearer token without spaces." : null,
      filters: !(fields.on_push || fields.on_schedule) || !(fields.on_failed || fields.on_timed_out)
        ? "Select at least one event and one failure status." : null,
      branches: fields.on_push && fields.branches.trim() && fields.branches.split(",").some((b) => !b.trim() || /[\s*]/.test(b.trim()))
        ? "Enter exact branch names separated by commas." : null,
    });
    flushSync(() => setProblems(found));
    if (hasProblems(found)) {
      save.reset();
      focusFirstInvalid(event.currentTarget);
      return;
    }
    void save.run({ ...fields, branches: fields.on_push ? fields.branches : "" }, {
      onSuccess: () => {
        onReset();
        toast.success("Failure alerts saved");
      },
    });
  };
  return (
    <section className="om-card" aria-labelledby={id}>
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" id={id} ref={title} tabIndex={-1}>Failure alerts · {repo.name}</h2>
        <span className={configured ? "om-st om-st-ok" : "om-st om-st-open"}>{configured ? "On" : "Off"}</span>
      </div>
      <form className="om-card-b act-rp-body" noValidate onSubmit={submit} onChange={() => setProblems({})}>
        <p className="act-rp-text">
          Send a JSON webhook when a run fails or times out. Save alerts separately from repository changes.
        </p>
        <div className="act-rp-grid">
          <div className="act-rp-stack">
            <label htmlFor={id + "-url"} className="om-label">Alert webhook URL</label>
            <input id={id + "-url"} type="password" className="om-fld om-mono" autoComplete="new-password"
              value={fields.url} onChange={(e) => setChanges({ ...changes, url: e.target.value, clear_token: false })}
              disabled={busy} required={!configured} maxLength={2048} {...invalidProps(problems.url, id + "-url-error", id + "-hint")}
              placeholder={configured ? "Leave blank to keep the saved URL" : "https://…"} />
            <FieldError id={id + "-url-error"} problem={problems.url} />
          </div>
          <div className="act-rp-stack">
            <label htmlFor={id + "-token"} className="om-label">Alert bearer token (optional)</label>
            <input id={id + "-token"} type="password" className="om-fld om-mono" autoComplete="new-password"
              value={fields.bearer_token} onChange={(e) => setChanges({ ...changes, bearer_token: e.target.value })}
              disabled={busy || fields.clear_token} maxLength={2048} {...invalidProps(problems.token, id + "-token-error", id + "-hint")}
              placeholder={has_token && !fields.url ? "Leave blank to keep the saved token" : "No token required"} />
            <FieldError id={id + "-token-error"} problem={problems.token} />
            {has_token && !fields.url ? (
              <label className="act-rp-check">
                <input type="checkbox" className="om-chk" disabled={busy} checked={fields.clear_token}
                  onChange={(e) => setChanges({ ...changes, clear_token: e.target.checked, bearer_token: "" })} />
                Clear saved token
              </label>
            ) : null}
          </div>
        </div>
        <span className="om-hint" id={id + "-hint"}>
          Konro encrypts both values and never shows them again. Entering a URL replaces the destination and clears the old
          token and pending alerts. Use HTTPS to protect the payload and token.
        </span>
        <fieldset className="act-rp-stack" disabled={busy}>
          <legend className="om-label">Notify me about</legend>
          <div className="act-rp-marks">
            {choices.map(([key, label]) => (
              <label key={key} className="act-rp-check">
                <input className="om-chk" type="checkbox" checked={fields[key]}
                  {...invalidProps(problems.filters, id + "-filters-error")}
                  onChange={(e) => setChanges({ ...changes, [key]: e.target.checked })} />
                {label}
              </label>
            ))}
          </div>
          <FieldError id={id + "-filters-error"} problem={problems.filters} />
        </fieldset>
        <div className="act-rp-stack">
          <label htmlFor={id + "-branches"} className="om-label">Push branches for alerts</label>
          <input id={id + "-branches"} className="om-fld om-mono" value={fields.branches}
            disabled={busy || !fields.on_push} placeholder="main,release" maxLength={2048}
            {...invalidProps(problems.branches, id + "-branches-error", id + "-branches-hint")}
            onChange={(e) => setChanges({ ...changes, branches: e.target.value })} />
          <FieldError id={id + "-branches-error"} problem={problems.branches} />
          <span className="om-hint" id={id + "-branches-hint"}>
            Leave blank for the default branch only, or list exact names separated by commas. Scheduled runs use any ref.
          </span>
        </div>
        <ActionError error={save.error ?? remove.error ?? test.error} />
        <div className="act-rp-actions">
          <ActionButton type="submit" off={busy}>{save.pending ? "Saving…" : "Save alerts"}</ActionButton>
          <ActionButton type="button" off={busy || !configured || changed}
            onClick={() => void test.run(undefined, { onSuccess: () => toast.success("Test alert sent") })}>
            {test.pending ? "Sending…" : "Send test alert"}
          </ActionButton>
          {configured ? (
            <HoldAction
              label="Hold to remove alerts" busyLabel="Removing…" busy={remove.pending} disabled={save.pending || test.pending}
              confirm={{ title: "Remove failure alerts?", body: "This clears the saved URL, token and pending alerts.", action: "Remove alerts" }}
              onConfirm={() => {
                save.reset();
                test.reset();
                void remove.run(undefined, { onSuccess: () => {
                  onReset();
                  toast.success("Failure alerts removed");
                } });
              }}
            />
          ) : null}
        </div>
        {!configured || changed ? <span className="om-hint">Save alerts before sending a test.</span> : null}
      </form>
    </section>
  );
}
