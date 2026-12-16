/* What a job row says it is doing, in the owner's words (Create's Working now, Queue's Render jobs). Plain functions: the pages only show the answer. */
import { fmtWhen, plural, stageWords } from "./format";

/** "dashboard:preview-12" -> "a voice sample", "studio:..." -> "a video job", "code" -> "Nightshift Code": the program that holds the graphics card, never an internal id. */
export const ownerWords = (o: string) => (o.startsWith("studio:") ? "a video job" : o.startsWith("dashboard:preview") || o.startsWith("dashboard:voice") ? "a voice sample" : o.startsWith("dashboard") ? "the dashboard" : /code/i.test(o) ? "Nightshift Code" : o);

export interface JobNow {
  state: "scheduled" | "queued" | "cancelling" | "gpu_wait" | "working";
  label: string;
  /** True once the owner asked to cancel a running job: the Cancel button is done, the row says "Stopping". */
  cancelling: boolean;
  note?: string;
}
/** `waiting_for` (what holds a job that waits for the card) and `waiting_since` come from the server; a server that does not send them is read from the message, as before. */
interface JobLike { status: string; stage: string | null; message: string; schedule_at: string | null; cancel_requested?: boolean; waiting_for?: string | null; waiting_since?: string | null }

/** How long ago `since` was, in words ("less than a minute", "12 minutes", "1 hour 5 minutes"); "" when the time is missing or not a time. */
export function sinceWords(since: string | null | undefined, now: number): string {
  const t = since ? new Date(since).getTime() : NaN; if (isNaN(t)) return "";
  const m = Math.max(0, Math.floor((now - t) / 60000)); if (m < 1) return "less than a minute";
  const h = Math.floor(m / 60); const r = m % 60;
  return h ? `${plural(h, "hour")}${r ? ` ${plural(r, "minute")}` : ""}` : plural(m, "minute");
}

/** The worker's message while it waits for the graphics card (ns_dashboard/jobs.py `make_gpu_gate`): `Waiting for GPU (held by <owner>)`, with no `(i/n)`, so the job has no stage. */
const GPU_WAIT = /^Waiting for GPU(?: \(held by (.+)\))?$/;

/** What the job is doing now. `lastStage` is the last stage the page saw it in: Cancel and the wait replace the server's message, which then names no stage. */
export function jobNow(j: JobLike, lastStage: string | null, now: number = Date.now()): JobNow {
  if (j.status === "running" && j.cancel_requested) {
    const stage = j.stage || lastStage;
    return { state: "cancelling", label: stage ? `Stopping after ${stageWords(stage).toLowerCase()}` : "Stopping after the current stage", cancelling: true, note: "It stops when this stage ends, which can take a while" };
  }
  if (j.status === "queued") {
    if (j.schedule_at && new Date(j.schedule_at).getTime() > Date.now()) return { state: "scheduled", label: `Scheduled for ${fmtWhen(j.schedule_at)}`, cancelling: false };
    return { state: "queued", label: "Waiting for the engine", cancelling: false };
  }
  // The server says what holds the job and since when; without those fields the words of the message are read, as before.
  const said = j.status === "running" && !j.stage ? GPU_WAIT.exec(j.message || "") : null;
  const holder = j.status === "running" ? j.waiting_for || said?.[1] || null : null;
  if (holder || said) {
    const long = sinceWords(j.waiting_since, now);
    return { state: "gpu_wait", label: "Waiting for the GPU", cancelling: false, ...(holder ? { note: `Held by ${ownerWords(holder)}${long ? ` for ${long}` : ""}` } : long ? { note: `Waiting for ${long}` } : {}) };
  }
  return { state: "working", label: stageWords(j.stage), cancelling: false };
}

export interface JobErrorView { code: string | null; /** Why the text below is what it is, for the two failures the engine did not name (job_failed, unavailable). */ explain: string | null; hint: string | null }
/** The parts of a failed job's card. The code is always shown (job_failed is the one a person quotes when asking for help); the engine's own hint is shown as it is, and
 *  a failure with no code of its own (job_failed: an exception nobody expected) gets one true sentence about what to do. Nothing is made up about the cause. */
export function jobErrorView(j: { result?: { error?: { code?: string; hint?: string | null } } | null }): JobErrorView {
  const e = j.result?.error; const code = e?.code || null;
  const explain = code === "job_failed" ? "Nightshift did not expect this error. This is exactly what it reported" : code === "unavailable" ? "A part Nightshift needs is not available in this install" : null;
  const hint = e?.hint || (explain ? "Make a diagnostics report with the button below and keep it with the text above" : null);
  return { code, explain, hint };
}

/** The raw type and text of an exception nobody expected (`result.error.detail`, 09-08): shown small under the sentence the server wrote, never instead of it. */
export const errorDetail = (j: { result?: { error?: { detail?: string | null } } | null }): string | null => { const d = j.result?.error?.detail; return typeof d === "string" && d.trim() ? d : null; };

/** The "try again" a failed job offers: a story job continues from its stage once it has announced a studio job; a clip job (upload or link) is made again from the start, and the server says so when its upload is gone. */
export function retryView(j: { kind: string; result?: { studio_job_ids?: string[]; [k: string]: any } | null }): { can: boolean; label: string } {
  if (j.kind === "clip") return { can: true, label: "Try again" };
  return { can: j.kind === "run" && (j.result?.studio_job_ids || []).length > 0, label: "Retry from where it stopped" };
}

/** The jobs worth telling the owner about: the finished and stopped ones the server has not marked dismissed (`dismissed_at`, set by POST /jobs/{id}/dismiss: one list for the Queue, the bell and Create's Earlier).
 *  `legacyHidden` is what this browser hid before the server kept it (localStorage `ns-dismissed-events`): still hidden, never written again. */
export const visibleEvents = <J extends { job_id: string; status: string; dismissed_at?: string | null }>(jobs: J[], legacyHidden: string[] = []): J[] =>
  jobs.filter((j) => !["queued", "running"].includes(j.status) && !j.dismissed_at && !legacyHidden.includes(j.job_id));

/** The line a job goes by in every list (Job events, Create, the bell, Render jobs): its own title, else words for what the kind of job does. No kind is "a story video" by default. */
export function jobTitle(j: { kind: string; channel: string | null; params?: { title?: string; [k: string]: any } | null; title?: string }, channelName: (s?: string | null) => string): string {
  const p = j.params ?? {}; const title = p.title ?? j.title;
  switch (j.kind) {
    case "apply_voice": return p.name ? `Making the voice ${p.name}` : "Making the setup voice";
    case "clip": return title ? `Clips from ${title}` : `Clips for ${channelName(j.channel)}`;
    case "verify": return p.quick === true ? "Quick self-check" : p.quick === false ? "Full self-check" : "Self-check";
    case "learn": return p.filename ? `Reading the results file ${p.filename}` : "Reading the results file";
    case "series_part": return title || `A series part for ${channelName(j.channel)}`;
    default: return title || `Story video for ${channelName(j.channel)}`;
  }
}
