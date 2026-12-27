import { callable, definePlugin, toaster } from "@decky/api";
import { ButtonItem, ConfirmModal, DialogButton, DropdownItem, Field, Focusable, PanelSection, PanelSectionRow, TextField, ToggleField, showModal } from "@decky/ui";
import { useEffect, useRef, useState } from "react";
import { BsGpuCard } from "react-icons/bs";

type Status = {
  devices: { address: string; driver: string | null; name: string | null; bar?: number | null; bar_max?: number | null }[];
  egpu_display: boolean;
  service: Record<string, string>;
  target: Record<string, string>;
  marker: boolean;
  busy: boolean;
  can_restart: boolean;
};

type BoltStatus = {
  available: boolean;
  devices: { id: string; name: string; status: string; link: string | null; power: string | null; generation?: string | null }[];
  error: string | null;
  usb_fallback?: boolean;
  pci_scan?: { ran: boolean; error: string | null } | null;
};

type BacklightStatus = {
  available: boolean;
  off: boolean;
  brightness: number | null;
  max: number | null;
  saved: number | null;
  node: string | null;
  error: string | null;
};

type InstallState = "current" | "outdated" | "missing" | "foreign";
type AutofixStatus = { state: InstallState; enabled: boolean };
type SleepHookStatus = { state: InstallState | null; enabled: boolean; keep_dock: boolean; busy: boolean; error: string | null; can_change: boolean };
type AutoSwitchStatus = { enabled: boolean; waiting: boolean };
type ShaderStatus = { state: InstallState };
type ShaderInfo = {
  active: string | null;
  profiles: { id: string; label: string; bytes: number }[];
  games: { appid: string; name: string; last_played: number | null; removed: boolean; installed: boolean; sizes: Record<string, number> }[];
};

const getStatus = callable<[], Status>("get_status");
const getBoltStatus = callable<[], BoltStatus>("get_bolt_status");
const getBacklightStatus = callable<[], BacklightStatus>("get_backlight_status");
const setBacklightOff = callable<[boolean], BacklightStatus>("set_backlight_off");
const restartGamescope = callable<[], { message: string }>("restart_gamescope");
const getAutofixStatus = callable<[], AutofixStatus>("get_autofix_status");
const installAutofix = callable<[], AutofixStatus>("install_autofix");
const removeAutofix = callable<[], AutofixStatus>("remove_autofix");
const getSleepHookStatus = callable<[], SleepHookStatus>("get_sleep_hook_status");
const setSleepHook = callable<[boolean, string], SleepHookStatus>("set_sleep_hook");
const setKeepDock = callable<[boolean, string], SleepHookStatus>("set_keep_dock");
const getAutoSwitch = callable<[], AutoSwitchStatus>("get_auto_switch");
const setAutoSwitch = callable<[boolean], AutoSwitchStatus>("set_auto_switch");
type TvStatus = { paired: boolean; ip: string | null; input: string | null; enabled: boolean; busy: boolean; note: string | null };
const getTvStatus = callable<[], TvStatus>("get_tv_status");
const pairTv = callable<[], TvStatus>("pair_tv");
const setTvWake = callable<[boolean], TvStatus>("set_tv_wake");
const testTv = callable<[], TvStatus>("test_tv");
const safeRemove = callable<[], { message: string }>("safe_remove");
const takeNotices = callable<[], string[]>("take_notices");
const getShaderStatus = callable<[], ShaderStatus>("get_shader_status");
const setShaderSwap = callable<[boolean], ShaderStatus>("set_shader_swap");
const getShaderInfo = callable<[], ShaderInfo>("get_shader_info");
const deleteInactiveShaders = callable<[string], { freed: number }>("delete_inactive_shaders");
const deleteUninstalledShaders = callable<[string], { freed: number }>("delete_uninstalled_shaders");
const deleteStaleShaders = callable<[number], { freed: number }>("delete_stale_shaders");
const getVersion = callable<[], string>("get_version");
const formatBar = (bytes: number) => bytes >= 2 ** 30 ? `${bytes / 2 ** 30} GB` : `${bytes / 2 ** 20} MB`;
const formatBytes = (bytes: number) =>
  bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : bytes >= 1e6 ? `${Math.round(bytes / 1e6)} MB` : `${Math.round(bytes / 1e3)} KB`;
