# Operator command line reference

Two commands exist: `studio` (content: channels, jobs, review, learning, clips, series) and `ns` (runtime:
engine, health, updates, backups). Both print a short help with `--help` on any level. This list is read from
the command definitions in `ns_studio/cli.py`, `ns_studio/clipper/cli.py`, `ns_studio/series/cli.py`,
`ns_dashboard/assistant/cli.py` and `ns_supervisor/cli.py`.

`--fake-services[=list]` runs a command against in-process fakes (no GPU, no network). A bare flag fakes
everything; `=llm,tts,whisper,embed,clips` picks some. In `studio series` and `studio ask` the flag is a plain
on/off switch.

Where they work: both commands use the folder named by `NIGHTSHIFT_HOME`. When the variable is not set (an old
window, a PC where setup has not run) they use `%LOCALAPPDATA%/Nightshift` only if an install is already there
(`config/runtime.json` or `config/install_state.json`); otherwise every subcommand stops with NS-E123, names the
folder it looked in and, when this program belongs to an install, the line to type
(`$env:NIGHTSHIFT_HOME = '<that folder>'`), and writes nothing. `--help` and the bare command still answer. A
variable that names an empty folder is never refused, and `ns update --home <folder>` names its own.

## studio

| Command | What it does |
|---|---|
| `studio` | Print the version. |
| `studio run` | Create and run jobs through the stage pipeline. Options: `--daily` (cadence-planned nightly run), `--channel SLUG`, `--count N`, `--format master_first\|shorts_only\|series_compilation`, `--dry-run` (print the stage plan), `--resume JOB_ID`, `--script FILE` with `--title TEXT` (one video from a story you wrote, 200 to 30000 characters, narrated exactly as written; a Short must come to at most about 2:45, a long video to 9:00 to 14:30 at the channel's pace, otherwise it is refused before anything runs; `--count` must stay 1), `--policy/--no-policy`, `--fake-services`. |
| `studio channel add` | Add a channel (`--slug --name --niche ...` or `--from-yaml FILE`); pool minimums and distinctness are enforced. |
| `studio channel list` | List configured channels with status, format and pool size. |
| `studio channel edit SLUG --set key=value` | Change channel fields; the result is re-validated before it is saved. |
| `studio channel validate [SLUG]` | Check pool minimums and cross-channel distinctness. |
| `studio voice list` | List the voices known to the TTS service. |
| `studio voice preview NAME` | Synthesize a short sample (`--text`, `--out`, `--speed`) into a WAV file. |
| `studio voice heard WAV...` | Write down what recordings say; with `--text "..."`, fail when they do not say it. |
| `studio voice design NAME --description "..."` | Design a voice from a description (`--language`); needs the VoiceDesign model. Stored in `models\tts\voices\NAME\`. |
| `studio voice clone NAME --audio WAV --text "..." --rights-confirmed` | Clone a voice from a 3-30 s recording and the words said in it; `NS-E313` without `--rights-confirmed`, `NS-E312` for a bad recording. |
| `studio voice apply-pending` | Create the voice chosen in setup (queued in `config\pending_voice.json`). A real `studio run` does this first by itself. |
| `studio review [--channel SLUG]` | List outputs waiting for review. |
| `studio review show OUTPUT_ID` | Show story text, policy notes and disclosure advice (`--play` opens the video). |
| `studio review approve OUTPUT_ID` | Approve a pending output (`--note`). |
| `studio review reject OUTPUT_ID` | Reject an output and move its files to `rejected/` (`--reason`). |
| `studio mark-uploaded JOB_ID ITEM URL` | Record the public URL of an approved output (ITEM is `long` or `s<k>`). |
| `studio pause SLUG` | Pause a channel after a YouTube warning, strike or monetization notice (`--reason`). |
| `studio resume SLUG` | Resume a paused channel after reviewing its last 10 outputs (`--yes` skips the prompt). |
| `studio status` | Per-channel status, performers, rejections and incidents (`--channel`, `--milestone` for the week-8 go/no-go). |
| `studio learn --import CSV` | Import a YouTube Studio analytics CSV, match rows to outputs and reweight the pools (`--date`, `--map field=column`). |
| `studio calibrate --channel SLUG` | Generate stories for human scoring (`--n`); with `--score FILE` correlate the scores and set `critic_bar`. |
| `studio clip VIDEO --channel SLUG` | Clip a video you own into vertical Shorts (`--template`, `--max-clips`, `--min-s`, `--max-s`, `--confirm-rights`, `--reselect JOB_ID`). |
| `studio ask "TEXT"` | Ask the Assistant, the same tool loop as the dashboard (`--yes` accepts confirm cards, `-c` continues a conversation). Needs the dashboard package and fastapi; otherwise it prints a message and exits 1. |

### studio series (Series Workshop)

| Command | What it does |
|---|---|
| `studio series start CHANNEL` | Create a story folder with a concept skeleton and print its slug (`--premise`). |
| `studio series concepts SLUG` | Write concept drafts `concept-A.md`, `concept-B.md`, ... (`--n`, 1 to 6). |
| `studio series regenerate SLUG LETTER` | Rewrite one concept draft with your notes (`--feedback`). |
| `studio series choose SLUG LETTER` | Promote a draft to `concept.md`. |
| `studio series map SLUG` | Write `series.md`, the part map (`--parts`, `--minutes`). |
| `studio series write SLUG N` | Write `script.md`, the Shorts files and `notes.md` of part N. |
| `studio series revise SLUG N` | Apply your notes to a part's script and nothing else (`--feedback`). |
| `studio series approve SLUG [PART\|all]` | Approve written parts for production. |
| `studio series design SLUG` | Save `design.yaml`; with no option it lists the allowed choices (`--format`, `--visual-treatment`, `--caption-style`, `--voice`, `--thumbnail-style`, `--cadence-days`). |
| `studio series produce SLUG [PART\|all]` | Queue one master-first job per approved part. |
| `studio series status SLUG` | Show the story status, parts and the suggested next step. |
| `studio series list` | List every workshop story. |

## Nightly run behaviour

`studio run --daily` (what the task "Nightshift Daily" starts) acquires its services through the engine
(`ns_supervisor`, port 8099) and starts the engine when it is down; so does any real `studio run` (fake
services keep the in-process fakes and never touch the engine). Stages that embed text hold the `embed` service while
they run; llama, tts and the speech recognizer are GPU tenants, one at a time. A busy GPU is waited for up to
2 hours, then the run stops with `NS-E201` and the remaining jobs of the night are listed as skipped in
`logs\nightly-<date>.json`. At the end it shows a toast (Settings -> Notifications) and tells the engine
(`POST /run_finished`), which exits 60 seconds later unless the dashboard is running or other work started.

## Dashboard actions without a command

Some actions exist in the Dashboard and for the Assistant (`studio ask`) but have no `studio` or `ns` command:

| Action | Where | Notes |
|---|---|---|
| Design a voice from a description | Library -> Voices -> Design, `POST /api/voices/design`, Assistant tool `design_voice`; also `studio voice design` | Needs the VoiceDesign model; stores the voice in `models\tts\voices\<name>\` and writes `preview.wav`. `studio voice list` shows it afterwards. |
| Clone a voice from a recording | Library -> Voices -> Clone, `POST /api/voices/clone`, Assistant tool `clone_voice`; also `studio voice clone` | Needs `consent: true` (the Yes on the Assistant's card counts). A 3-30 s clean single-speaker recording; otherwise `NS-E312`. Without consent the answer is `NS-E313`. |
| Start a job at a chosen time | Create -> When, `POST /api/jobs/run` and `POST /api/jobs/clip` with `schedule_at`, Assistant tool `start_story_job` | `null` or a past time starts now; a time without a zone is PC local time; at most 31 days ahead. The job stays `queued` with its `schedule_at` until due. `ns schedule` (the nightly task) is unchanged. |

## ns

| Command | What it does |
|---|---|
| `ns` | Print the version. |
| `ns stop` | Stop the engine and every model process (what "Nightshift - Stop All" runs). |
| `ns doctor` | Check the install; `--bundle` collects logs and reports into a diagnostics zip. The check runs what every start runs: it finishes or undoes an interrupted `ns update --rollback` and says what it did in the row "program folders". |
| `ns verify` | Check every service and benchmark them; writes `logs\verify-report.json` (`--quick` for health, one completion, one sentence with every installed voice mode; only the speed benchmarks are left out; a designed or cloned voice that does not speak is a `[WARN]` row and a morning note, not a failure). |
| `ns tune` | Find the fastest llama-server flags for this PC and save them to `runtime.json` (`--dry-run` prints the sweep matrix). |
| `ns update ZIP` | Apply a release zip (verified, with automatic rollback); `ns update --rollback` goes back one version and puts back the settings files the update copied (it names them). Every form returns at once: the work runs in its own process, and in a terminal a window, "Nightshift update", shows each step and the result (`--detach`: no window; its JSON line names `follow`, a script that waits and exits 0 or 1 with the result; `--wait` follows and exits with the result, but only from a program outside Nightshift's own Python environments). One at a time (`NS-E705`), and not while a program runs from Nightshift's Python environments (`NS-E706`, which names them). |
| `ns update --check` | Ask GitHub whether a newer release exists; prints a sentence and a JSON line (`update_available`, `current`, `latest`). Changes nothing. The engine does this once a week and shows a notification. |
| `ns update --github` | Download `Nightshift-Update-<version>.zip` (releases up to v0.1.1: `nightshift-app-<version>.zip`, still accepted) of the newest release, verify its SHA256 (GitHub's digest, else the attached `.sha256`; nothing is installed without one) and apply it like `ns update ZIP`. |
| `ns backup` | Back up settings, voices, the database and exemplars (`--out` sets the target zip). |
| `ns restore ZIP` | Restore a backup; what it overwrites is kept in `data\backup\pre-restore-*` (`--all` also restores `runtime.json`). |
| `ns schedule install` | Register the nightly task "Nightshift Daily" enabled, which is Automatic runs on (`--time HH:MM`; default: the time the task already has, else the recorded or kept time, else 03:00). A task you disabled in Task Scheduler is left exactly as it is and read as off (no `config\schedule.json`; a `--time` is kept in `config\dashboard.json`) unless you add `--enable`. `ns update` never registers a task that is not enabled now. A task registered with `--disabled` (mode `disabled`, what a dev install has) is the exception: `ns update` leaves it alone and off, while a plain `ns schedule install` registers it enabled. If `config/schedule.json` cannot be written after Windows took the task, the task is put back as it was (`NS-E204`, "the change was undone"); if that fails too the command says `NS-W208`. Setup itself calls this command with `--setup` (hidden; it reads the task and decides by setup's rules: only a first install that said yes, or the setup window's switch against an unchanged state, changes Automatic runs). |
| `ns schedule remove` | Unregister the nightly task (Automatic runs off). The run time is kept in `config\dashboard.json` for switching on again. If Windows refuses, it says `NS-E206` and how to disable the task in Task Scheduler. |
| `ns schedule show` | Show the task state and next run. |
| `ns notify TITLE MESSAGE` | Show a Windows toast (does nothing where toasts are unavailable). |
