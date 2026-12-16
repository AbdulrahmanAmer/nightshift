import { createContext, useCallback, useContext, useEffect, useMemo, useReducer, useRef, useState, type ReactNode } from "react";
import { api } from "./api";
import { store } from "./format";
import { parseHash } from "./route";
import { effectiveChoice, loadChoice, saveChoice, type ChoiceStorage } from "./channelChoice";
import { errorWords, loadReduce, type LoadEvent, type LoadState } from "./loadState";
import type { Status } from "./types";

export type Theme = "light" | "dark" | "soft";
export type Toast = { id: number; text: string; tone?: "ok" | "bad" | "warn" };
export type ConfirmReq = { title: string; body?: string; ok?: string; danger?: boolean; input?: { label: string; placeholder?: string }; /** A second choice next to OK; picking it resolves to "alt". */ alt?: string; resolve: (v: string | boolean | null) => void };

interface AppCtx {
  status: Status | null; demo: boolean; /** The engine stopped answering after it had answered before: show it and keep retrying. */ offline: boolean; refresh: () => Promise<void>;
  toast: (text: string, tone?: Toast["tone"]) => void; toasts: Toast[];
  confirm: (r: Omit<ConfirmReq, "resolve">) => Promise<string | boolean | null>; confirmReq: ConfirmReq | null; closeConfirm: (v: string | boolean | null) => void;
  route: { name: string; query: URLSearchParams }; go: (hash: string) => void;
  askOpen: boolean; setAskOpen: (v: boolean) => void; askContext: Record<string, unknown>; ask: (ctx?: Record<string, unknown>, prompt?: string, openDrawer?: boolean) => void; askPrompt: string | null; clearAskPrompt: () => void;
  theme: Theme; setTheme: (t: Theme) => void;
  channelName: (slug?: string | null) => string;
  /** The channel the owner works on (the switch in the top bar), as a slug; "" is All channels. Every page follows it. */
  channel: string; setChannel: (slug: string) => void;
  /** The name chosen in the setup window (config/ui_prefs.json), or null. */
  ownerName: string | null;
}
const Ctx = createContext<AppCtx>(null as unknown as AppCtx);
export const useApp = () => useContext(Ctx);

const parseCurrent = () => parseHash(location.hash);
/** The browser's storage, reached only inside the calls (a blocked storage then costs the kept choice, never the page). */
const choiceStore: ChoiceStorage = { getItem: (k) => localStorage.getItem(k), setItem: (k, v) => localStorage.setItem(k, v), removeItem: (k) => localStorage.removeItem(k) };