const errorText =(error: unknown) => error instanceof Error ? error.message : String(error);
const joinMeta = (...parts: Array<string | null | undefined | false>) => parts.filter(Boolean).join(" · ");

const boltLabels: Record<string, string> = {
  authorized: "USB4",
  connected: "Connected, not authorized",
  disconnected: "Disconnected",
  connecting: "Connecting",
  authorizing: "Authorizing",
  "auth-error": "Authorization failed",
  unknown: "Unknown",
};

function gpuRow(status: Status | null, error: string) {
  if (!status) return { state: error ? "Unavailable" : "Checking…", name: undefined };
  const ready = status.devices.find(device => device.driver === "amdgpu");
  if (ready) return { state: "Ready", name: ready.name ?? undefined };
  if (status.devices.length) return { state: "Driver not ready", name: status.devices[0].name ?? undefined };
  return { state: "Not on PCI", name: undefined };
}

function dockRow(bolt: BoltStatus | null) {
  if (!bolt) return { state: "Checking…", detail: undefined };
  if (!bolt.available) return { state: "Unknown", detail: bolt.error ?? "boltctl unavailable" };
  const dock = bolt.devices[0];
  if (!dock) return { state: "None", detail: "No dock listed by boltctl" };
  return {
    state: boltLabels[dock.status] ?? dock.status,
    detail: joinMeta(dock.name, dock.status === "authorized" && dock.link) || undefined,
  };
}

