/* A load that failed: what could not be read, why, and Try again. With `kept` the list beside it is the last one that loaded.
   Renders nothing while the load has no error, so a page can put it next to any useLoad result. */
import { cx } from "./kit";
import { Button, Icon } from "../components/ref12";

export function LoadFailure({ what, load, kept, className }: { what: string; load: { error: string | null; loading: boolean; reload: () => void }; kept?: boolean; className?: string }) {
  if (!load.error) return null;
  return (
    <div role="alert" className={cx("flex flex-wrap items-center gap-x-3 gap-y-2 rounded-ds-md bg-ds-danger-soft px-3 py-3 text-ds-sm", className)}>
      <Icon name="alert" size={16} className="shrink-0 text-ds-danger" />
      <p className="min-w-0 flex-1"><span className="font-semibold">Could not load {what}.</span> <span className="text-ds-text-2">{load.error}{kept ? ". Showing what loaded before" : ""}</span></p>
      <Button size="sm" variant="soft" leadingIcon="refresh" onClick={load.reload}>Try again</Button>
    </div>
  );
}
