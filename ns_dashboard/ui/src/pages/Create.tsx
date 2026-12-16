/* Create: a six-step wizard in one card (StepRail + IntakeStepper), with the job cards beside it.
     6 columns  wizard x4 | working now x2, earlier x2 (stacked)
                finished clips x6
   Same fields and calls as before: POST /jobs/run {channel, format}; POST /jobs/clip as an upload (FormData) or JSON
   with a link, with channel, template, max_clips, min_s, max_s, caption_style, rights_confirmed. Polling unchanged. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useApp, useLoad } from "../lib/app";
import { api } from "../lib/api";
import { jobNow } from "../lib/jobWords";
import { capList, cutNote, emptyList, type Listed, moreWords, SERVER_CAPS } from "../lib/limits";
import { JobError } from "../ui/JobError";
import { LoadFailure } from "../ui/LoadFailure";
import { dayInline, doneWords, fmtClock, fmtDur, fmtWhen, POOL_LABELS, stageWords, stoppedAt, stagesOf, store } from "../lib/format";
import type { ChannelSummary, Idea, Job, Output, Template } from "../lib/types";
import { CLIP_LIMIT_CHOICES, clipCountWords, clipLimit, clipReportWords, type ClipReport } from "../lib/clipReport";
import { CLIP_LIMITS, clearDraft, dayOffsetOf, emptyDraft, hasEntries, isoDayOf, loadDraft, saveDraft, type CreateDraft, type DraftStorage } from "../lib/createDraft";
import { cx } from "../ui/kit";
import { LayoutDiagram } from "../visuals/charts";
import {
  AppGrid, Badge, Button, Card, CardHeader, Checkbox, ChoiceChip, DashGrid, DropTile, EmptyState, Field, Icon, Input, IntakeStepper,
  LinkButton, MetaItem, NotificationItem, ProgressBar, SegmentedControl, Select, SPAN, StatusDot, StepRail, TextArea, TimeChip, type SegmentOption,
} from "../components/ref12";
import { followSwitch, startChannel } from "../lib/channelChoice";
import { Poster, jobTitle } from "./Queue";

type Kind = "story" | "clips";
const STEPS: Record<Kind, { title: string; sub: string }[]> = {
  story: [{ title: "What to make", sub: "A story or clips" }, { title: "Format", sub: "Full video or one Short" }, { title: "Channel and idea", sub: "Who it is for" }, { title: "Voice", sub: "The narrator" }, { title: "When", sub: "Now or at a time" }, { title: "Review", sub: "Check and start" }],
  clips: [{ title: "What to make", sub: "A story or clips" }, { title: "Layout", sub: "How clips are framed" }, { title: "Your video", sub: "File or link" }, { title: "Options", sub: "Count, length, captions" }, { title: "When", sub: "Now or at a time" }, { title: "Review", sub: "Rights and start" }],
};
const isClipChannel = (c: ChannelSummary) => /stream|clip|podcast/i.test(c.niche || "");
/** The browser's storage, reached only inside the calls (a blocked storage then costs the draft, never the page). */
const ls: DraftStorage = { getItem: (k) => localStorage.getItem(k), setItem: (k, v) => localStorage.setItem(k, v), removeItem: (k) => localStorage.removeItem(k) };
const voiceOf = (c?: ChannelSummary) => (!c ? "" : typeof c.voice === "string" ? c.voice : c.voice?.name || c.voice?.speaker || "Built-in voice");