function StatusSection({ tick }: { tick: number }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [bolt, setBolt] = useState<BoltStatus | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [running, setRunning] = useState(false);
  const requestPending = useRef(false);
  const boltRequest = useRef(0);

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const next = await getStatus();
        if (!disposed) { setStatus(next); setError(""); }
      } catch (failure) {
        if (!disposed) { setStatus(null); setError(errorText(failure)); }
      } finally {
        if (!disposed) timer = setTimeout(refresh, 2000);
      }
    };
    void refresh();
    return () => { disposed = true; clearTimeout(timer); };
  }, []);

  useEffect(() => {
    // Only the newest request may update the dock line.
    const request = ++boltRequest.current;
    setBolt(null);
    getBoltStatus().then(
      next => { if (request === boltRequest.current) setBolt(next); },
      failure => { if (request === boltRequest.current) setBolt({ available: false, devices: [], error: errorText(failure) }); },
    );
  }, [tick]);

  const restart = async () => {
    if (requestPending.current) return;
    requestPending.current = true;
    setRunning(true);
    setMessage("Requesting restart… Steam may disconnect.");
    let result: string;
    try {
      result = (await restartGamescope()).message;
    } catch (failure) {
      result = `Could not confirm restart: ${errorText(failure)}. Check the session before retrying.`;
    }
    requestPending.current = false;
    setRunning(false);
    setMessage(result);
    toaster.toast({ title: "eGPU Helper", body: result });
  };

  const ready = Boolean(status?.devices.some(device => device.driver === "amdgpu"));
  const hint = bolt?.usb_fallback
    ? "Dock is in USB fallback. Press the TB5 button on the dock."
    : bolt?.pci_scan?.error ?? (error && status ? error : null);

  const gpu = gpuRow(status, error);
  const bar = status?.devices.find(device => device.driver === "amdgpu");
  const dock = dockRow(bolt);
  return (
    <PanelSection title="Status">
      <PanelSectionRow>
        <Field label="eGPU" description={gpu.name}>{gpu.state}</Field>
      </PanelSectionRow>
      <PanelSectionRow>
        <Field label="Dock" description={dock.detail}>{dock.state}</Field>
      </PanelSectionRow>
      {ready && (
        <PanelSectionRow>
          <Field label="Display">{status?.egpu_display ? "eGPU" : "Built-in GPU"}</Field>
        </PanelSectionRow>
      )}
      {bar?.bar && bar.bar_max && (
        <PanelSectionRow>
          <Field label="Resizable BAR" description={bar.bar < bar.bar_max ? `${formatBar(bar.bar)} of ${formatBar(bar.bar_max)}` : formatBar(bar.bar)}>
            {bar.bar < bar.bar_max ? "Off" : "On"}
          </Field>
        </PanelSectionRow>
      )}
      {(hint || (!status && error)) && (
        <PanelSectionRow>
          <Field description={hint ?? error} bottomSeparator="none" />
        </PanelSectionRow>
      )}
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={running || status?.busy === true}
          onClick={() => showModal(
            <ConfirmModal
              strTitle="Restart Gamescope?"
              strDescription="This may close your game and restart Steam. Save first."
              strOKButtonText="Restart"
              strCancelButtonText="Cancel"
              bDestructiveWarning
              onOK={() => { void restart(); }}
            />,
          )}
        >
          {running || status?.busy ? "Restart requested…" : ready && !status?.egpu_display ? "Restart to use eGPU" : "Restart Gamescope"}
        </ButtonItem>
      </PanelSectionRow>
      {ready && (
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={() => showModal(
              <ConfirmModal
                strTitle="Safe remove eGPU?"
                strDescription="Closes your game and moves Steam to the built-in screen. Unplug the dock once Steam shows there."
                strOKButtonText="Remove"
                strCancelButtonText="Cancel"
                bDestructiveWarning
                onOK={() => {
                  safeRemove().then(
                    result => setMessage(result.message),
                    failure => setMessage(errorText(failure)),
                  );
                }}
              />,
            )}
          >
            Safe remove eGPU
          </ButtonItem>
        </PanelSectionRow>
      )}
      {message && (
        <PanelSectionRow>
          <Field childrenLayout="below" bottomSeparator="none">{message}</Field>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

function installDescription(state: InstallState | null, foreign: string, normal: string) {
  if (state === "foreign") return foreign;
  if (state === "outdated") return "Update available. Turn on to update.";
  return normal;
}

function AutofixToggle({ tick }: { tick: number }) {
  const [status, setStatus] = useState<AutofixStatus | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => {
    getAutofixStatus().then(next => { setStatus(next); setError(""); }, failure => setError(errorText(failure)));
  }, [tick]);
  const change = async (on: boolean) => {
    setPending(true);
    setError("");
    try {
      setStatus(await (on ? installAutofix() : removeAutofix()));
    } catch (failure) {
      setError(errorText(failure));
      // A failed systemctl call can follow a successful file write.
      await getAutofixStatus().then(setStatus, () => setStatus(null));
    } finally {
      setPending(false);
    }
  };
  return (
    <PanelSectionRow>
      <ToggleField
        label="Auto-fix at boot"
        checked={status?.state === "current" && status.enabled}
        disabled={pending || !status}
        description={pending ? "Applying…" : error || (!status ? "Checking…" : installDescription(
          status.state,
          "Hand-installed copy found. Turning on replaces it and keeps a .bak.",
          "Restarts Gamescope once at login when the eGPU is on PCI.",
        ))}
        bottomSeparator="none"
        onChange={on => { void change(on); }}
      />
    </PanelSectionRow>
  );
}

// Game Mode has no polkit agent, so the backend runs the installer through sudo with this password.
function askPassword(onPassword: (password: string) => void) {
  let password = "";
  showModal(
    <ConfirmModal
      strTitle="Administrator password"
      strOKButtonText="Continue"
      onOK={() => { if (password) onPassword(password); }}
    >
      {/* bIsPassword alone does not mask the text in Game Mode; Chromium's text-security does. */}
      <style>{".egpu-password input { -webkit-text-security: disc; }"}</style>
      <div className="egpu-password">
        <TextField
          label="Password for the deck user"
          description="Passed to sudo for this change only. Not stored."
          bIsPassword
          focusOnMount
          onChange={event => { password = event.target.value; }}
        />
      </div>
    </ConfirmModal>,
  );
}

function SleepHookToggle({ tick }: { tick: number }) {
  const [status, setStatus] = useState<SleepHookStatus | null>(null);
  const [error, setError] = useState("");
  const [requested, setRequested] = useState<boolean | null>(null);
  const [requestedKeep, setRequestedKeep] = useState<boolean | null>(null);
  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const next = await getSleepHookStatus();
        if (disposed) return;
        setStatus(next);
        setError("");
        if (next.busy) timer = setTimeout(refresh, 2000);
        else { setRequested(null); setRequestedKeep(null); }
      } catch (failure) {
        if (!disposed) setError(errorText(failure));
      }
    };
    void refresh();
    return () => { disposed = true; clearTimeout(timer); };
  }, [tick, requested, requestedKeep]);
  const change = async (on: boolean, password: string) => {
    setError("");
    try {
      setStatus(await setSleepHook(on, password));
      setRequested(on);
    } catch (failure) {
      setError(errorText(failure));
    }
  };
  const changeKeep = async (on: boolean, password: string) => {
    setError("");
    try {
      setStatus(await setKeepDock(on, password));
      setRequestedKeep(on);
    } catch (failure) {
      setError(errorText(failure));
    }
  };
  const installed = status?.state === "current" && status.enabled;
  return (
    <>
    <PanelSectionRow>
      <ToggleField
        label="System hook"
        checked={requested ?? installed}
        disabled={!status?.can_change}
        description={status?.busy ? "Applying…" : error || status?.error || (!status ? "Checking…" : installDescription(
          status.state,
          "Hand-installed hook found. Turning on replaces it and keeps a .bak.",
          "Needed for sleep with the eGPU, its full Resizable BAR and Safe remove. Detaches the eGPU before sleep so the Ally can wake, and keeps the USB4 link awake. Kept across SteamOS updates, with LACT's settings. Press TB5 on the dock after waking, unless Keep dock linked is on.",
        ))}
        bottomSeparator={installed ? "standard" : "none"}
        onChange={on => askPassword(password => { void change(on, password); })}
      />
    </PanelSectionRow>
    {installed && (
      <PanelSectionRow>
        <ToggleField
          label="Keep dock linked during sleep"
          checked={requestedKeep ?? status.keep_dock}
          disabled={!status.can_change}
          description={status.busy ? "Applying…" : "Experimental. While a dock is attached, the Ally sleeps lightly so the dock comes back without TB5. The eGPU's fans keep spinning during sleep. One test sleep crashed and rebooted the Ally."}
          bottomSeparator="none"
          onChange={on => askPassword(password => { void changeKeep(on, password); })}
        />
      </PanelSectionRow>
    )}
    </>
  );
}