export function AppProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<Status | null>(null);
  const [demo, setDemo] = useState(false);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [confirmReq, setConfirmReq] = useState<ConfirmReq | null>(null);
  const [route, setRoute] = useState(parseCurrent);
  const [askOpen, setAskOpen] = useState(false);
  const [askContext, setAskContext] = useState<Record<string, unknown>>({});
  const [askPrompt, setAskPrompt] = useState<string | null>(null);
  const [ownerName, setOwnerName] = useState<string | null>(null);
  const [theme, setThemeState] = useState<Theme>(() => store.get<Theme | null>("ns-theme", null) ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
  const tid = useRef(0);
  const [keptChannel, setKeptChannel] = useState(() => loadChoice(choiceStore));

  const lastStatus = useRef("");
  const [offline, setOffline] = useState(false);
  // Only publish a new status when something changed, so neither the demo poll nor the 2 s heartbeat re-renders every page.
  const publish = useCallback((s: Status) => { const key = JSON.stringify(s); if (key !== lastStatus.current) { lastStatus.current = key; setStatus(s); } }, []);
  /** One status call; true when the engine answered. A failure keeps the last status (never swaps in sample data). */
  const poll = useCallback(async () => {
    try { publish(await api.status()); setDemo(api.demo); setOffline(false); return true; }
    catch { setOffline(true); return false; }
  }, [publish]);
  const refresh = useCallback(async () => { await poll(); }, [poll]);
  const toast = useCallback((text: string, tone?: Toast["tone"]) => {
    const id = ++tid.current; setToasts((t) => [...t, { id, text, tone }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 4200);
  }, []);
  // Supervisor events the dashboard stream keeps as their own kind (F-D2): the weekly update check found a newer version, the nightly run finished.
  // The supervisor wraps every event as {ts, kind, data}, so the fields these toasts read sit under payload.data.
  const notifyUpdate = useCallback((p: { update_available?: boolean; latest?: string; current?: string } | null) => {
    if (p?.update_available && p.latest) toast(`Version ${p.latest} is available${p.current ? ` (you have ${p.current})` : ""}. Open Settings, Updates`, "ok");
  }, [toast]);
  const notifyRun = useCallback((p: { event?: string } | null) => {
    if (p?.event === "finished") toast("The nightly run has finished. See the Queue", "ok");
  }, [toast]);
  const confirm = useCallback((r: Omit<ConfirmReq, "resolve">) => new Promise<string | boolean | null>((resolve) => setConfirmReq({ ...r, resolve })), []);
  const closeConfirm = useCallback((v: string | boolean | null) => { setConfirmReq((c) => { c?.resolve(v); return null; }); }, []);
  const go = useCallback((hash: string) => { location.hash = hash; }, []);
  // openDrawer=false hands the prompt to the Assistant page instead (the top bar search routes there).
  const ask = useCallback((ctx?: Record<string, unknown>, prompt?: string, openDrawer = true) => { setAskContext(ctx || {}); if (prompt) setAskPrompt(prompt); if (openDrawer) setAskOpen(true); }, []);
  const setTheme = useCallback((t: Theme) => { setThemeState(t); store.set("ns-theme", t); }, []);
  const setChannel = useCallback((slug: string) => { setKeptChannel(slug); saveChoice(choiceStore, slug); }, []);
  // The kept choice is checked against the channels each time and never rewritten: while the status loads, or a load failed and kept the old one, the choice stays.
  const channel = effectiveChoice(keptChannel, status?.channels ?? null);
  const channelName = useCallback((slug?: string | null) => status?.channels?.find((c) => c.slug === slug)?.display_name || slug || "", [status]);

  // First start: the setup window's choices (config/ui_prefs.json, served with /settings). The name is shown in the greeting; the
  // theme is applied only while this browser has no saved choice, and is saved then, so a later pick in Settings always wins.
  useEffect(() => {
    api.get("/settings").then((s: { owner_name?: string | null; ui_theme?: Theme | null }) => {
      if (s?.owner_name) setOwnerName(s.owner_name);
      if (s?.ui_theme && store.get<Theme | null>("ns-theme", null) === null) setTheme(s.ui_theme);
    }).catch(() => { /* demo data or no settings yet */ });
  }, [setTheme]);
  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);
  useEffect(() => { const on = () => setRoute(parseCurrent()); addEventListener("hashchange", on); return () => removeEventListener("hashchange", on); }, []);
  useEffect(() => {
    let es: EventSource | null = null; let timer = 0; let stopped = false; let fails = 0;
    // Poll every 10 s (1.5 s for the demo); after a failure retry with backoff (2, 4, 8 ... up to 30 s) instead of giving up.
    const tick = async () => {
      const visible = document.visibilityState === "visible";
      if (visible || fails > 0) fails = (await poll()) ? 0 : fails + 1;
      if (!stopped) timer = window.setTimeout(tick, api.demo ? 1500 : fails ? Math.min(30000, 1000 * 2 ** Math.min(fails, 5)) : 10000);
    };
    poll().then((ok) => {
      if (stopped) return;
      fails = ok ? 0 : 1;
      if (!api.demo && "EventSource" in window) {
        try { es = new EventSource("/api/events"); es.onmessage = (ev) => { try { const m = JSON.parse(ev.data); if (m.kind === "status") { publish(m.payload); setOffline(false); fails = 0; } else if (m.kind === "update") notifyUpdate(m.payload?.data); else if (m.kind === "run") notifyRun(m.payload?.data); } catch { /* ignore */ } }; } catch { /* polling covers it */ }
      }
      timer = window.setTimeout(tick, api.demo ? 1500 : fails ? 2000 : 10000);
    });
    return () => { stopped = true; es?.close(); clearTimeout(timer); };
  }, [poll, publish, notifyUpdate, notifyRun]);

  const value = useMemo<AppCtx>(() => ({ status, demo, offline, refresh, toast, toasts, confirm, confirmReq, closeConfirm, route, go, askOpen, setAskOpen, askContext, ask, askPrompt, clearAskPrompt: () => setAskPrompt(null), theme, setTheme, channelName, channel, setChannel, ownerName }),
    [status, demo, offline, refresh, toast, toasts, confirm, confirmReq, closeConfirm, route, go, askOpen, askContext, ask, askPrompt, theme, setTheme, channelName, channel, setChannel, ownerName]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** Fetch helper for pages: loads on mount and whenever deps change; reload() re-runs it. A failed load keeps the last good data and sets `error`
 *  (plain words, with the server's hint); pages show it with <LoadFailure/> and never as an empty list. `scope` names what the data is for
 *  (a tab, a search): when it changes the old data is dropped, so a failed load never shows another tab's list. */
export function useLoad<T>(fn: () => Promise<T>, deps: unknown[], fallback: T, scope = "") {
  const [s, dispatch] = useReducer(loadReduce as (s: LoadState<T>, e: LoadEvent<T>) => LoadState<T>, { data: fallback, error: null, loading: true, scope });
  const [n, setN] = useState(0);
  useEffect(() => {
    let live = true; dispatch({ type: "start", scope, fallback });
    fn().then((d) => { if (live) dispatch({ type: "ok", data: d }); }).catch((e) => { if (live) dispatch({ type: "fail", error: errorWords(e) }); });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, n, scope]);
  const setData = useCallback((data: T | ((d: T) => T)) => dispatch({ type: "set", data }), []);
  return { data: s.data, setData, loading: s.loading, error: s.error, reload: () => setN((x) => x + 1) };
}