export default function Create() {
  const { status, route, toast, refresh, channelName, channel: chosen } = useApp();
  const chans = status?.channels || [];
  const [kind, setKind] = useState<Kind>((route.query.get("kind") as Kind) || store.get<Kind>("ns-create-kind", "story"));
  // What the owner typed and chose before leaving or reloading this page (lib/createDraft.ts); the link's own channel and format win.
  const [kept] = useState(() => ({ story: loadDraft(ls, "story"), clips: loadDraft(ls, "clips") }));
  const draft0 = kept[kind];
  const jobs = useLoad<Listed<Job>>(() => api.list<Job>("/jobs"), [], emptyList<Job>());
  const clips = useLoad<Output[]>(() => api.get("/outputs?status=pending"), [], []);
  const running = jobs.data.filter((j) => ["queued", "running"].includes(j.status));
  useEffect(() => {
    const t = setInterval(() => { jobs.reload(); if (running.length) clips.reload(); }, running.length ? 1500 : 6000);
    return () => clearInterval(t);
  }, [running.length]); // eslint-disable-line react-hooks/exhaustive-deps
  const cancel = async (id: string) => { try { await api.post(`/jobs/${encodeURIComponent(id)}/cancel`); toast("Cancelling", "warn"); jobs.reload(); } catch (e: any) { toast(e.message, "bad"); } };
  const finishedClips = clips.data.filter((o) => o.kind === "clip");
  const [allEarlier, setAllEarlier] = useState(false);
  const { shown: earlier, more: earlierMore } = capList(jobs.data.filter((j) => !["queued", "running"].includes(j.status) && !j.dismissed_at), allEarlier ? Infinity : 6);

  // wizard state: every field from the previous StoryFlow and ClipFlow
  const [step, setStep] = useState(route.query.get("kind") ? Math.max(1, draft0.step) : draft0.step);
  const [reached, setReached] = useState(step);
  // Where the form starts: a link's ?channel=, else the channel chosen in the top bar, else what the form remembered, else the first active one (as before).
  const [storyChannel, setStoryChannel] = useState(() => startChannel({ link: route.query.get("channel"), chosen, remembered: kept.story.channel, fallback: chans.find((c) => c.status === "active")?.slug || chans[0]?.slug || "" }));
  const [format, setFormat] = useState<"master_first" | "shorts_only">(route.query.get("format") ? (route.query.get("format") === "shorts_only" ? "shorts_only" : "master_first") : kept.story.format);
  const [busy, setBusy] = useState(false);
  // "Use my own story text": when the box holds text, the job is made from it (POST /jobs/run script, script_title) and the model writes nothing.
  const [ownTitle, setOwnTitle] = useState(kept.story.title); const [ownText, setOwnText] = useState(kept.story.text);
  const ownWords = ownText.trim() ? ownText.trim().split(/\s+/).length : 0;
  const templates = useLoad<Template[]>(() => api.get("/templates"), [], []);
  const [file, setFile] = useState<File | null>(null);
  // A chosen file cannot be kept by the browser: its name is, so the page can ask for it again.
  const [lostFile, setLostFile] = useState<string | null>(kept.clips.fileName);
  const [url, setUrl] = useState(kept.clips.url);
  const [clipChannel, setClipChannel] = useState(() => startChannel({ link: route.query.get("channel"), chosen, remembered: kept.clips.channel, fallback: chans.find(isClipChannel)?.slug || chans[0]?.slug || "" }));
  const [template, setTemplate] = useState(kept.clips.template);
  const [maxClips, setMaxClips] = useState(kept.clips.maxClips); const [minS, setMinS] = useState(kept.clips.minS); const [maxS, setMaxS] = useState(kept.clips.maxS);
  // "" = Automatic: nothing is sent and the Clipper picks a look per clip from the channel's caption styles.
  const [caption, setCaption] = useState(kept.clips.caption);
  const [rights, setRights] = useState(false);
  const [upload, setUpload] = useState<number | null>(null);
  // When: "now" sends schedule_at null; "later" sends the picked local time as an ISO instant (UTC, with Z).
  const [whenMode, setWhenMode] = useState<"now" | "later">(draft0.whenMode);
  const [dayOff, setDayOff] = useState(() => (draft0.whenMode === "later" ? dayOffsetOf(draft0.whenDay, new Date()) ?? 0 : new Date().getHours() === 23 ? 1 : 0));
  const [time, setTime] = useState(() => (draft0.whenMode === "later" && draft0.whenTime ? draft0.whenTime : nextHour()));
  const pickedAt = whenMode === "later" ? localTime(dayOff, time) : null;
  const pastPick = whenMode === "later" && (!pickedAt || pickedAt.getTime() <= Date.now() + 60_000);
  const scheduleIso = pickedAt && !pastPick ? pickedAt.toISOString() : null;
  const hasSource = !!file || /^https?:\/\/\S+\.\S+/.test(url.trim());
  const channel = kind === "story" ? storyChannel : clipChannel;
  // The draft of the kind on screen, written on every change (the file itself is not kept, only its name) and read again when the page opens.
  const whenDay = whenMode === "later" ? isoDayOf(plusDays(new Date(), dayOff)) : "";
  const draftNow: CreateDraft = { ...emptyDraft(kind), step, whenMode, whenDay, whenTime: whenMode === "later" ? time : "",
    ...(kind === "story" ? { channel: storyChannel, format, title: ownTitle, text: ownText } : { channel: clipChannel, template, url, maxClips, minS, maxS, caption, fileName: file ? file.name : lostFile }) };
  const draftKey = JSON.stringify(draftNow);
  useEffect(() => { saveDraft(ls, kind, draftNow); }, [kind, draftKey]); // eslint-disable-line react-hooks/exhaustive-deps
  // The channels arrive after the page opens on a reload: the chosen one, else the first active one, is the default until the owner picks.
  // A channel the status does not list (a kept choice or draft of a channel that was deleted) is replaced the same way, so nothing is started on it.
  useEffect(() => {
    const gone = (slug: string) => !slug || (chans.length > 0 && !chans.some((c) => c.slug === slug));
    if (gone(storyChannel)) setStoryChannel(chosen || chans.find((c) => c.status === "active")?.slug || chans[0]?.slug || "");
    if (gone(clipChannel)) setClipChannel(chosen || chans.find(isClipChannel)?.slug || chans[0]?.slug || "");
  }, [chans.length]); // eslint-disable-line react-hooks/exhaustive-deps
  // The top bar's switch moves the form's channel (nothing else the owner typed). A pick in the form's own step stands until the switch is changed again.
  // Not on the first render: the form has just started where startChannel put it (a link's channel wins).
  const seenChoice = useRef(chosen);
  useEffect(() => {
    if (seenChoice.current === chosen) return;
    seenChoice.current = chosen;
    setStoryChannel((c) => followSwitch(chosen, c)); setClipChannel((c) => followSwitch(chosen, c));
  }, [chosen]);
  /** The owner clears what they typed and chose for this kind of job: back to the first step with the defaults. */
  const clearEntries = () => {
    const e = emptyDraft(kind);
    if (kind === "story") { setOwnTitle(""); setOwnText(""); setFormat(e.format); }
    else { setFile(null); setLostFile(null); setUrl(""); setTemplate(e.template); setMaxClips(e.maxClips); setMinS(e.minS); setMaxS(e.maxS); setCaption(""); setRights(false); }
    setWhenMode("now"); setStep(0); setReached(0); clearDraft(ls, kind);
  };

  const pick = (k: Kind) => { setKind(k); store.set("ns-create-kind", k); };
  const go = (i: number) => { const n = Math.max(0, Math.min(5, i)); setStep(n); setReached((r) => Math.max(r, n)); };
  const canNext = step === 2 ? (kind === "story" ? !!storyChannel : hasSource && !!clipChannel) : step === 4 ? !pastPick : true;
  const started = () => { toast(scheduleIso ? `Scheduled for ${fmtWhen(scheduleIso)}. You can leave this page` : "Started. You can leave this page", "ok"); setWhenMode("now"); jobs.reload(); refresh(); go(0); setReached(0); clearDraft(ls, kind); };

  const startStory = async () => { setBusy(true); try { await api.post("/jobs/run", { channel: storyChannel, format, schedule_at: scheduleIso, ...(ownText.trim() ? { script: ownText.trim(), script_title: ownTitle.trim() || null } : {}) }); setOwnText(""); setOwnTitle(""); started(); } catch (e: any) { toast(e.message, "bad"); } setBusy(false); };
  const startClips = async () => {
    try {
      if (file) {
        // chunked and resumable like the voice samples (8 MB pieces, then one small request): nothing is spooled to the system drive
        setUpload(0); const up = await api.uploadFile(file, setUpload);
        await api.post("/jobs/clip", { upload_id: up.upload_id, channel: clipChannel, template, max_clips: clipLimit(maxClips), min_s: minS, max_s: maxS, caption_style: caption || null, rights_confirmed: true, schedule_at: scheduleIso }); setFile(null); setLostFile(null);
      } else {
        await api.post("/jobs/clip", { url: url.trim(), channel: clipChannel, template, max_clips: clipLimit(maxClips), min_s: minS, max_s: maxS, caption_style: caption || null, rights_confirmed: true, schedule_at: scheduleIso }); setUrl("");
      }
      setRights(false); started();
    } catch (e: any) { toast(e.message, "bad"); }
    setUpload(null);
  };

  const steps = STEPS[kind];
  const body: ReactNode = (() => {
    if (step === 0) return (
      <AppGrid bare choice label="What to make" apps={[
        { id: "story", icon: "notes", label: "A new story video", caption: "An original story for one of your channels, narrated and edited with footage and captions", selected: kind === "story", onClick: () => pick("story") },
        { id: "clips", icon: "scissors", label: "Clips from my own video", caption: "Drop a stream or podcast, or paste a link. Nightshift finds the best moments", selected: kind === "clips", onClick: () => pick("clips") },
      ]} />
    );
    if (kind === "story") {
      if (step === 1) return (
        <AppGrid bare choice label="Format" apps={[
          { id: "master_first", icon: "monitor", label: "Full video + Shorts", caption: "A 10 to 20 minute story with chapters, plus 4 to 6 Shorts cut from it. About an hour", selected: format === "master_first", onClick: () => setFormat("master_first") },
          { id: "shorts_only", icon: "phone", label: "One Short", caption: "A single short story as a vertical video. A few minutes", selected: format === "shorts_only", onClick: () => setFormat("shorts_only") },
        ]} />
      );
      if (step === 2) return <div className="flex flex-col gap-5"><ChannelPick value={storyChannel} onChange={setStoryChannel} /><IdeasFor channel={storyChannel} /><OwnText title={ownTitle} onTitle={setOwnTitle} text={ownText} onText={setOwnText} words={ownWords} /></div>;
      if (step === 3) return <VoiceStep channel={chans.find((c) => c.slug === storyChannel)} />;
    } else {
      if (step === 1) return (
        <div className="flex flex-col gap-3">
          <LoadFailure what="the layouts" load={templates} kept={templates.data.length > 0} />
          <AppGrid bare choice label="Layout" apps={templates.data.map((t) => ({ id: t.id, icon: "dashboard", art: <LayoutDiagram id={t.id} w={32} h={56} />, label: t.label, selected: template === t.id, onClick: () => setTemplate(t.id) }))} />
          <p className="text-ds-xs text-ds-text-2">{templates.data.find((t) => t.id === template)?.description}</p>
        </div>
      );
      if (step === 2) return (
        <div className="flex flex-col gap-5">
          {file ? (
            <div className="flex items-center gap-3 rounded-ds-lg bg-ds-surface p-3 shadow-[var(--ds-shadow-1),0_0_0_1px_var(--ds-border-subtle)]">
              <span aria-hidden className="grid size-10 place-items-center rounded-ds-md bg-ds-accent-soft text-ds-accent-ink"><Icon name="fileVideo" size={18} /></span>
              <div className="min-w-0 flex-1"><p className="truncate text-ds-sm font-semibold">{file.name}</p><p className="text-ds-2xs text-ds-muted ds-num">{(file.size / 1e9).toFixed(2)} GB</p></div>
              <Button size="sm" variant="ghost" leadingIcon="x" onClick={() => { setFile(null); setLostFile(null); }}>Change</Button>
            </div>
          ) : (
            <div className="flex flex-col gap-3">
              {lostFile && <p role="status" className="rounded-ds-md bg-ds-accent-subtle px-3 py-2 text-ds-xs text-ds-text-2">The video file <span className="font-semibold">{lostFile}</span> could not be kept when this page was left or reloaded. Choose it again, or paste a link. Everything else you entered is still here</p>}
              <DropTile compact title="Drop a video here" sub="A stream, podcast or recording you own. MP4, MKV or MOV, up to 4 hours" accept="video/*,.mkv" onFile={(f) => { setFile(f); setLostFile(null); }} />
              <div className="flex items-center gap-3 text-ds-2xs text-ds-muted"><span className="h-px flex-1 bg-ds-border" />or paste a link<span className="h-px flex-1 bg-ds-border" /></div>
              <Input aria-label="YouTube link" type="url" placeholder="https://youtu.be/" value={url} onChange={(e) => setUrl(e.target.value)} />
            </div>
          )}
          {file && <p className="-mt-3 text-ds-2xs text-ds-muted">If you leave or reload this page, choose the file again. The browser cannot keep it. Everything else is kept</p>}
          <div><p className="mb-2 text-ds-sm font-semibold text-ds-text-2">Channel</p><ChannelPick value={clipChannel} onChange={setClipChannel} /></div>
        </div>
      );
      if (step === 3) return (
        <div className="flex flex-col gap-6">
          <Field label="How many clips" hint="Automatic follows the length of the video. Weak moments are left out, so there can be fewer"><div className="flex flex-wrap gap-2">{[...new Set([...CLIP_LIMIT_CHOICES, maxClips])].sort((a, b) => a - b).map((n) => <ChoiceChip key={n} on={maxClips === n} onChange={() => setMaxClips(n)}>{n ? `${n} at most` : "Automatic"}</ChoiceChip>)}</div></Field>
          <div className="flex flex-wrap gap-x-8 gap-y-4">
            <Stepper label="Shortest" value={minS} onChange={(v) => setMinS(Math.min(v, maxS - 5))} min={CLIP_LIMITS.minS[0]} max={CLIP_LIMITS.minS[1]} suffix=" s" />
            <Stepper label="Longest" value={maxS} onChange={(v) => setMaxS(Math.max(v, minS + 5))} min={CLIP_LIMITS.maxS[0]} max={CLIP_LIMITS.maxS[1]} suffix=" s" />
          </div>
          <Field label="Caption look"><div className="flex flex-wrap gap-2"><ChoiceChip on={caption === ""} onChange={() => setCaption("")}>Automatic</ChoiceChip>{Object.entries(POOL_LABELS.caption_styles.opts).map(([k, l]) => <ChoiceChip key={k} on={caption === k} onChange={() => setCaption(k)}>{l}</ChoiceChip>)}</div></Field>
        </div>
      );
    }
    if (step === 4) return <WhenStep kind={kind} channel={chans.find((c) => c.slug === channel)} file={file} mode={whenMode} onMode={setWhenMode} dayOff={dayOff} onDay={setDayOff} time={time} onTime={setTime} past={pastPick} />;
    // review
    const ch = channelName(channel);
    const rows: [string, ReactNode][] = kind === "story"
      ? [["Make", format === "master_first" ? "Full video + Shorts" : "One Short"], ["Channel", ch || "None picked"], ["Story", ownWords ? `Your own text, ${ownWords.toLocaleString("en-US")} words${ownTitle.trim() ? `: ${ownTitle.trim()}` : ""}` : "Written by Nightshift"], ["Voice", voiceOf(chans.find((c) => c.slug === storyChannel))], ["Starts", scheduleIso ? fmtWhen(scheduleIso) : "Now, after the model loads"]]
      : [["Video", file ? file.name : url.trim() || "None yet"], ["Channel", ch || "None picked"], ["Layout", templates.data.find((t) => t.id === template)?.label || template], ["Clips", `${clipCountWords(maxClips)}, ${minS} to ${maxS} s each`], ["Captions", caption ? POOL_LABELS.caption_styles.opts[caption] || caption : "Automatic"], ["Starts", scheduleIso ? fmtWhen(scheduleIso) : "After the upload"]];
    return (
      <div className="flex flex-col gap-5">
        <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-6 gap-y-3 rounded-ds-lg bg-ds-sunken p-4 shadow-ds-inset-sm">
          {rows.map(([k, v]) => <div key={k} className="contents"><dt className="text-ds-xs text-ds-muted">{k}</dt><dd className="min-w-0 truncate text-ds-sm font-semibold">{v}</dd></div>)}
        </dl>
        {kind === "clips" && <Checkbox checked={rights} onChange={setRights}>I own this video or have permission to use it</Checkbox>}
        <div className="flex flex-wrap items-center gap-3">
          {kind === "story"
            ? <Button size="lg" onClick={startStory} disabled={!storyChannel || busy || pastPick}>{scheduleIso ? "Schedule" : "Start"}</Button>
            : <Button size="lg" onClick={startClips} disabled={!hasSource || !rights || !clipChannel || upload != null || pastPick}>{scheduleIso ? "Schedule" : "Start"}</Button>}
          {kind === "story" ? <span className="text-ds-xs text-ds-muted">The engine loads its model first, which takes about a minute</span>
            : upload != null ? <ProgressBar value={upload} label="Upload" className="w-56" />
            : !hasSource ? <span className="text-ds-xs text-ds-muted">Add a video or a link first</span>
            : !rights ? <span className="text-ds-xs text-ds-muted">Confirm the rights to start</span> : null}
        </div>
      </div>
    );
  })();

  return (
    <div className="enter">
      <DashGrid label="Create">
        <Card as="section" aria-labelledby="c-wiz" className={cx("@container", SPAN["4/4"])}>
          <CardHeader id="c-wiz" title={kind === "story" ? "New story video" : "Clips from my video"} actions={
            <IntakeStepper bare title={<span className="sr-only">Step</span>} value={step + 1} max={6} onChange={(v) => go(v - 1)} decLabel="Previous step" incLabel="Next step" canIncrement={canNext} />
          } />
          <div className="grid grid-cols-1 gap-6 @min-[720px]:grid-cols-[220px_minmax(0,1fr)]">
            <StepRail label="Steps" steps={steps} current={step} reached={reached} onPick={go} className="hidden @min-[720px]:flex" />
            <div className="flex min-w-0 flex-col gap-5">
              <div>
                <p className="text-ds-2xs text-ds-muted ds-num">Step {step + 1} of 6</p>
                <h3 className="text-ds-lg leading-ds-snug font-semibold">{steps[step]!.title}</h3>
                {hasEntries(kind, draftNow) && <p className="mt-1 text-ds-2xs text-ds-muted">What you typed and chose is kept in this browser until you start the job or clear it</p>}
              </div>
              {body}
              <div className="sticky bottom-[calc(72px+env(safe-area-inset-bottom))] z-10 -mx-2 flex items-center justify-between gap-3 rounded-b-ds-lg border-t border-ds-border-subtle bg-ds-surface px-2 py-3 md:bottom-0">
                <Button variant="ghost" leadingIcon="chevronLeft" disabled={step === 0} onClick={() => go(step - 1)}>Back</Button>
                {hasEntries(kind, draftNow) && <Button variant="ghost" leadingIcon="x" onClick={clearEntries}>Clear my entries</Button>}
                {step < 5 && <Button trailingIcon="chevronRight" disabled={!canNext} onClick={() => go(step + 1)}>Next</Button>}
              </div>
            </div>
          </div>
        </Card>

        <div className={cx("flex flex-col gap-5", SPAN["2/4"])}>
          <Card as="section" aria-labelledby="c-now">
            <CardHeader id="c-now" title="Working now" adornment={running.length ? <StatusDot tone="accent" label="Running" /> : undefined} />
            <LoadFailure what="the jobs" load={jobs} kept={jobs.data.length > 0} className="mb-3" />
            {running.length ? <ul className="flex flex-col gap-3">{running.map((j) => <JobRow key={j.job_id} j={j} channelName={channelName} onCancel={cancel} />)}</ul>
              : jobs.error && !jobs.data.length ? null
              : <p className="text-ds-sm text-ds-text-2">Nothing running. {status?.next_run ? <>Tonight's run starts at <span className="ds-num">{fmtClock(status.next_run)}</span></> : status?.schedule_registered ? "No channel is active, so nothing runs tonight" : "Automatic runs are off"}</p>}
          </Card>
          <Card as="section" aria-labelledby="c-earlier">
            <CardHeader id="c-earlier" title="Earlier" />
            {earlier.length ? <ul className="flex flex-col gap-3">{earlier.map((j) => <EarlierRow key={j.job_id} j={j} channelName={channelName} templates={templates.data} onChanged={jobs.reload} />)}</ul> : jobs.error && !jobs.data.length ? <p className="text-ds-sm text-ds-text-2">The earlier jobs could not be loaded</p> : <p className="text-ds-sm text-ds-text-2">No earlier jobs</p>}
            {(earlierMore > 0 || allEarlier) && <Button size="sm" variant="ghost" className="mt-2 -ml-2" onClick={() => setAllEarlier(!allEarlier)}>{allEarlier ? "Show fewer" : `${moreWords(earlierMore)}. Show them`}</Button>}
            {cutNote(jobs.data, SERVER_CAPS.jobs, "jobs") && <p className="mt-2 text-ds-2xs text-ds-muted">{cutNote(jobs.data, SERVER_CAPS.jobs, "jobs")}</p>}
          </Card>
        </div>

        <Card as="section" aria-labelledby="c-clips" className={SPAN["6/4"]}>
          <CardHeader id="c-clips" title="Finished clips" actions={<LinkButton href="#/" variant="ghost" size="sm" trailingIcon="chevronRight">Review in the Queue</LinkButton>} />
          {finishedClips.length ? (
            <ul className="grid grid-cols-[repeat(auto-fill,minmax(150px,1fr))] gap-4">
              {finishedClips.map((o) => (
                <li key={o.output_id}>
                  <a href={`#/?id=${encodeURIComponent(o.output_id)}`} className="ds-focus flex flex-col gap-2 rounded-ds-lg bg-ds-surface p-2 text-ds-text no-underline shadow-[var(--ds-shadow-1),0_0_0_1px_var(--ds-border-subtle)] transition-[box-shadow,transform] duration-200 ease-ds-out hover:-translate-y-0.5 hover:shadow-ds-2">
                    <div className="relative aspect-[9/16] overflow-hidden rounded-ds-sm bg-ds-media"><Poster o={o} className="size-full" /><Badge tone="overlay" size="xs" className="absolute right-2 bottom-2 ds-num">{fmtDur(o.duration_s)}</Badge></div>
                    <p className="line-clamp-2 px-1 pb-1 text-ds-xs leading-ds-snug font-semibold">{o.title}</p>
                  </a>
                </li>
              ))}
            </ul>
          ) : clips.error ? <LoadFailure what="the finished clips" load={clips} /> : <EmptyState icon="scissors" title="No clips waiting">Clips you make from your own videos show up here and in the Queue</EmptyState>}
        </Card>
      </DashGrid>
    </div>
  );
}

function ChannelPick({ value, onChange }: { value: string; onChange: (s: string) => void }) {
  const { status } = useApp(); const chans = status?.channels || [];
  if (!chans.length) return <EmptyState icon="channels" title="No channels yet" action={<LinkButton href="#/channels?edit=new" variant="primary">Add your first channel</LinkButton>} />;
  return <AppGrid bare choice label="Channel" apps={chans.map((c) => ({ id: c.slug, icon: isClipChannel(c) ? "scissors" : "channels", label: c.display_name, caption: c.status === "active" ? `Voice ${voiceOf(c)}` : "Paused", selected: value === c.slug, onClick: () => onChange(c.slug) }))} />;
}

/** Approved ideas for the channel are drawn first (§20.2); this lists them so the owner knows which story comes next. */
function IdeasFor({ channel }: { channel: string }) {
  const ideas = useLoad<Idea[]>(() => api.get("/library/ideas"), [], []);
  const mine = ideas.data.filter((i) => i.channel === channel && i.status === "approved");
  return (
    <div className="rounded-ds-lg bg-ds-sunken p-4 shadow-ds-inset-sm">
      <p className="text-ds-sm font-semibold">Story source</p>
      <LoadFailure what="the approved ideas" load={ideas} kept={ideas.data.length > 0} className="mt-2" />
      {mine.length ? (
        <>
          <p className="mt-1 text-ds-xs text-ds-text-2">Approved ideas are used first, in this order</p>
          <ol className="mt-3 flex flex-col gap-2">{mine.map((i) => <li key={i.idea_id} className="flex items-start gap-2 text-ds-sm"><Icon name="lightbulb" size={16} className="mt-0.5 shrink-0 text-ds-accent-ink" /><span><span className="font-semibold">{i.title}</span><span className="text-ds-text-2">. {i.premise}</span></span></li>)}</ol>
        </>
      ) : ideas.error ? null : <p className="mt-1 text-ds-xs text-ds-text-2">No approved idea for this channel, so Nightshift writes a new one. <a href="#/library?tab=ideas" className="font-semibold text-ds-accent-ink">Approve one in Library</a></p>}
    </div>
  );
}

/** The owner's own story text: narrated as written. A title is optional. The server checks the length and the writing rules and says what is wrong in its own words. */
function OwnText({ title, onTitle, text, onText, words }: { title: string; onTitle: (s: string) => void; text: string; onText: (s: string) => void; words: number }) {
  return (
    <div className="flex flex-col gap-3 rounded-ds-lg bg-ds-sunken p-4 shadow-ds-inset-sm">
      <p className="text-ds-sm font-semibold">Use my own story text</p>
      <p className="text-ds-xs text-ds-text-2">Leave this empty and Nightshift writes the story. Paste your text and the video is made from it, narrated as you wrote it. Nothing is rewritten</p>
      <Field label="Title" htmlFor="own-title"><Input id="own-title" placeholder="The title of your story" value={title} onChange={(e) => onTitle(e.target.value)} /></Field>
      <Field label="Story text" htmlFor="own-text" hint={words ? `${words.toLocaleString("en-US")} words` : "Paste or type the whole story"}><TextArea id="own-text" rows={8} placeholder="Paste your story here" value={text} onChange={(e) => onText(e.target.value)} /></Field>
    </div>
  );
}

function VoiceStep({ channel }: { channel?: ChannelSummary }) {
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-4 rounded-ds-lg bg-ds-surface p-4 shadow-[var(--ds-shadow-1),0_0_0_1px_var(--ds-border-subtle)]">
        <span aria-hidden className="grid size-12 place-items-center rounded-full bg-ds-accent-soft text-ds-accent-ink"><Icon name="voice" size={22} /></span>
        <div className="min-w-0 flex-1"><p className="text-ds-md font-semibold">{voiceOf(channel) || "No channel picked"}</p><p className="text-ds-xs text-ds-text-2">{channel ? `The narrator for ${channel.display_name}` : "Pick a channel first"}</p></div>
        {channel && <LinkButton href={`#/channels?edit=${encodeURIComponent(channel.slug)}`} variant="soft" size="sm" leadingIcon="edit">Change in Channels</LinkButton>}
      </div>
      <p className="text-ds-xs text-ds-text-2">Each story uses its channel's narrator. New voices are made in <a href="#/library?tab=voices" className="font-semibold text-ds-accent-ink">Library, Voices</a></p>
    </div>
  );
}

/** Default for the time box: the next full hour, as "HH:MM" (a time that has not passed yet today). */
const plusDays = (d: Date, n: number) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
const nextHour = () => { const d = new Date(); d.setHours(d.getHours() + 1, 0, 0, 0); return `${String(d.getHours()).padStart(2, "0")}:00`; };

/** The picked day (0 = today) and "HH:MM" as a local Date; null while the time is empty. The ISO string sent to the API is its UTC instant. */
function localTime(dayOff: number, time: string): Date | null {
  const m = /^(\d{1,2}):(\d{2})$/.exec(time); if (!m) return null;
  const d = new Date(); d.setDate(d.getDate() + dayOff); d.setHours(Number(m[1]), Number(m[2]), 0, 0); return d;
}
const WHEN_OPTIONS: SegmentOption<"now" | "later">[] = [{ value: "now", label: "Now", icon: "play" }, { value: "later", label: "Pick a time", icon: "clock" }];
const dayLabel = (off: number) => { const d = new Date(); d.setDate(d.getDate() + off); return off === 0 ? "Today" : off === 1 ? "Tomorrow" : d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" }); };

function WhenStep({ kind, channel, file, mode, onMode, dayOff, onDay, time, onTime, past }: {
  kind: Kind; channel?: ChannelSummary; file: File | null; mode: "now" | "later"; onMode: (m: "now" | "later") => void; dayOff: number; onDay: (n: number) => void; time: string; onTime: (t: string) => void; past: boolean;
}) {
  const { status } = useApp();
  const [from, to] = (channel?.publish_window || "").split("-");
  const at = mode === "later" ? localTime(dayOff, time) : null;
  return (
    <div className="flex flex-col gap-5">
      <SegmentedControl label="When to start" options={WHEN_OPTIONS} value={mode} onChange={onMode} />
      {mode === "later" && (
        <div className="flex flex-col gap-4">
          <Field label="Day"><div className="flex flex-wrap gap-2">{Array.from({ length: 7 }, (_, i) => <ChoiceChip key={i} on={dayOff === i} onChange={() => onDay(i)}>{dayLabel(i)}</ChoiceChip>)}</div></Field>
          <Field label="Time" htmlFor="when-time" hint="Your PC's local time. The job starts then if Nightshift is open; if it is closed, it starts the next time Nightshift starts"><Input id="when-time" type="time" value={time} onChange={(e) => onTime(e.target.value)} className="w-40" aria-invalid={past} /></Field>
          {past && <p role="alert" className="text-ds-xs font-semibold text-ds-danger">That time has already passed. Pick a later time or choose Now</p>}
        </div>
      )}
      <div className="flex flex-wrap items-end gap-6">
        <div><p className="mb-2 text-ds-xs text-ds-muted">Starts</p>{at && !past ? <span className="inline-flex items-end gap-2"><TimeChip value={fmtClock(at.toISOString())} /><span className="pb-1 text-ds-xs">{dayInline(at.toISOString())}</span></span> : <TimeChip value="Now" />}</div>
        {from && to && <div><p className="mb-2 text-ds-xs text-ds-muted">Post between</p><span className="inline-flex items-end gap-2"><TimeChip value={from} /><span className="pb-1 text-ds-xs">to</span><TimeChip value={to} /></span></div>}
      </div>
      <p className="text-ds-sm leading-ds-normal text-ds-text-2">
        {mode === "later" ? "The job waits in the Queue until then, then loads the model and runs. " : kind === "story" ? "The job starts as soon as you press Start and runs beside tonight's schedule. " : file ? "The file uploads first, then the job starts. " : "Nightshift downloads the video first, then the job starts. "}
        The result lands in the Queue for you to approve. {status?.next_run ? <>The automatic run is still at <span className="ds-num">{fmtClock(status.next_run)}</span> {dayInline(status.next_run)}.</> : null}
      </p>
    </div>
  );
}

function Stepper({ value, onChange, min, max, label, suffix }: { value: number; onChange: (n: number) => void; min: number; max: number; label: string; suffix?: string }) {
  const btn = "ds-focus grid size-8 place-items-center rounded-full text-ds-accent-ink hover:bg-ds-hover";
  return (
    <div className="flex flex-col gap-2">
      <span className="text-ds-sm font-semibold text-ds-text-2">{label}</span>
      <div className="inline-flex h-10 items-center gap-1 self-start rounded-ds-md border border-ds-border bg-ds-surface p-1 shadow-ds-inset-sm">
        <button type="button" aria-label={`Fewer: ${label}`} onClick={() => onChange(Math.max(min, value - (max > 30 ? 5 : 1)))} className={btn}><Icon name="minus" size={14} /></button>
        <span className="min-w-14 text-center text-ds-sm font-semibold ds-num" aria-live="polite">{value}{suffix}</span>
        <button type="button" aria-label={`More: ${label}`} onClick={() => onChange(Math.min(max, value + (max > 30 ? 5 : 1)))} className={btn}><Icon name="plus" size={14} /></button>
      </div>
    </div>
  );
}

function JobRow({ j, channelName, onCancel }: { j: Job; channelName: (s?: string | null) => string; onCancel: (id: string) => void }) {
  // Cancel and the wait for the graphics card replace the server's message, so the job then names no stage: the last one seen stays on the row.
  const last = useRef<string | null>(null); if (j.stage) last.current = j.stage;
  const now = jobNow(j, last.current);
  const stages = stagesOf(j); const cur = stages.indexOf(j.stage || last.current || "");
  const held = now.state === "scheduled";
  return (
    <li>
      <NotificationItem state="raised" title={jobTitle(j, channelName)}
        subtitle={<span className="text-ds-accent-ink">{now.label}<span className="text-ds-muted">{j.step && j.steps ? `, step ${j.step} of ${j.steps}` : ""}</span>{j.detail ? <span className="text-ds-text-2">: {j.detail}</span> : null}{now.note ? <span className="text-ds-text-2">. {now.note}</span> : null}</span>}>
        {!held && <ProgressBar value={j.progress ?? 0} label="Job progress" />}
        {!held && <ol className="mt-3 flex flex-wrap gap-x-3 gap-y-1">
          {stages.map((s, i) => <li key={s} className={cx("flex items-center gap-1 text-ds-2xs", i < cur ? "text-ds-text-2" : i === cur ? "font-semibold text-ds-text" : "text-ds-muted")}>{i < cur ? <Icon name="check" size={12} className="text-ds-success-ink" /> : <span aria-hidden className={cx("size-1.5 rounded-full", i === cur ? "bg-ds-accent" : "bg-ds-border")} />}{stageWords(s)}</li>)}
        </ol>}
        <Button size="sm" variant="ghost" className="mt-2 -ml-2" disabled={now.cancelling} onClick={() => onCancel(j.job_id)}>{now.cancelling ? "Stopping" : "Cancel"}</Button>
      </NotificationItem>
    </li>
  );
}

/** What a finished clip job made and what it left out (the job's clip report); nothing for jobs from before there was one. */
function ClipsMade({ report }: { report?: Partial<ClipReport> | null }) {
  const w = clipReportWords(report); if (!w) return null;
  if (!w.left.length) return <p className="mt-1 text-ds-xs text-ds-text-2">{w.made}.</p>;
  return (
    <details className="mt-1 text-ds-xs text-ds-text-2">
      <summary className="ds-focus cursor-pointer rounded-ds-sm">{w.made}. What was left out</summary>
      <ul className="mt-1 flex list-disc flex-col gap-1 pl-5">{w.left.map((l, i) => <li key={i} className="break-words">{l}</li>)}</ul>
    </details>
  );
}

function EarlierRow({ j, channelName, templates, onChanged }: { j: Job; channelName: (s?: string | null) => string; templates: Template[]; onChanged: () => void }) {
  const { toast } = useApp();
  const [open, setOpen] = useState(false); const [tpl, setTpl] = useState("");
  const canRerun = j.kind === "clip" && j.status === "done";
  const rerun = async () => { try { await api.post("/jobs/clip/rerun", { job_id: j.job_id, template: tpl }); toast("Making the clips again with that layout. The old clips are replaced", "ok"); setOpen(false); onChanged(); } catch (e: any) { toast(e.message, "bad"); } };
  const failed = j.status === "failed"; const cancelled = j.status === "cancelled";
  const hide = async () => { try { await api.post(`/jobs/${encodeURIComponent(j.job_id)}/dismiss`); onChanged(); } catch (e: any) { toast(e.message, "bad"); } };
  return (
    <li>
      <NotificationItem title={jobTitle(j, channelName)}
        titleAdornment={<StatusDot tone={failed ? "danger" : cancelled ? "attention" : "online"} label={failed ? "Stopped" : cancelled ? "Cancelled" : "Done"} />}
        subtitle={<span className={failed ? "text-ds-danger" : undefined}>{failed ? `${stoppedAt(j.stage)}. ${j.message || ""}` : cancelled ? "Cancelled" : `${doneWords(j)} ${dayInline(j.created_at)}`}</span>}
        meta={j.status === "done" ? <MetaItem icon="play"><a href="#/" className="inline-flex items-center font-semibold text-ds-accent-ink [@media(max-width:820px)]:min-h-10">Review it</a></MetaItem> : undefined} />
      {failed && <JobError j={j} />}
      <div className="mt-1 pl-1"><Button size="sm" variant="ghost" leadingIcon="x" onClick={hide}>Hide</Button></div>
      {j.kind === "clip" && j.status === "done" && j.result?.layout && (
        <p className="mt-1 text-ds-xs text-ds-text-2">Layout used: <span className="font-semibold">{templates.find((t) => t.id === j.result!.layout!.template)?.label || j.result.layout.template}</span>.{[...new Set(Object.values(j.result.layout.notes || {}))].map((n) => ` ${n}`)}</p>
      )}
      {j.kind === "clip" && j.status === "done" && <ClipsMade report={j.result?.report} />}
      {canRerun && (open ? (
        <div className="mt-2 flex flex-wrap items-center gap-2 pl-1">
          <Select aria-label="Layout for the new clips" className="!h-9 !w-auto" value={tpl} onChange={(e) => setTpl(e.target.value)}>
            <option value="">Pick a layout</option>{templates.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
          </Select>
          <Button size="sm" disabled={!tpl} onClick={rerun}>Re-run</Button>
          <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
        </div>
      ) : <Button size="sm" variant="ghost" className="mt-1 -ml-1" leadingIcon="refresh" onClick={() => setOpen(true)}>Re-run with another template</Button>)}
    </li>
  );
}
