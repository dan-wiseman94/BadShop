# Development and testing

[Current documentation index](README.md) identifies the owner of each behavior.

On Windows, follow the [source setup](windows.md#run-from-source) and double-click
`start.cmd`. On Linux and macOS, use `./start.sh`. Run the checks below from the repository
folder. Verification exits nonzero if a requested check fails or is blocked.

## First-time setup

Install the development prerequisites in [releasing.md](releasing.md#local-development):
Python 3.12, uv, Node 22 with npm, pnpm 10 or Corepack, Rust stable, and Tauri's native
libraries. The scripts sync dependencies from the committed lockfiles. They do not install
system packages or change global package-manager configuration.

Windows PowerShell:

```powershell
uv sync --project core --locked
pnpm.cmd --dir app install --frozen-lockfile
pnpm.cmd --dir app exec playwright install chromium
uv run --project core --locked python scripts/verify.py doctor
```

Linux and macOS:

```sh
uv sync --project core --locked
corepack pnpm@10 --dir app install --frozen-lockfile
corepack pnpm@10 --dir app exec playwright install chromium
./verify.sh doctor
```

If you have pnpm installed, replace `corepack pnpm@10` with `pnpm`. Browser installation
is a separate first-time download; rerun it when the Playwright version changes.
`./verify.sh --help` lists the modes. The private-display `desktop` and `all` checks require Linux.

On Arch Linux, native testing additionally needs `xorg-server-xvfb`, `xorg-xauth`,
`xdotool`, `imagemagick`, and D-Bus (`dbus-run-session`). GTK 3, WebKitGTK 4.1, OpenSSL,
`pkg-config`, and the Rust/C build toolchain must also be available. `doctor` checks the
executables and library metadata. Install missing system packages yourself with your
normal package manager; verification never invokes sudo.

## Pick the relevant checks

Start with the smallest test selection covering the changed behavior. State what it
checks before running it. Documentation-only changes need no application tests;
test deletions need collection and lint checks. Do not rebuild installers for test or
documentation changes.

From the repository root (use `pnpm.cmd` instead of `pnpm` in Windows PowerShell):

```sh
# One Python regression, or omit ::test_name to run its file.
uv run --project core --locked pytest core/tests/test_sheets.py::test_invalid_grid_creates_no_partial_output_artifacts -q

# One component regression; omit -t to run the affected file.
pnpm --dir app exec vitest run tests/session-actions.test.tsx -t "Cancel"

# One real browser/core journey.
pnpm --dir app exec playwright test e2e/project-journey.spec.ts --grep "manual editing"

# Collect without executing; unit/integration markers do not change the default suite.
uv run --project core --locked pytest core/tests --collect-only -q -m unit
pnpm --dir app exec vitest list --json
```

Add the affected end-to-end workflow when a feature crosses the UI/core boundary.
Broaden only when a shared fixture or dependency changes, a failure or coverage gap
requires it, or release validation explicitly calls for it. For example, changing the
shared browser/core fixture justifies the browser suite, but not a native rebuild.
Once the relevant checks pass, stop unless another edit changes their inputs.

The broader verification modes below remain available for those explicit cases.
They are not the default validation for each edit. The [test suite review](test-suite-review.md)
records which unit cases were removed and which integration coverage was preserved.

| Command | What it exercises | What it does not establish |
| --- | --- | --- |
| `./verify.sh quick` (explicit broad run) | Python lint and tests, verification-harness contracts, frontend components, production frontend build, Rust formatting and tests | A rendered browser or native window; excludes tests marked models, network, or live |
| `./verify.sh browser` | Playwright UI workflows with a real Python core, local fixtures, and scripted model responses | Native Tauri dialogs/clipboard; real model quality |
| `./verify.sh desktop` | Linux native debug build and `start.sh`, WebKit rendering, real clipboard RGBA roundtrip/paste, crash-restored image pixels, GTK Save/Open dialogs, close guard and process cleanup on private Xvfb | A packaged installer; native import picker; other platforms |
| `./verify.sh all` | All three layers, including independent layers after a failed check | Windows/macOS runtime behavior, model downloads, live providers |
| `./verify.sh doctor` | Tool discovery and Linux native library metadata | A successful build or runtime |

The first Rust build can take several minutes. Dependencies and build artifacts remain
local to the checkout and are reused on later runs. The native debug build embeds the
frontend and uses the source Python core; it omits packaged PyInstaller resources.
The launcher check also exercises Vite and the development startup path. Only one
verification run can own a checkout at a time, preventing simultaneous builds from
replacing files under a running test. Use a separate worktree for parallel work.

For a focused browser run with the verification summary, use
`./verify.sh browser --browser-test e2e/project-journey.spec.ts`. Repeat the flag
for additional Playwright file patterns. The summary labels this `browser-focused`.

When a full local run is warranted, `./verify.sh quick --core-workers 4` distributes
the offline Python suite by test file, and `./verify.sh browser --browser-workers 2`
runs the full Playwright suite with two workers. Both flags also work with `all`.
Run parallel tests apart from CPU-heavy builds. Omit the flags for serial execution
when diagnosing timing-sensitive failures or running with limited memory. The PR
and release commands use the existing full-suite defaults.

The verification runner selects available private browser and launcher ports; use
BADSHOP_E2E_PORT or BADSHOP_DEV_PORT to override them. Direct Playwright commands
use a worktree-derived port and retain strict binding.
A port conflict is a failure,
not a reason to kill an unrelated process.

## Fuzz and mutation tests

The ordinary Python suite runs bounded, deterministic Hypothesis tests against
JSON-RPC dispatch and project ZIP loading. The project tests generate archives
near the preflight limits and corrupt a saved project containing a real PNG.
All cases run offline and use in-memory data or temporary files.

From the repository root, run just these tests with retained evidence:

```sh
./verify.sh python --python-test core/tests/test_fuzz_rpc.py --python-test core/tests/test_fuzz_projects.py
```

To explore a different set of inputs, run the same files with
`uv run --project core --locked pytest core/tests/test_fuzz_rpc.py core/tests/test_fuzz_projects.py --hypothesis-seed=42`.
When a property fails, pytest reports the minimized example. Preserve it with an
explicit Hypothesis example or a targeted regression test.

Mutation testing is opt-in. Mutmut copies the Python source into
`core/mutants/` and changes one expression at a time in the RPC dispatcher and
ZIP preflight module. It runs the targeted properties and existing dispatcher
contract tests against those changes. From the repository root on Linux or
macOS (use the private Arch WSL launcher on Windows):

```sh
cd core
uv sync --locked --group mutation
uv run --locked --group mutation mutmut run --max-children 2
uv run --locked --group mutation mutmut results
uv run --locked --group mutation mutmut export-cicd-stats
```

Use `mutmut show <mutant-id>` to inspect a surviving change and
`mutmut run <mutant-id>` to retest it. A survivor can reveal a missing
assertion or an equivalent change. Review survivors, uncovered mutants, and
timeouts separately. The `mutation` job in `dependency-check.yml` runs weekly and
on manual dispatch unless you clear the `mutation` input. It uploads the run log,
per-mutant results and JSON summary without a score gate.

The protected fixture `core/tests/fixtures/rpc_archive_contracts.json` defines
dispatcher and ZIP preflight boundaries. Run `core/tests/test_data_contracts.py`
for these rows and the 400-member archive and 250-step timeline budget. The
`rpc-actor-guard` and `archive-directory-limit` [negative controls](diff-review.md)
verify that removing the corresponding guard breaks the expected contract.

## A private desktop for automation

No login-session DISPLAY is required on Linux. The native runner starts `Xvfb` with a
1600×1100 display and a private D-Bus session, forces the app to use X11, and puts its
settings, data, logs, and export directory in temporary folders. It only observes or
closes windows belonging to the process it started. It never drives your KDE session.

The native check waits for an actual window **and** a renderer receipt after
authentication, loaded session/provider data, a successful tool-catalog RPC, and
a paint opportunity. It then captures a nonblank screenshot. The receipt is enabled
only by the isolated harness and is retained beside the screenshot as .ready.json.
It sends a normal window-close request and verifies
that the shell exits successfully and its children stop. Failure cleanup terminates only
the processes owned by the harness. Screenshots prove rendering, not that every control
works; browser workflow checks and native interactive checks cover those separately.

Windows and macOS installer/runtime validation remains in
[the native CI workflow](../.github/workflows/native-desktop.yml) and the
[release checklist](releasing.md#release-checks-needing-actual-environments). The local
`desktop` mode fails explicitly on unsupported platforms instead of claiming coverage.

## Evidence and diagnosis

Each `verify` invocation creates `artifacts/verification/<UTC timestamp>-<pid>/`, containing a log
for every command and `summary.json` with source revision/status, check statuses,
exit codes, and timings. Use
`--output /absolute/path` to choose a directory. Browser failures retain screenshots and
Playwright traces under `browser/`; native runs save `native.png`, `launcher.png`, and
matching app logs. Generated evidence is ignored by Git.

Direct Playwright commands write failure screenshots, traces and core logs to
`artifacts/verification/playwright/<run>/`. Every test starts an isolated real core and the
fixtures reject unhandled browser exceptions. The project journeys verify actual image
bytes, replayed dependencies, save/reopen in a fresh process, collision-safe export and
recovery after a damaged project fails to open. They use browser dialog fallbacks; native
file pickers and installers still need the platform checks described below.

The focused recovery/share journeys also cover cast editing and pack transfer into a
fresh profile, deletion without losing project images, failed/stopped recipe batches
and retry, challenge stars after save/reopen, custom-font remix refusal with finished
image export, and unsaved pixels restored after killing the owned core. These use real
local files and engine output. Recipe fixtures seed the workload; UI controls run,
stop and repair it. They do not contact live providers or remote image collections.

The runner prints the log location immediately and the final lines when a command ends.
For a long compilation, follow its log in another terminal. To inspect a browser trace:

```sh
corepack pnpm@10 --dir app exec playwright show-trace /path/to/trace.zip
```

Read the failed stage's log first. A missing executable, occupied port, build failure,
timeout, or blocked dependent stage must remain visible as a failure. Do not replace a
failed real check with a mock and call the workflow verified. After a fix, rerun the
failed layer and any other layer affected by the change.

## Acceptance criteria before implementation

Write a small task-specific checklist before changing behavior. These are the baseline
criteria for desktop work; identify which ones the task affects:

| User action | Expected result | Evidence |
| --- | --- | --- |
| Start from a source checkout with prerequisites installed | `./start.sh` prepares locked dependencies, opens a real window, and connects to the core | Native launcher smoke; first-install dependency resolution is separate from warm-cache timing |
| Import a local fixture image | Image appears in the viewer/attachments and the core records an artifact | Browser UI/core workflow; manually exercise the native picker when changing it |
| Run a deterministic tool | A completed timeline step and visible output appear | Browser workflow plus core tests |
| Edit and replay a step | Updated output and remapped downstream references persist | Session/core and browser workflow tests |
| Save and reopen | Artifacts, steps, and edits survive | Real project-file tests and browser workflows; native picker changes require native interaction |
| Cancel a dialog or encounter a failed save | Existing work survives and a useful error is shown | Component and browser tests, plus native interaction for platform changes |
| Close an unmodified window | Shell, core, and owned workers exit without survivors | Native smoke |
| Close with unsaved changes | Save/Discard/Cancel choices preserve the user's decision | Document-guard tests; manually check the native close path when changing it |

When changing file dialogs, drag/drop, clipboard, keyboard input, or keychain integration,
add a concrete native test or perform and record that interaction on the target platform.
The Linux native crash smoke covers clipboard pixels/paste, GTK Save/Open dialogs,
persisted recovery pixels and close handling. Native import pickers, other platforms and
assistive technology still require their own platform evidence. A useful completion report
states: changed behavior; commands and outcomes; evidence locations; unverified behavior.

## Isolated worktrees

Use one worktree per task and reuse it for follow-up fixes. An agent with a managed
worktree tool should use that tool. Otherwise, from this repository:

```sh
git worktree add ../badshop-my-task -b task/my-task HEAD
cd ../badshop-my-task
uv sync --project core --locked
corepack pnpm@10 --dir app install --frozen-lockfile
```

A new worktree contains the chosen commit, **not** the source checkout's uncommitted work.
If a task depends on those changes, preserve them in the original checkout and explicitly
copy the tracked binary diff and required untracked files into the worktree. Record that
inherited baseline before editing. Do not copy ignored virtualenvs, node_modules, target
folders, local credentials, or generated evidence. In particular, sharing an editable
Python environment can silently run code from the wrong worktree.

Review only your task's changes against that baseline. When returning changes to the
original checkout, first check that the affected files have not changed since the
snapshot; copy or apply only the task-owned changes. Never overwrite newer work. Remove
a worktree only after its work has been preserved, using `git worktree remove` (or the
managed tool), without force. Do not reset, stash, or commit unrelated work to tidy up.

## Expensive and live checks

These are deliberate opt-ins, separate from quick/browser/native development checks:

```sh
# Can download models/fonts; no real provider calls.
uv run --project core --locked pytest core/tests -q -m 'models and not network and not live'

# Network-dependent source/asset checks.
uv run --project core --locked pytest core/tests -q -m 'network and not live'
```

Real model/provider checks require the explicit environment switches documented in
`core/tests/test_live_provider.py` and `core/tests/test_cli_live.py`. Select the provider,
credentials, and cost allowance intentionally; none of the verification modes enables
them. For packaged binaries, OS keychains, AppImage, Flatpak, Windows, and macOS, follow
[releasing.md](releasing.md) and retain the CI evidence.


## Focused checks with retained evidence

Running ./verify.sh without a mode displays help and does not start a suite.
Focused modes retain logs, timings, revision/content fingerprints, the checkout
lock, and process cleanup. No matched/executed tests is a failure, including a
title filter that skips every test. Counts record skipped cases separately.

    ./verify.sh python --python-test core/tests/test_sheets.py::test_invalid_grid_creates_no_partial_output_artifacts
    ./verify.sh component --component-test tests/session-actions.test.tsx --test-name Cancel
    ./verify.sh browser --browser-test e2e/project-journey.spec.ts --test-name "manual editing"

Repeat the test flag for additional selections. Focused browser runs use the real
Vite/core journey without an unrelated production build. Run type/build checks
separately when required. Frontend modes prepare locked dependencies; Python mode
does not install frontend dependencies. Use --output for an explicit evidence
folder, preserving previous runs with unique directories.

## Task baseline and handoff

Use the isolated task worktree. These commands report overlap without merging,
rebasing, resetting, or changing another worktree.

    python scripts/task.py start --accept "Save/reopen preserves the edited output"
    python scripts/task.py finish

Start fetches origin/main, records HEAD and inherited content hashes, and inspects
other local worktrees. Finish fetches again, reports upstream changes, task overlap
and unmerged local worktree overlap, and compares evidence fingerprints with current
inputs. A failed fetch exits nonzero and remains unverified. Overlap and older
evidence require review, not automatic retesting. Remote unpushed work is outside
this local inventory. Reports live in artifacts/verification/task/. Use --record
for another baseline location. An existing start record cannot be replaced.

## Prepare a Linux task from Windows

The helper uses the existing archlinux private toolchain, installs no system
packages, and does not alter the setup checkout.

    python scripts/wsl_task.py prepare --target /home/dan/.local/share/badshop-linux-test/worktrees/my-task --include scripts/my_new_file.py

It transfers HEAD through a Git bundle plus all tracked working changes. Explicit
--include paths select relevant untracked files/directories; omitted paths are
reported. Ignored dependencies, credentials directories, and symlinks are not copied.
A private virtualenv is synced from the lockfile and its badshop import must resolve
inside that worktree. Follow-up runs reuse the worktree and warm compiled outputs.
An active verification lock, unexpected Linux edits, or a changed HEAD cause refusal rather than reset. Preserve
artifacts/verification/wsl-sync.json for change detection. Review wsl-ready.json for
the revision and suggested ports. Strict binding protects the launch race.

Run focused commands through the private launcher after changing into that
worktree. Use broader modes only for a stated coverage/release reason.

### Verification receipts and optional WSL export

The verifier writes `summary.running.json` before checks, invalidating any prior
receipt in that output directory. `summary.json` still records individual stages.
On completion, `summary.receipt.json` records the exact selection, platform,
start/end source fingerprints, exit status, focused counts when known and SHA-256
hashes of the summary and required evidence. A retained running marker, missing
receipt, missing evidence or changed fingerprint cannot establish a current pass.
A receipt can also describe a failure. It is not a signature or release approval.
Use a new output folder for each attempt to preserve previous evidence.

Nothing is exported by default. To copy a result from a prepared WSL checkout,
configure a pairing ID for the **specific Windows worktree** in MissionControl.
Pass both flags to that run inside WSL, using the same ID (1–64 ASCII letters,
digits, underscores or hyphens) and the mounted root of that worktree:

```sh
./verify.sh python --python-test core/tests/test_sheets.py::test_invalid_grid_creates_no_partial_output_artifacts \
  --mc-export /mnt/c/dev/BadShop-task --mc-pair review_1
```

The producer uses `wslpath`, Windows interop (`py.exe -3`, Python 3.12+), and
Git for Windows to check the destination, including linked worktrees and junctions.
Both `wsl-sync.json` and `wsl-ready.json` must agree with the tested inputs.
Omitted untracked files, extra Linux edits or a different target fingerprint block
publication. Prepare again with the relevant `--include` paths; do not include
private files to force a match. Only use non-sensitive tests and selectors:
logs and test reports are copied verbatim. Detection of common credentials is a
precaution, not a guarantee that arbitrary test output is safe to share.

Look for `Exported WSL evidence:` and a new `artifacts/verification/mc-wsl-<runId>/`
under the selected Windows root. Only the summary, receipt and allowlisted hashed
evidence are staged and published together. A refused transfer is reported separately;
the verifier's exit code still describes the checks. This remains Linux/WSL proof,
not a Windows runtime or installer check.

## Versioned development skills

Canonical sources live in skills/development/. The image-editing skill remains
in skills/badshop/. Review local installation changes with:

    python scripts/sync_skills.py
    python scripts/sync_skills.py --apply

The default prints differences and returns 1 when updates are available.
--apply preflights both skills and refuses to overwrite edits differing from
recorded installation hashes. For existing personal copies, --adopt records their
hashes once without changing content; review the diff before applying.
Use --destination for another installation. The .badshop-skills.json manifest
belongs in that destination, not in repository history.

## CI selection

`core.yml` and `desktop.yml` each run `scripts/ci_scope.py`. Markdown docs and skill text skip app jobs,
test-only changes select the affected layer, and unknown/shared inputs select broad
coverage. Manual dispatch requests all core and desktop checks. Pushing a `v*`
tag starts the installer build and smoke-test matrix, which covers the packaged
WebKit renderer. `core-result` and `desktop-result` report the selected checks
and intentional skips.

The required `audit` job in `security.yml` uploads `artifacts/security/skipped.json`
when a PR diff confirms no changes to manifests, locks, Rust advisory inputs or
the security workflow. A failed diff runs all three audits, as do main pushes,
weekly runs, reusable workflow calls and manual dispatches.

## Preventing code bloat

Before adding code, name the current owner and callers of the behavior. Reuse the
engine's pixel operations, the tool registry's schemas, and session execution for
application tool calls. Providers adapt protocols; React renders core state and
owns presentation interactions, not another domain model. The standalone parity
CLI deliberately calls the runner with FileStore. Shared validation/error helpers
remain available to approvals and RPC. Import Linter checks engine/tool boundaries
and direct provider execution dependencies; Ruff TID251 prevents direct runner
execution outside session and the standalone CLI. These static checks cannot prove
that arbitrary UI logic or dynamic imports respect the architecture; review still must.

New abstractions need current callers or a concrete boundary. Replacements remove
obsolete paths, dependencies, flags and redundant tests in the same change.
Compatibility code identifies the supported version/project format and its removal
condition. No hard file-size or line-count cap: splitting or compressing code without
reducing responsibilities is not improvement.

Install the development-only analyzers (they are not runtime dependencies):

```sh
uv sync --project core --locked --group quality
pnpm --dir app install --frozen-lockfile
```

Run relevant checks from the repository root:

```sh
# Architecture contracts; Windows PowerShell: $env:PYTHONPATH = 'core/src'
PYTHONPATH=core/src uv run --project core --no-sync lint-imports --no-cache
uv run --project core --no-sync ruff check --config core/pyproject.toml core/src
uv run --project core --no-sync vulture core/src --min-confidence 100
pnpm --dir app check:unused:strict

# Advisory candidates: nonzero means findings; investigate before deleting.
pnpm --dir app check:unused
uv run --project core --no-sync vulture core/src --min-confidence 60

# Compare the working tree to its merge-base, including new untracked source.
uv run --project core --no-sync python scripts/maintenance_report.py --base origin/main
# Test changes to these guards/report, without starting the application.
uv run --project core --no-sync python scripts/maintenance_tests.py
```

The maintenance workflow runs on PRs, main pushes, weekly and on manual dispatch.
Every run publishes the growth and safeguard report and blocks on import contracts,
Ruff, high-confidence Vulture findings, and Knip's unused files/dependencies or broken
imports. Only weekly and manual runs publish advisory Knip Markdown reports
and Vulture candidates at 60% confidence in the job summary and artifacts.
A tool failure is not a clean result.
Knip recognizes Vite, Vitest and Playwright entry points. `tailwindcss` is imported
by `app/src/style.css`, which Knip does not resolve here. The other narrow exception,
`@rjsf/validator-ajv8` 6.11.0, is a development dependency required by the static
`getTestRegistry` export in `@rjsf/core` 6.11.0. Remove it when that upstream test-helper
import is removed or isolated. Application forms use the eval-free cfworker validator;
the packaged CSP excludes `unsafe-eval` and a browser regression checks it.
Do not mark every source file as an entry point or blanket-ignore dynamic registries.
For Python, Pydantic fields, registered handlers, callbacks, and platform-specific
entry points need caller/registration review before removal. No blanket whitelist is
used; add narrow, explained exceptions only for demonstrated false positives.

Growth uses the PR merge-base as its existing-code baseline, so old large files do
not fail a new change. It reports physical production lines (including CSS), direct
runtime/development dependency changes, and per-function Lizard cyclomatic complexity
increases for Python, TypeScript/TSX and Rust. Same-name functions in one file use the
maximum complexity; renamed functions can appear new. This is a review aid, not a
semantic proof, size budget or request to refactor unrelated code. Local reports include
untracked source; CI reports committed HEAD. Review generated reports rather than
committing a second inventory of source symbols. The first baseline is the existing
code at the merge-base; no existing candidate is silently suppressed.

Use the questions in [diff-review.md](diff-review.md): what can this delete, is there
another source of truth, and does each abstraction remove actual duplication or isolate
a real boundary? Dependencies need an actual use and should be removed with that use.

### Safeguards and review scope

The growth report also lists changed reference/golden/project fixtures, CI selection,
analyzer configuration, removed assertions, added skips and the maintenance guards
themselves. These are review signals, not proof of weakened coverage. For flagged PRs,
CI requires text under `## Safeguard changes` in the PR body. Template comments and
`None` do not count. Editing the PR body reruns maintenance. The reviewer must still
assess the explanation and remaining failure coverage; presence of prose is not approval.

Use the PR template: one observable change, focused evidence, safeguard rationale,
and the current use for each added dependency/setting/process/abstraction. Keep the
deletion required by a replacement in the same PR; separate unrelated cleanup.
Run the independent second pass on the final diff and reproduce actionable findings.
Avoid repeated open-ended cleanup passes without a concrete defect or responsibility to remove.

On GitHub, require the existing `maintenance`, `core-result`, `desktop-result`, and
`audit` checks for `main`, including administrators, and require resolution of review
conversations. Use the aggregate result checks: they validate intentional CI selection
without requiring a skipped platform job. Do not add a required reviewer count to a
single-maintainer repository without arranging another reviewer. Agents sharing a human
account cannot provide independently enforced human approval. Changes to these gates
and to their workflow code still need maintainer review.

### Shared wire types

`Artifact`, `Step` and `Message`, including their nested records, come from the core's
serialized Pydantic schemas. Session/UI state remains in `app/src/types.ts`.
After changing a shared model, regenerate and type-check:

```sh
uv run --project core --locked python scripts/generate_wire_types.py
uv run --project core --locked python scripts/generate_wire_types.py --check
pnpm --dir app build
```

Frontend CI checks regeneration. Unsupported schema forms fail explicitly. Input
defaults and presentation fixture defaults stay optional; serialized response
model defaults are required in the generated method/event contracts. Nullable
serialized fields retain `null`. The dispatcher validates results and the client
validates results/events against generated schemas at runtime.
`scripts/tests/test_maintenance_evidence.py`
changes an authoritative model and proves the drift check fails before regeneration.

### Generated session sequences

`core/tests/test_session_sequences.py` explores bounded sequences of edits/replay,
imports, branch creation/switching, rejection, save/reopen and injected failed saves.
Its independent model checks pixels, dependency remapping and branch ownership;
failed writes preserve the prior file and leave no temporary output. Hypothesis is a
development dependency. The default 20 examples × 20 actions is deterministic for
unchanged inputs/dependency versions and runs in private temporary directories.
Failure output includes the reduced sequence and reproduction blob. Retain the pytest
log; add a named regression for a discovered bug rather than growing every sequence.

```sh
./verify.sh python --python-test core/tests/test_session_sequences.py
```

### Resource baselines

Existing frontend and installer workflows retain advisory size reports alongside
their build evidence. Native smoke screenshots get `.metrics.json` siblings recording
time to the authenticated renderer and RSS of the owned process tree. Core smoke can
add five fixed import/edit/save/reopen/new cycles, with content-hash checks and worker
cleanup. No provider calls or model downloads are needed for these measurements.

```sh
uv run --project core --locked python scripts/resource_report.py frontend --output artifacts/verification/resources/frontend.json
uv run --project core --locked python scripts/resource_report.py packages --output artifacts/verification/resources/packages.json
uv run --project core --locked python packaging/smoke_core.py core/.venv/bin/badshop-core --metrics-kind source --metrics artifacts/verification/resources/core-runtime.json
```

The package command measures existing installers and fails if they are missing; do
not rebuild installers just to get a size report for an unrelated change. On Windows,
use the private environment's `Scripts/badshop-core.exe` for source measurement.
Release jobs measure the frozen executable and label it `packaged`.

Size reports accept `--baseline previous.json` and refuse incompatible platform,
architecture or measurement profiles. Retain two initial runtime runs on the same
machine, build kind, lockfiles and cycle count before evaluating changes. Compare
cycles after the first worker initialization; RSS sums can count shared pages more
than once and are not unique memory. Warm-cache startup differs from a cold install.
Missing/failed measurements are not zero or passing baselines. Reports are advisory;
set budgets only after establishing ordinary variation on the target platform.

### Dependency refreshes

`dependency-check.yml` runs separate Python, frontend and Rust candidates weekly.
Python runs offline core tests; frontend runs component/build and real browser/core
checks; Rust builds the frontend and runs native Rust tests with source configuration.
Each job retains logs, status, source revision, lockfiles and a candidate patch even
on failure. This does not establish installer or live-provider compatibility.

Manual dispatch can select one stack and package. Prefer that targeted path when
promoting a change; the weekly broad candidates reveal upcoming compatibility work.
Candidates never commit, merge or publish. Review lock/manifest changes, run the
relevant checks and exact-lock security gates on the resulting PR, and keep unrelated
stack upgrades in separate PRs. Preserve compatibility pins until their documented
platform constraint is removed and verified.

`.github/dependabot.yml` opens weekly pull requests for `uv` (`/core`), `pnpm` (`/app`),
`cargo` (`/app/src-tauri`), and GitHub Actions while keeping pixel/inference libraries in
individual PRs for output and license review. `dependency-check.yml` remains active for
full candidate browser/core and Rust validation before promoting lockfile updates.

### Editor tasks and disposable MCP Inspector

`.vscode/` configures Python (`core/.venv`), Ruff (`core/pyproject.toml`), `rust-analyzer`
(`app/src-tauri/Cargo.toml`), workspace TypeScript, and `Tasks: Run Task` shortcuts for
focused verification, task start/finish, trace viewing, and the MCP Inspector.

To inspect the live MCP tool schemas and `view` output in a disposable scratch directory
without touching user config, data, logs, or keychains:

```sh
npx --yes @modelcontextprotocol/inspector@2.15.0 uv run --project core --locked python scripts/inspect_mcp.py
```

Pass `--image /path/to/photo.png` to seed a specific image instead of the 64×64 magenta
sample. All scratch files and owned worker processes are removed when the session closes.

To exercise the opt-in private X11 screen-capture and portal regressions locally on Linux:

```sh
env -u WAYLAND_DISPLAY BADSHOP_PRIVATE_CAPTURE_TEST=1 xvfb-run -a --server-args="-screen 0 800x600x24" dbus-run-session uv run --project core --locked pytest core/tests/test_screen_capture.py core/tests/test_capture_portal.py -q
```
