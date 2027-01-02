import { useId, useRef, useState, type FormEvent } from "react";
import { ActionButton, useFocusAfterRemoval } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { useCheckBinding, useSaveBinding, type Binding, type Repos } from "../../lib/repos";
import { toast } from "../../lib/toasts";
import { Select, Textarea } from "../../omakase";

function identity(row: Binding) {
  return [row.kind, row.repo_id, row.credential_type, row.name].join("/");
}

function label(row: Binding, data: Repos) {
  const name = data.repos.find((repo) => repo.id === row.repo_id)?.name;
  if (row.kind === "workflow") return `${name} · Workflow · ${row.name}`;
  const git = row.credential_type === "token" ? "HTTPS token" : "SSH deploy key";
  return row.kind === "git" ? `${name} · Git · ${git}` : `Shared Git · ${git}`;
}

/** Only destinations from the signed-in admin's current snapshot can be selected. */
export function CredentialBindings({ data }: { data: Repos }) {
  const id = useId();
  const [picked, pick] = useState("");
  const [requests, setRequests] = useState(0);
  const busy = requests > 0;
  const updateBusy = (delta: 1 | -1) => setRequests((count) => count + delta);
  const rows = data.bindings ?? [];
  if (!rows.length) return null;
  const row = rows.find((item) => identity(item) === picked) ?? rows[0]!;
  // A new server version discards the previous input, confirmation and one-off check.
  const key = JSON.stringify([identity(row), row.updated_at, row.alias, row.local, row.default_branch_only, row.options]);
  return (
    <section className="om-card" aria-labelledby={id}>
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" id={id} tabIndex={-1}>Infisical bindings</h2>
      </div>
      <div className="om-card-b act-rp-body act-rp-bindings">
        <p className="act-rp-text">
          Pick an authorized destination and save one alias at a time. Konro reads the current value for each eligible run.
        </p>
        <div className="act-rp-stack">
          <label htmlFor={`${id}-target`} className="om-label">Credential destination</label>
          <Select id={`${id}-target`} value={identity(row)} disabled={busy} onChange={(e) => pick(e.target.value)}>
            {rows.map((entry) => (
              <option key={identity(entry)} value={identity(entry)}>
                {label(entry, data)}{entry.alias ? " · Bound" : ""}
              </option>
            ))}
          </Select>
        </div>
        <BindingForm key={key} row={row} data={data} titleId={id} busy={busy} updateBusy={updateBusy} />
      </div>
    </section>
  );
}