function AutoSwitchToggle({ tick }: { tick: number }) {
  const [status, setStatus] = useState<AutoSwitchStatus | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    getAutoSwitch().then(next => { setStatus(next); setError(""); }, failure => setError(errorText(failure)));
  }, [tick]);
  const change = async (on: boolean) => {
    setError("");
    try {
      setStatus(await setAutoSwitch(on));
    } catch (failure) {
      setError(errorText(failure));
    }
  };
  return (
    <PanelSectionRow>
      <ToggleField
        label="Auto-switch to eGPU"
        checked={Boolean(status?.enabled)}
        disabled={!status}
        description={error || (status?.waiting
          ? "eGPU is up. Switching after the running game exits."
          : "Restarts Gamescope once when the eGPU comes up, such as after pressing TB5. Waits for a running game to exit.")}
        bottomSeparator="none"
        onChange={on => { void change(on); }}
      />
    </PanelSectionRow>
  );
}

function ShaderToggle({ tick }: { tick: number }) {
  const [status, setStatus] = useState<ShaderStatus | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => {
    getShaderStatus().then(next => { setStatus(next); setError(""); }, failure => setError(errorText(failure)));
  }, [tick]);
  const change = async (on: boolean) => {
    setPending(true);
    setError("");
    try {
      setStatus(await setShaderSwap(on));
    } catch (failure) {
      setError(errorText(failure));
      await getShaderStatus().then(setStatus, () => setStatus(null));
    } finally {
      setPending(false);
    }
  };
  return (
    <PanelSectionRow>
      <ToggleField
        label="Separate shader cache per GPU"
        checked={status?.state === "current"}
        disabled={pending || !status}
        description={pending ? "Applying…" : error || (!status ? "Checking…" : installDescription(
          status.state,
          "Hand-installed copy found. Turning on replaces it and keeps a .bak.",
          "Keeps Steam's shaders for the eGPU and the built-in GPU apart, so switching does not process them again. Takes effect the next time Gamescope starts.",
        ))}
        bottomSeparator="none"
        onChange={on => { void change(on); }}
      />
    </PanelSectionRow>
  );
}

