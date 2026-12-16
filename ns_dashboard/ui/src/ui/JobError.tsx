/* A failed job: the red card with the code, what to do (result.error.hint) and a Diagnostics button. */
import { useState } from "react";
import { api } from "../lib/api";
import { useApp } from "../lib/app";
import { stoppedAt } from "../lib/format";
import { errorDetail, jobErrorView, retryView } from "../lib/jobWords";
import type { Job } from "../lib/types";
import { Button, Icon } from "../components/ref12";

/** What a Retry will make, from the job it queued (`params.count` videos, the first one continued when `resume_job_id` is set): a request for several videos also gets the ones it had not started. */
function retryWords(p?: { count?: number; resume_job_id?: string | null }, kind = "run"): string {
  if (kind === "clip") return "Making the clips again from the same video";
  const n = Math.max(1, Number(p?.count) || 1); const more = n - 1;
  if (!p?.resume_job_id) return `Making the ${n} ${n === 1 ? "video" : "videos"} that request still owed`;
  return more > 0 ? `Continuing from where it stopped, then making ${more} more ${more === 1 ? "video" : "videos"} of that request` : "Continuing from where it stopped";
}

/** The whole path of the failed run's job folder (`<home>\data\jobs\<id>`, the folder's own files and the
 *  stage records; the log lines are in `<home>\logs`), written with the separator the home itself uses. Without a
 *  known home, what the folder is called under it. */
export function logWhere(home: string | null | undefined, id: string): string {
  if (!home) return `data/jobs/${id}`;
  const sep = home.includes("\\") ? "\\" : "/"; const root = home.replace(/[\\/]+$/, "");
  return `${root}${sep}data${sep}jobs${sep}${id} (log lines: ${root}${sep}logs)`;
}

export function JobError({ j }: { j: Job }) {
  const { toast, refresh, status } = useApp(); const [busy, setBusy] = useState(false); const [resuming, setResuming] = useState(false);
  const { code, explain, hint } = jobErrorView(j);
  const studioIds: string[] = [...(j.result?.studio_job_ids || []), ...(j.result?.studio_job_id ? [j.result.studio_job_id] : [])];
  const report = async () => { setBusy(true); try { const r = await api.post("/diagnostics"); toast(`Report saved to ${r?.path || "your Desktop"}`, "ok"); } catch (e: any) { toast(e.message, "bad"); } setBusy(false); };
  /** A story job that stopped late (voice, clips, render) continues from that stage: same story, nothing written again. */
  const { can: canResume, label: retryLabel } = retryView(j); const detail = errorDetail(j);
  const resume = async () => { setResuming(true); try { const r = await api.post(`/jobs/${encodeURIComponent(j.job_id)}/resume`); toast(`${retryWords(r?.params, j.kind)}. Follow it in the Queue`, "ok"); refresh(); } catch (e: any) { toast(e.message, "bad"); } setResuming(false); };
  return (
    <div role="alert" className="mt-2 flex flex-col gap-2 rounded-ds-md bg-ds-danger-soft px-3 py-3 text-ds-sm">
      <p className="flex items-start gap-2 font-semibold"><Icon name="alert" size={16} className="mt-0.5 shrink-0 text-ds-danger" />{stoppedAt(j.stage)}{code ? <span className="font-mono text-ds-2xs">{code}</span> : null}</p>
      {explain && <p className="text-ds-text-2">{explain}</p>}
      {j.message && <p className={explain ? "break-words rounded-ds-sm bg-ds-surface px-2 py-1 font-mono text-ds-2xs text-ds-text-2" : "text-ds-text-2"}>{j.message}</p>}
      {hint && <p><span className="font-semibold">What to do: </span>{hint}</p>}
      {detail && <p className="break-words rounded-ds-sm bg-ds-surface px-2 py-1 font-mono text-ds-2xs text-ds-text-2"><span className="font-sans font-semibold">Details: </span>{detail}</p>}
      {studioIds.length > 0 && <p className="break-all text-ds-2xs text-ds-muted">Logs of the failed run: <span className="font-mono">{logWhere(status?.disk?.home, studioIds[studioIds.length - 1])}</span></p>}
      <div className="flex flex-wrap items-center gap-2">
        {canResume && <Button size="sm" variant="soft" leadingIcon="refresh" disabled={resuming} onClick={resume}>{resuming ? "Starting" : retryLabel}</Button>}
        <Button size="sm" variant="soft" leadingIcon="archive" disabled={busy} onClick={report}>Make a diagnostics report</Button>
      </div>
    </div>
  );
}
