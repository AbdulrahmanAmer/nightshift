/* One `voice` job of the engine (a sample to hear, a designed or a cloned voice), followed by the part of the page that asked for it.
   The graphics card does one thing at a time, so a voice may wait behind a video: the page says what it waits for and offers Cancel. */
import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { jobNow } from "./jobWords";
import type { ChannelProfile, Job } from "./types";

/** The job was cancelled (here, in the Queue, or by asking for another sample): nothing went wrong. */
export class VoiceStopped extends Error { constructor() { super("Stopped"); } }
/** The job failed; `job` carries its code and hint. */
export class VoiceFailed extends Error { constructor(readonly job: Job) { super(job.message); } }

/** The narrator a channel is set to, as the studio reads it (ns_common/voice_files.py `narrator`): an own voice by its name, never by the built-in one chosen before it; null when none is picked. */
export const narratorOf = (v: Pick<ChannelProfile["voice"], "mode" | "speaker" | "name">): string | null => (v.mode === "preset" ? v.speaker || "Ryan" : v.name || null);

/** What the job does now, in a few words: "Waiting for the graphics card (held by a video job)", "Making the voice Deep". */
export function voiceJobWords(j: Pick<Job, "status" | "stage" | "message" | "schedule_at" | "cancel_requested">): string {
  const now = jobNow(j, null);
  if (now.cancelling) return "Stopping";
  if (now.state === "gpu_wait") return now.note ? `Waiting for the graphics card (${now.note.charAt(0).toLowerCase()}${now.note.slice(1)})` : "Waiting for the graphics card";
  if (j.status === "queued") return (j.message || "").startsWith("Waiting") ? j.message : "Waiting to start";
  return j.message || "Working";
}

export function useVoiceJob() {
  const [job, setJob] = useState<Job | null>(null); const [waiting, setWaiting] = useState(false);
  const id = useRef<string | null>(null); const stop = useRef(false); const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const tellStop = async () => { if (id.current) await api.post(`/jobs/${encodeURIComponent(id.current)}/cancel`).catch(() => {}); };

  const track = async (jobId: string): Promise<Job> => {
    id.current = jobId;
    if (stop.current) await tellStop(); // Cancel was pressed before the engine had answered with the job
    try {
      for (;;) {
        if (!alive.current) throw new VoiceStopped();
        let j: Job | null = null;
        try { j = await api.get<Job>(`/jobs/${encodeURIComponent(jobId)}`); }
        catch (e) { if (e instanceof ApiError && e.code === "not_found") throw e; /* else the engine is busy for a moment: ask again */ }
        if (j?.status === "done") return j;
        if (j?.status === "cancelled") throw new VoiceStopped();
        if (j?.status === "failed") throw new VoiceFailed(j);
        if (j && alive.current) setJob(j);
        await new Promise((r) => setTimeout(r, 1000));
      }
    } finally { id.current = null; if (alive.current) setJob(null); }
  };
  const during = async <T,>(what: () => Promise<T>): Promise<T> => {
    stop.current = false; setWaiting(true);
    try { return await what(); } finally { if (alive.current) setWaiting(false); }
  };
  return {
    job, waiting,
    /** Follow a job until it is done; throws VoiceStopped or VoiceFailed. */
    follow: (jobId: string) => during(() => track(jobId)),
    /** The sound of `voice` saying `text`: the kept sample, or the one a job speaks now. */
    hear: (voice: string, text: string, speed = 1) => during(async () => {
      for (let k = 0; k < 2; k++) {
        const got = await api.voicePreview(voice, text, speed);
        if (typeof got === "string") return got;
        await track(got.job_id);
      }
      const got = await api.voicePreview(voice, text, speed);
      if (typeof got === "string") return got;
      throw new Error("The sample was made but could not be read. Try again");
    }),
    cancel: async () => { stop.current = true; await tellStop(); },
  };
}
