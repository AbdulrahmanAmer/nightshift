/* A voice that is being spoken or made: what it waits for or does, how far it is, and Cancel. */
import { voiceJobWords, type useVoiceJob } from "../lib/voiceJob";
import { Button, ProgressBar } from "../components/ref12";

export function VoiceJobNote({ of, label }: { of: ReturnType<typeof useVoiceJob>; label: string }) {
  if (!of.waiting) return null;
  return (
    <div role="status" className="flex flex-wrap items-center gap-3 text-ds-xs text-ds-muted">
      <span className="min-w-0 flex-1">{of.job ? voiceJobWords(of.job) : "Asking the engine"}</span>
      <ProgressBar value={of.job?.progress ?? 0} label={label} className="w-24" />
      <Button size="sm" variant="ghost" disabled={!!of.job?.cancel_requested} onClick={of.cancel}>Cancel</Button>
    </div>
  );
}