function VersionRow() {
  const [version, setVersion] = useState("");
  useEffect(() => { getVersion().then(setVersion, () => setVersion("unknown")); }, []);
  return (
    <div style={{ fontSize: "11px", opacity: 0.5, textAlign: "center", padding: "4px 0 8px" }}>
      eGPU Helper {version ? `v${version}` : ""}
    </div>
  );
}

function ShadersPage({ tick }: { tick: number }) {
  const [info, setInfo] = useState<ShaderInfo | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = () => getShaderInfo().then(next => { setInfo(next); setError(""); }, failure => setError(errorText(failure)));
  useEffect(() => { void load(); }, [tick]);

  const remove = async (game: ShaderInfo["games"][number]) => {
    setBusy(true);
    try {
      const { freed } = await (game.installed ? deleteInactiveShaders : deleteUninstalledShaders)(game.appid);
      toaster.toast({ title: "eGPU Helper", body: `${game.name}: freed ${formatBytes(freed)}` });
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
      void load();
    }
  };

  const [days, setDays] = useState(7);
  const removeStale = async () => {
    setBusy(true);
    try {
      const { freed } = await deleteStaleShaders(days);
      toaster.toast({ title: "eGPU Helper", body: `Freed ${formatBytes(freed)}` });
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
      void load();
    }
  };

  const label = (id: string) => info?.profiles.find(p => p.id === id)?.label ?? id;
  const inactiveBytes = (game: ShaderInfo["games"][number]) =>
    Object.entries(game.sizes).filter(([id]) => id !== info?.active).reduce((sum, [, bytes]) => sum + bytes, 0);
  const daysAgo = (stamp: number) => Math.floor((Date.now() / 1000 - stamp) / 86400);
  const totalBytes = (game: ShaderInfo["games"][number]) => Object.values(game.sizes).reduce((a, b) => a + b, 0);
  const isStale = (game: ShaderInfo["games"][number]) =>
    game.removed || (game.last_played !== null && daysAgo(game.last_played) >= days);
  const games = [...(info?.games ?? [])].sort((a, b) => totalBytes(b) - totalBytes(a));
  const stale = games.filter(isStale);
  const staleBytes = stale.reduce((sum, game) => sum + totalBytes(game), 0);

  const showGame = (game: ShaderInfo["games"][number]) => {
    const spare = game.installed ? inactiveBytes(game) : totalBytes(game);
    showModal(
      <ConfirmModal
        strTitle={game.name}
        strDescription={
          <>
            {Object.entries(game.sizes).map(([id, bytes]) => (
              <div key={id}>{label(id)}{id === info?.active ? " (in use)" : ""}: {formatBytes(bytes)}</div>
            ))}
            <div style={{ marginTop: "12px" }}>
              {!game.installed
                ? `${game.removed ? "This shortcut was removed" : "This game is not installed"}. Deleting frees ${formatBytes(spare)} from every GPU.${game.removed ? "" : " If it is on a drive that is not connected, Steam downloads or rebuilds the shaders the next time it runs."}`
                : spare
                ? `Deleting frees ${formatBytes(spare)} from GPUs not in use now. The copy Steam is using stays. Steam should rebuild the deleted shaders when this game next runs on that GPU.`
                : "Only the GPU in use has shaders for this game, so there is nothing unused to delete."}
            </div>
          </>
        }
        strOKButtonText={spare ? `Delete ${game.installed ? "unused" : "all"} (${formatBytes(spare)})` : "Close"}
        strCancelButtonText="Cancel"
        bAlertDialog={!spare}
        bDestructiveWarning={spare > 0}
        onOK={() => { if (spare) void remove(game); }}
      />,
    );
  };

  return (
    <>
      <PanelSection title="Shaders">
        <ShaderToggle tick={tick} />
        {info?.active && (
          <PanelSectionRow>
            <Field label="Active">{label(info.active)}</Field>
          </PanelSectionRow>
        )}
        {info?.profiles.map(profile => (
          <PanelSectionRow key={profile.id}>
            <Field label={profile.label} bottomSeparator="none">{formatBytes(profile.bytes)}</Field>
          </PanelSectionRow>
        ))}
        {(error || (!info && "Measuring shader caches…")) && (
          <PanelSectionRow>
            <Field description={error || "Measuring shader caches…"} bottomSeparator="none" />
          </PanelSectionRow>
        )}
      </PanelSection>
      {games.length > 0 && (
        <>
          <PanelSection title="Clean up">
            <PanelSectionRow>
              <DropdownItem
                label="Not played for"
                rgOptions={[7, 30, 90].map(n => ({ data: n, label: `${n} days` }))}
                selectedOption={days}
                onChange={option => setDays(option.data)}
                bottomSeparator="none"
              />
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                description={stale.length
                  ? `${stale.length} ${stale.length === 1 ? "game" : "games"} marked Old below, on all GPUs. Removed shortcuts always count.`
                  : "Games with no play time in Steam are kept."}
                disabled={busy || stale.length === 0}
                onClick={() => showModal(
                  <ConfirmModal
                    strTitle={`Delete shaders of ${stale.length} ${stale.length === 1 ? "game" : "games"}?`}
                    strDescription={`Frees ${formatBytes(staleBytes)} from every GPU, including the one in use, for: ${stale.map(game => game.name).join(", ")}. Steam downloads or rebuilds them the next time each game runs, which can stutter at first.`}
                    strOKButtonText="Delete"
                    strCancelButtonText="Cancel"
                    bDestructiveWarning
                    onOK={() => { void removeStale(); }}
                  />,
                )}
              >
                {stale.length ? `Delete ${formatBytes(staleBytes)}…` : "No game to clean up"}
              </ButtonItem>
            </PanelSectionRow>
          </PanelSection>
          <PanelSection title={`Games (${games.length})`}>
            {games.map(game => (
              <PanelSectionRow key={game.appid}>
                <Field
                  label={game.name}
                  description={joinMeta(
                    game.removed ? "Shortcut removed" : game.last_played === null ? "No play time" : `Played ${daysAgo(game.last_played)}d ago`,
                    !game.installed && !game.removed && "Not installed",
                    isStale(game) && "Old",
                  )}
                  disabled={busy}
                  focusable
                  highlightOnFocus
                  onActivate={() => { if (!busy) showGame(game); }}
                >
                  {formatBytes(totalBytes(game))} ›
                </Field>
              </PanelSectionRow>
            ))}
          </PanelSection>
        </>
      )}
    </>
  );
}