function BindingForm({ row, data, titleId, busy, updateBusy }: {
  row: Binding;
  data: Repos;
  titleId: string;
  busy: boolean;
  updateBusy: (delta: 1 | -1) => void;
}) {
  const form = useRef<HTMLFormElement>(null);
  useFocusAfterRemoval(form, titleId);
  const save = useSaveBinding();
  const check = useCheckBinding();
  const id = useId();
  const workflow = row.kind === "workflow";
  const available = !!row.alias && row.options.includes(row.alias);
  const [source, setSource] = useState(available ? `alias/${row.alias}` : "");
  const [value, setValue] = useState("");
  const [protect, setProtect] = useState(!row.local && !row.alias ? true : row.default_branch_only);
  const [confirmed, setConfirmed] = useState(false);
  const [verified, setVerified] = useState<boolean | null>(null);
  const removing = source === "remove";
  const local = source === "local";
  const alias = source.startsWith("alias/") ? source.slice(6) : "";
  const replacing = row.local || (!!row.alias && alias !== row.alias);
  const changed = !!source && (alias !== row.alias || (workflow && protect !== row.default_branch_only));
  const pending = busy || save.pending || check.pending;
  const oversized = local && value.length > 65_536;
  const blocked = pending || !changed || (replacing && !confirmed) || (local && !value.trim()) || oversized;
  const repo = data.repos.find((r) => r.id === row.repo_id);
  const shared = data.repos.filter((r) => r.credential_type === "global").map((r) => r.name);
  const destination = {
    repo_id: row.repo_id,
    kind: row.kind,
    name: row.name,
    credential_type: row.credential_type,
    current_alias: row.alias,
    updated_at: row.updated_at,
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (blocked) return;
    void save.run({
      ...destination,
      alias,
      replace_local: row.local && confirmed,
      ...(local ? { local_value: value } : {}),
      ...(workflow && !removing ? { default_branch_only: protect } : {}),
    }, {
      // Only count requests the action accepts. It ignores a second submit before re-render.
      onStart: () => updateBusy(1),
      onSuccess: () => { setValue(""); setVerified(null); setConfirmed(false); },
      onSettled: (saved) => {
        updateBusy(-1);
        if (saved) toast.success(removing ? "Binding removed" : local ? "Local credential saved" : "Binding saved");
      },
    });
  };
  const verify = () => {
    if (pending || !available) return;
    setVerified(null);
    void check.run(destination, {
      onStart: () => updateBusy(1),
      onSuccess: (result) => setVerified(result.verified),
      onSettled: () => updateBusy(-1),
    });
  };

  return (
    <form className="act-rp-stack act-rp-panel" onSubmit={submit} ref={form} noValidate>
      <div className="om-panel act-rp-stack">
        <div className="act-rp-row">
          <div className="act-rp-row-text">
            <strong>{row.alias ? `Infisical · ${row.alias}` : row.local ? "Encrypted locally" : "No binding"}</strong>
            <span className="om-hint">
              {repo ? repo.git_url : shared.length ? `Shared by ${shared.join(", ")}` : "No repositories use this connection yet."}
            </span>
            {row.alias ? (
              <span className="om-hint" role="status">
                {!available ? "Alias unavailable. Choose a replacement or remove the binding."
                  : check.pending ? "Checking saved alias…"
                  : verified === true ? "Saved alias readable at last check."
                  : verified === false ? "Could not read the saved alias. Check the server configuration."
                  : "Unverified"}
              </span>
            ) : null}
          </div>
          {available ? (
            <ActionButton type="button" off={pending} onClick={verify}>Check saved alias</ActionButton>
          ) : null}
        </div>
        <ActionError error={check.error} />
      </div>
      <div className="act-rp-stack">
        <label htmlFor={id} className="om-label">Credential source</label>
        <Select id={id} value={source} disabled={pending} onChange={(e) => {
          setSource(e.target.value);
          setValue("");
          setConfirmed(false);
          save.reset();
        }}>
          {!available ? <option value="">Choose a source</option> : null}
          {row.options.map((option) => (
            <option key={option} value={`alias/${option}`}>Infisical · {option}</option>
          ))}
          {row.alias ? <option value="local">Store a replacement locally</option> : null}
          {row.alias ? <option value="remove">Remove this binding</option> : null}
        </Select>
      </div>
      {local ? (
        <div className="act-rp-stack">
          <label htmlFor={`${id}-local`} className="om-label">New local value</label>
          <Textarea id={`${id}-local`} rows={2} className="om-mono" autoComplete="off" spellCheck={false}
            aria-invalid={oversized || undefined} aria-describedby={oversized ? `${id}-size` : undefined}
            value={value} onChange={(e) => setValue(e.target.value)} disabled={pending} />
          {oversized ? <span id={`${id}-size`} className="act-rp-risk" role="alert">Use at most 65,536 characters.</span> : null}
          <span className="om-hint">Konro encrypts this new value on disk. The Infisical secret stays unchanged.</span>
        </div>
      ) : null}
      {workflow && !removing ? (
        <div className="act-rp-stack">
          <label className="act-rp-check">
            <input type="checkbox" className="om-chk" checked={protect} disabled={pending}
              onChange={(e) => { setProtect(e.target.checked); setConfirmed(false); }} />
            Default branch only
          </label>
          <span className="om-hint">
            {protect ? "Only local runs of the latest default branch commit without overlays or replacement workflows receive it."
              : "Regular secrets can reach other branches, overlays and opted-in rented machines. Fork runs never receive them."}
          </span>
        </div>
      ) : null}
      {source && replacing ? (
        <label className="act-rp-check">
          <input type="checkbox" className="om-chk" checked={confirmed} disabled={pending}
            onChange={(e) => setConfirmed(e.target.checked)} />
          {row.local ? "Replace the saved local value. Konro will discard its encrypted copy."
            : removing ? "Remove this binding and leave the destination without a credential."
            : "Replace the saved binding for this destination."}
        </label>
      ) : null}
      <ActionError error={save.error} />
      <div className="act-rp-actions">
        <ActionButton type="submit" variant="primary" off={blocked}>
          {save.pending ? "Saving…" : removing ? "Remove binding" : local ? "Save local value" : "Save binding"}
        </ActionButton>
      </div>
    </form>
  );
}
