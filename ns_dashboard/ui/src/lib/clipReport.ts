/* What the page says about the number of clips: before a job (the owner's limit, or none) and after it (the clip
   report of ns_studio/clipper/report.py, which the job's result carries). No React in here: tested with node. */

export interface ClipRow { k: number; title: string; start_s: number; end_s: number; why?: string }
export interface ClipReport { target: number; duration_s: number; kept: ClipRow[]; dropped: ClipRow[]; unused: ClipRow[]; lost_windows: { start_s: number; end_s: number; why: string }[]; framing_notes: Record<string, string> }

/** The limits the Create page offers; 0 = none, the length of the video decides. */
export const CLIP_LIMIT_CHOICES = [0, 3, 5, 10, 20, 40] as const;
/** `max_clips` of POST /jobs/clip. */
export const clipLimit = (n: number): number | null => (n > 0 ? n : null);
export const clipCountWords = (n: number): string => (n > 0 ? `${n} at most` : "As many as the video is good for");

const clock = (s: number) => { const n = Math.floor(s); const p = (x: number) => String(x).padStart(2, "0"); return `${Math.floor(n / 3600)}:${p(Math.floor((n % 3600) / 60))}:${p(n % 60)}`; };

/** One line on what was made and one for each moment that was left out; null for a job from before there was a report. */
export function clipReportWords(r: Partial<ClipReport> | null | undefined): { made: string; left: string[] } | null {
  if (!r || !Array.isArray(r.kept) || typeof r.target !== "number") return null;
  return {
    made: `${r.kept.length} of ${r.target} clips made`,
    left: [
      ...(r.dropped || []).map((d) => `${clock(d.start_s)} to ${clock(d.end_s)}, ${d.title}: ${d.why || "left out"}`),
      ...(r.lost_windows || []).map((w) => `${clock(w.start_s)} to ${clock(w.end_s)} was not searched: ${w.why}`),
    ],
  };
}