function TvSection({ tick }: { tick: number }) {
  const [tv, setTv] = useState<TvStatus | null>(null);
  const [pairing, setPairing] = useState(false);

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (disposed) return;
      try { setTv(await getTvStatus()); } catch { /* keep the last status */ }
      timer = setTimeout(poll, 3000);
    };
    void poll();
    return () => { disposed = true; clearTimeout(timer); };
  }, [tick]);

  const run = async (action: () => Promise<TvStatus>) => {
    try {
      setTv(await action());
    } catch (failure) {
      toaster.toast({ title: "LG TV", body: errorText(failure) });
    }
  };

  const pair = async () => {
    setPairing(true);
    toaster.toast({ title: "LG TV", body: "Accept the prompt on the TV" });
    await run(pairTv);
    setPairing(false);
  };

  return (
    <PanelSection title="LG TV">
      <PanelSectionRow>
        <ToggleField
          label="Wake TV on eGPU"
          description="Turns the TV on and picks the Ally's HDMI input at boot, wake and replug. Needs Turn on via Wi-Fi on the TV."
          checked={Boolean(tv?.enabled)}
          disabled={!tv?.paired}
          onChange={(value) => { void run(() => setTvWake(value)); }}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <Field
          label={tv?.paired ? (tv.input ? tv.input.replace("_", " ") : "Paired") : "Not paired"}
          description={[tv?.ip, tv?.note].filter(Boolean).join(" · ") || undefined}
          bottomSeparator="none"
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem layout="below" disabled={pairing} onClick={() => { void pair(); }}>
          {pairing ? "Waiting for the TV…" : tv?.paired ? "Pair again" : "Pair TV"}
        </ButtonItem>
      </PanelSectionRow>
      {tv?.enabled && (
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={tv.busy} onClick={() => { void run(testTv); }}>
            {tv.busy ? "Waking TV…" : "Wake TV now"}
          </ButtonItem>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

function SetupSection({ tick }: { tick: number }) {
  return (
    <>
      <PanelSection title="Setup">
        <AutofixToggle tick={tick} />
        <AutoSwitchToggle tick={tick} />
        <SleepHookToggle tick={tick} />
      </PanelSection>
      <TvSection tick={tick} />
    </>
  );
}

function ToolsSection({ onRefresh }: { onRefresh: () => void }) {
  const [backlight, setBacklight] = useState<BacklightStatus | null>(null);
  const pending = useRef(false);

  const refresh = async () => {
    try {
      setBacklight(await getBacklightStatus());
    } catch (failure) {
      setBacklight({ available: false, off: false, brightness: null, max: null, saved: null, node: null, error: errorText(failure) });
    }
  };

  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      if (!disposed) {
        await refresh();
        timer = setTimeout(tick, 4000);
      }
    };
    void tick();
    return () => { disposed = true; clearTimeout(timer); };
  }, []);

  const toggle = async (value: boolean) => {
    if (pending.current || !backlight?.available) return;
    pending.current = true;
    setBacklight({ ...backlight, off: value });
    try {
      setBacklight(await setBacklightOff(value));
    } catch (failure) {
      setBacklight({ ...backlight, available: false, error: errorText(failure) });
    } finally {
      pending.current = false;
    }
  };

  return (
    <PanelSection title="Tools">
      <PanelSectionRow>
        <ToggleField
          label="Force off internal backlight"
          checked={Boolean(backlight?.off)}
          disabled={!backlight?.available}
          bottomSeparator="none"
          onChange={(value) => { void toggle(value); }}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={onRefresh}>Refresh</ButtonItem>
      </PanelSectionRow>
    </PanelSection>
  );
}

