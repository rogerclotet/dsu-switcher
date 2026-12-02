import { definePlugin, useQuickAccessVisible } from "@decky/api";
import {
  ButtonItem,
  ConfirmModal,
  DialogBody,
  DialogButtonPrimary,
  DialogButtonSecondary,
  DialogFooter,
  DialogHeader,
  DropdownItem,
  Field,
  ModalRoot,
  PanelSection,
  PanelSectionRow,
  TextField,
  ToggleField,
  showModal,
  staticClasses,
} from "@decky/ui";
import { useEffect, useRef, useState } from "react";

import { api, type Reply, type Source, type State } from "./api";

function timestamp(value: number | null | undefined) {
  return value == null ? "None yet" : new Date(value * 1000).toLocaleString();
}

function ErrorMessage({ message }: { message: string }) {
  return <div role="alert" style={{ color: "#ffb5a8", overflowWrap: "anywhere" }}>{message}</div>;
}

interface EditorProps {
  source?: Source;
  close: () => void;
  save: (name: string, host: string, port: number) => Promise<string | null>;
}

function SourceEditor({ source, close, save }: EditorProps) {
  const [name, setName] = useState(source?.name ?? "");
  const [host, setHost] = useState(source?.host ?? "127.0.0.1");
  const [port, setPort] = useState(source ? String(source.port) : "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const savingRef = useRef(false);

  async function submit() {
    if (savingRef.current) return;
    const value = Number(port);
    if (!/^\d{1,5}$/.test(port.trim()) || value < 1 || value > 65535) {
      setError("Enter a UDP port from 1 to 65535.");
      return;
    }
    savingRef.current = true;
    setSaving(true);
    setError(null);
    const failure = await save(name, host, value);
    savingRef.current = false;
    if (failure === null) {
      close();
    } else {
      setError(failure);
      setSaving(false);
    }
  }

  return (
    <ModalRoot
      onCancel={() => { if (!savingRef.current) close(); }}
      bDisableBackgroundDismiss={saving}
      bHideCloseIcon={saving}
    >
      <DialogHeader>{source ? "Edit DSU source" : "Add DSU source"}</DialogHeader>
      <DialogBody>
        <TextField label="Name" aria-label="Source name" value={name}
          disabled={saving} onChange={(event) => setName(event.target.value)} />
        <TextField label="IPv4 address or hostname" aria-label="Source host" value={host}
          disabled={saving} onChange={(event) => setHost(event.target.value)} />
        <TextField label="UDP port" aria-label="Source UDP port" value={port} mustBeNumeric
          disabled={saving} onChange={(event) => setPort(event.target.value)} />
        {error && <ErrorMessage message={error} />}
      </DialogBody>
      <DialogFooter>
        <DialogButtonPrimary disabled={saving || !name.trim() || !host.trim() || !port.trim()}
          onClick={() => void submit()}>
          {saving ? "Saving…" : "Save source"}
        </DialogButtonPrimary>
        <DialogButtonSecondary disabled={saving} onClick={close}>Cancel</DialogButtonSecondary>
      </DialogFooter>
    </ModalRoot>
  );
}

function Content() {
  const visible = useQuickAccessVisible();
  const [state, setState] = useState<State | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [rpcError, setRpcError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [managedId, setManagedId] = useState<string | null>(null);
  const [serviceInfo, setServiceInfo] = useState<string | null>(null);
  const actionInFlight = useRef(false);
  const revision = useRef(0);

  useEffect(() => {
    if (!visible) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      const ticket = revision.current;
      if (!actionInFlight.current) {
        try {
          const latest = await api.state();
          if (!disposed && ticket === revision.current) {
            setState(latest);
            setRpcError(null);
          }
        } catch {
          if (!disposed && ticket === revision.current) {
            setRpcError("Could not reach the DSU Switcher backend. Reopen this panel or restart Decky.");
          }
        }
      }
      if (!disposed) timer = setTimeout(() => void refresh(), 2500);
    }
    void refresh();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  }, [visible]);

  async function run<T>(label: string, operation: () => Promise<Reply<T>>) {
    if (actionInFlight.current) return undefined;
    actionInFlight.current = true;
    revision.current++;
    setPending(label);
    setActionError(null);
    setServiceInfo(null);
    try {
      const reply = await operation();
      setState(reply.state);
      setRpcError(null);
      if (!reply.ok) setActionError(reply.error);
      return reply;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      setActionError(detail || "Decky could not complete the request.");
      return undefined;
    } finally {
      actionInFlight.current = false;
      setPending(null);
    }
  }

  function openEditor(source?: Source) {
    const modal = showModal(
      <SourceEditor
        source={source}
        close={() => modal.Close()}
        save={async (name, host, port) => {
          const result = await run("Saving source…", () => api.save(source?.id ?? null, name, host, port));
          return result?.ok ? null : (result?.error ?? "Decky could not save this source.");
        }}
      />,
    );
  }

  async function inspectService() {
    const result = await run("Inspecting UDP port…", api.inspect);
    if (!result?.ok) return;
    const info = result.data;
    if (info.kind === "confirm") {
      showModal(
        <ConfirmModal
          strTitle="Move SteamDeckGyroDSU?"
          strDescription={
            `Restart ${info.unit} on UDP ${info.port}, then enable DSU Switcher on UDP ${info.old_port}. ` +
            "Gyro will briefly disconnect. Steam Deck will become the active source." +
            (info.sets_default ? " It will also become the startup default." : "")
          }
          strOKButtonText="Move and restart"
          onOK={() => void moveService(info.token, info.port)}
        />,
      );
    } else if (info.kind === "free") {
      setServiceInfo(result.state.listening
        ? "DSU Switcher already owns the listener. No move is needed."
        : "UDP 26760 is available. If SteamDeckGyroDSU is already on another port, add it as a source.");
    } else if (info.kind === "migrated") {
      setServiceInfo(`${info.unit} was moved to UDP ${info.port}. Use Restore original configuration to move it back.`);
    } else {
      setServiceInfo(info.message);
    }
  }

  async function moveService(token: string, port: number) {
    const result = await run("Moving SteamDeckGyroDSU…", () => api.migrate(token));
    if (result?.ok) setServiceInfo(`SteamDeckGyroDSU is on UDP ${port}. The relay is listening on UDP 26760.`);
  }

  async function restoreService() {
    const result = await run("Restoring SteamDeckGyroDSU…", api.restore);
    if (result?.ok) setServiceInfo("SteamDeckGyroDSU was restored on UDP 26760.");
  }

  function confirmRestore() {
    showModal(
      <ConfirmModal
        strTitle="Restore the original service?"
        strDescription="Disable forwarding and restart SteamDeckGyroDSU on UDP 26760. An unchanged Steam Deck source added by the migration will be removed."
        strOKButtonText="Restore and restart"
        onOK={() => void restoreService()}
      />,
    );
  }

  if (!state) {
    return (
      <PanelSection>
        <PanelSectionRow>
          {rpcError ? <ErrorMessage message={rpcError} /> : <div role="status">Loading DSU Switcher…</div>}
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const { settings } = state;
  const busy = pending !== null || state.service_busy;
  const disabled = busy || state.settings_error || state.service_error !== null;
  const options = settings.sources.map((source) => ({
    data: source.id,
    label: source.name + (source.id === settings.default_source ? " (startup default)" : ""),
  }));
  const managed = settings.sources.find((source) => source.id === managedId)
    ?? settings.sources.find((source) => source.id === state.active)
    ?? settings.sources[0];
  const bootSource = settings.sources.find((source) => source.id === settings.default_source);
  const health = managed ? state.health[managed.id] : undefined;
  const listenerText = state.listening ? "Listening"
    : settings.enabled ? "Not listening" : "Disabled";
  const messages = [...new Set([rpcError, actionError, state.error, state.service_error].filter(
    (message): message is string => message !== null,
  ))];

  return (
    <>
      <PanelSection>
        {messages.map((message) => (
          <PanelSectionRow key={message}><ErrorMessage message={message} /></PanelSectionRow>
        ))}
        {(pending || state.service_busy) && (
          <PanelSectionRow><div role="status">{pending ?? "Updating SteamDeckGyroDSU…"}</div></PanelSectionRow>
        )}
        <PanelSectionRow>
          <ToggleField label="Forward DSU traffic" checked={settings.enabled}
            description={bootSource ? undefined : "Choose a startup default under Sources to enable forwarding."}
            disabled={disabled || (!settings.enabled && !bootSource)}
            onChange={(value) => void run("Updating listener…", () => api.enable(value))} />
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label={`${listenerText} · ${settings.listen_host}:${settings.listen_port}`}
            description={state.upstream ? `Upstream ${state.upstream.join(":")}` : undefined} />
        </PanelSectionRow>
        {settings.enabled && !state.listening && !state.service_error && (
          <PanelSectionRow>
            <ButtonItem disabled={disabled} onClick={() => void run("Opening listener…", () => api.enable(true))}>
              Retry listener
            </ButtonItem>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <DropdownItem label="Active source" description="Used for this session."
            rgOptions={options} selectedOption={state.active} strDefaultLabel="Choose a source"
            disabled={disabled || options.length === 0}
            onChange={({ data }) => void run("Switching source…", () => api.select(String(data)))} />
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="Startup default" description={bootSource?.name ?? "None selected"} />
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="Last validated forwarded reply" description={timestamp(state.last_response)} />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Sources">
        {managed && (
          <>
            <PanelSectionRow>
              <DropdownItem label="Manage source" description={`${managed.host}:${managed.port}`}
                rgOptions={options} selectedOption={managed.id} disabled={disabled}
                onChange={({ data }) => setManagedId(String(data))} />
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem disabled={disabled} onClick={() => void run("Testing source…", () => api.test(managed.id))}>
                Test source
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <Field label={health ? (health.responding ? "Responding to DSU" : "No DSU response") : "Source response unknown"}
                description={health
                  ? `Checked ${timestamp(health.checked_at)}. Last reply ${timestamp(health.last_response)}.`
                  : "Test this source to check for a protocol reply."} />
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem disabled={disabled || managed.id === settings.default_source}
                onClick={() => void run("Setting startup default…", () => api.setDefault(managed.id))}>
                Set as startup default
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem disabled={disabled} onClick={() => openEditor(managed)}>Edit source</ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem disabled={disabled} onClick={() => {
                const isDefault = managed.id === settings.default_source;
                showModal(
                  <ConfirmModal
                    strTitle={`Remove ${managed.name}?`}
                    strDescription={isDefault
                      ? "This is the startup default. Removing it will disable forwarding. To keep forwarding, set another startup default first."
                      : "Remove this source from DSU Switcher?"}
                    strOKButtonText={isDefault ? "Disable and remove" : "Remove source"}
                    onOK={() => void run("Removing source…", () => api.remove(managed.id, isDefault))}
                  />,
                );
              }}>
                Remove source
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}
        <PanelSectionRow>
          <ButtonItem disabled={disabled} onClick={() => openEditor()}>Add source</ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="SteamDeckGyroDSU">
        <PanelSectionRow>
          <ButtonItem disabled={busy || state.settings_error} onClick={() => void inspectService()}>
            Manage local service
          </ButtonItem>
        </PanelSectionRow>
        {serviceInfo && <PanelSectionRow><div role="status">{serviceInfo}</div></PanelSectionRow>}
        {state.can_restore && (
          <PanelSectionRow>
            <ButtonItem disabled={busy || state.settings_error} onClick={confirmRestore}
              description="Disabling forwarding leaves the service on its alternate port. Restore before uninstalling.">
              Restore original configuration
            </ButtonItem>
          </PanelSectionRow>
        )}
      </PanelSection>
    </>
  );
}

export default definePlugin(() => ({
  name: "DSU Switcher",
  titleView: <div className={staticClasses.Title}>DSU Switcher</div>,
  content: <Content />,
  icon: (
    <svg aria-hidden="true" width="1em" height="1em" viewBox="0 0 24 24">
      <path
        d="M7.5 6h9a4 4 0 0 1 4 3.4l1 5.9a2.3 2.3 0 0 1-3.8 2.1L15 15H9l-2.7 2.4a2.3 2.3 0 0 1-3.8-2.1l1-5.9A4 4 0 0 1 7.5 6Z"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinejoin="round"
      />
      <path d="M6.5 10.5h5m-2.5-2.5v5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
      <circle cx="15.5" cy="11.5" r="1" fill="currentColor" />
      <circle cx="18" cy="9.5" r="1" fill="currentColor" />
    </svg>
  ),
}));