type Page = "main" | "shaders" | "setup";
const pageLabels: Record<Page, string> = { main: "Main", shaders: "Shaders", setup: "Setup" };
let lastPage: Page = "main";

function Content() {
  const [tick, setTick] = useState(0);
  const [page, setPage] = useState<Page>(lastPage);
  const go = (next: Page) => { lastPage = next; setPage(next); };
  return (
    <>
      <PanelSection>
        <Focusable style={{ display: "flex", gap: "4px" }} flow-children="horizontal">
          {(Object.keys(pageLabels) as Page[]).map(p => (
            <DialogButton
              key={p}
              style={{ minWidth: 0, flex: 1, padding: "6px 4px", fontSize: "12px", opacity: page === p ? 1 : 0.55 }}
              onClick={() => go(p)}
            >
              {pageLabels[p]}
            </DialogButton>
          ))}
        </Focusable>
      </PanelSection>
      {page === "main" ? (
        <>
          <StatusSection tick={tick} />
          <ToolsSection onRefresh={() => setTick(value => value + 1)} />
          <VersionRow />
        </>
      ) : page === "shaders" ? (
        <ShadersPage tick={tick} />
      ) : (
        <SetupSection tick={tick} />
      )}
    </>
  );
}

export default definePlugin(() => {
  // Polled, not pushed: the backend holds a notice until Steam is back after a Gamescope restart.
  const timer = setInterval(() => {
    takeNotices().then(
      notices => notices.forEach(body => toaster.toast({ title: "eGPU Helper", body })),
      () => {},
    );
  }, 3000);
  return {
    name: "eGPU Helper",
    content: <Content />,
    icon: <BsGpuCard />,
    onDismount: () => clearInterval(timer),
  };
});
