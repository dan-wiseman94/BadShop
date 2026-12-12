# First use, requirements and compatibility

BadShop makes deliberately rough photo edits and shitposts. It does not generate image pixels
with an image-generation model. Manual tools and Quick ideas work without a provider.

## Choose a workflow

| Workflow | Needed before starting | Offline fallback |
| --- | --- | --- |
| Quick idea, caption, basic effects, layout | Installed app; bundled sample or your picture | Works without downloads |
| AI art direction | A configured provider with image/tool support; CLI login or API credentials where applicable | Quick ideas and All tools |
| On-device assistant | Optional pinned model/projector and compatible runtime download; see Settings → Assets for the actual total | Manual editing; the small assistant is intended for basic edits |
| Automatic background removal | Optional U2-Net download, about 168 MiB | Rectangle/shape cutout with no AI |
| BiRefNet background removal | About 928 MiB download and substantial memory; historic Linux measurement peaked near 9.3 GiB | U2-Net or manual cutout |
| Video frames | Bundled OpenCV/FFmpeg decoder (no external `ffmpeg` install required) | Import a still image or GIF |
| PDF pages | Bundled PDFium renderer via `pypdfium2` (no external Poppler install required) | Export the page to PNG/JPEG first |
| Web image discovery | Internet access; some sources also need a key | Bundled sample, imported pictures, Junk drawer, indexed folders |

Settings → Assets shows progress and cancellation. “Local only” blocks remote operations;
it does not download or configure local models. Download required assets first, then enable it.
Use at least 12,288 MB Tool memory for BiRefNet, with additional RAM for the OS and app.
This is a measured example, not a guarantee for every computer or picture.

## Pictures and sharing

Imports accept PNG, JPEG, GIF, WebP, BMP, TIFF, AVIF, and HEIC/HEIF. AVIF uses the existing Pillow
decoder and HEIC/HEIF uses the LGPLv3 `pi-heif` (`libheif`/`libde265`) decoder inside the isolated
decode worker; older BadShop releases (0.4.x) cannot open projects containing AVIF or HEIC originals.
[Pillow includes AVIF support](https://pillow.readthedocs.io/en/latest/releasenotes/11.3.0.html)
in its wheels on BadShop's targeted platforms. The original
bytes are retained; normal editing uses an upright working copy with a longest side of
1,000 pixels. Enlarging an export cannot recreate discarded detail.

Copy image puts a PNG on the clipboard. For animations it copies the selected still frame;
export the original file to preserve the animation. PNG export preserves source transparency;
JPEG flattens it. Resize/format conversion creates a separate History result. Read the joke
in the 320-pixel preview before sharing. Credits export records available source metadata;
it does not grant rights to an image.

## Cloud providers

Under Settings → Providers → Add provider, Cloud API presets fill in a model
for OpenAI, Anthropic, Google Gemini, OpenRouter, Mistral AI, xAI, Together AI, and
Perplexity.
The model remains editable. Supply a key from the selected provider, using the
system keychain or an environment variable. Check setup inspects model capabilities
without a completion. Test connection sends a request to the provider.

The Perplexity preset uses the [Agent API](https://docs.perplexity.ai/docs/agent-api/quickstart)
with an image-capable model that can call functions. Its API key can be stored in
the keychain or read from `PERPLEXITY_API_KEY`. BadShop sends its own editing
tools and applies the session's approval mode before running them. Leave the API
base URL blank for this preset.

## Platform promises

Build targets are Windows x86-64, Linux x86-64, and macOS 14+ on Apple Silicon and Intel.
A target is only release-verified when the exact candidate's installed-platform evidence
passes the [release checklist](releasing.md). A Linux source build or browser test cannot
establish Windows/macOS installer, accessibility, clipboard, keychain or update behavior.
Record OS/build, architecture, CPU/GPU, RAM, runtime/backend, provider version, installer hash
and observed workflow in each release's evidence. Do not carry a previous release's pass forward.

Claude Code and Codex use their own login and processes. Gemini CLI remains experimental.
Provider capabilities and image delivery vary; a configuration check is distinct from the
optional test request and from a successful creative task. Pin tested provider versions in
release notes, and report newer untested versions as such.

Settings can discover subscription CLIs on PATH, in common user install folders,
and inside standard ChatGPT or Codex app installations on macOS. For a custom
installation, enter its path in the Executable path field. On Windows, enter the
path to the native executable or the official npm launcher. The npm versions of
Codex and Gemini CLI need Node.js.

## Project compatibility and recovery

The desktop and core negotiate local wire protocol 1 separately from the project
schema and application version. A mismatched explicit protocol is refused before
commands run. The welcome also identifies the exact core build and process.
Older 0.4.x MCP/updater clients that omit the protocol number remain accepted
during their migration; remove this exception when those clients negotiate the
protocol explicitly. Omitted command context is likewise a transitional 0.4.x
client path, not a guarantee that stale commands are safe.

Desktop actions carry the observed document incarnation, branch and revision.
The core checks ownership again after a queued action acquires the document lock.
Stop and Pause require the same document incarnation but may follow a newer run
revision; recipe Stop and approval responses tolerate revision advancement while requiring
the same branch. Older or mismatched events cannot update a newer snapshot.
Sequence gaps trigger refresh, never automatic mutation retries. Document mutations
carry an `operation_id` recorded in SQLite recovery storage v2 before execution and
retained across `session.restore`. Committed replies up to 1 MiB (trimmed oldest-first
against a 16 MiB cache target while retaining identity tombstones) deduplicate retries;
pending or compacted receipts require inspection via `operations.get` before repeating
an external side effect.

Snapshots include the active run ID, its emitted partial text and last terminal
outcome so refresh can recover streaming/retry state. This run state is currently
in memory, not crash-durable project history. Saved image and timeline recovery
use portable projects and the local SQLite recovery store.

Local recovery storage version 2 uses `autosave/session.sqlite` and immutable
files in `autosave/blobs/`. The previous run is retained as `previous.sqlite`.
These are application-owned recovery files, not portable projects: use Save to
produce a `.badshop` archive. SQLite files outside the recovery directory are
not accepted by the project importer. Unknown recovery versions are refused.

The older `session.badshop`/`previous.badshop` recovery format remains readable.
When no SQLite recovery is available, startup offers the legacy archive; Restore
validates it through the normal archive reader, then the next autosave writes
SQLite. The legacy backup remains unchanged. Keep this importer while supported
0.4.x/0.5.x installations can upgrade directly. Downgrading does not convert a
SQLite recovery database: save a portable project before using an older release.

Managed CLI processes use a private credential file and send prompts over their
stdin pipe. A cached process uses a fresh bearer for each turn. Its separate tool
discovery credential can only list tools, including while idle. Document calls
require the current run and direction. Managed artifact RPCs can read only that
run's completed tool outputs. To inspect another image in the active direction,
the CLI calls the approval-aware `view` tool. Stop ends authorization for queued
work, and an older socket cannot borrow a later run. Document, direction and
profile replacement and enabling Local only revoke credentials and retire
the process's private configuration.

Renderer connections receive project events. The native updater receives only
the update cancellation event, and MCP uses its own progress notifications.

Standalone MCP retains explicit HMAC-derived credentials for independently
launched integrations. The current proxy negotiates protocol 1 and binds itself
to its first document incarnation/direction across per-call sockets. Reconnect
the proxy explicitly after replacing either. Older 0.4.x proxies without hello
context remain connection-scoped only; remove that exception when the supported
independent clients all negotiate and retain document context. Such credentials
are explicit standalone authorization, not managed-run credentials.

Both the current MCP proxy and native updater explicitly negotiate protocol 1.
The updater refuses a missing or incompatible protocol before starting its HTTP
operation. Its narrow welcome contract has a shared Python/Rust fixture.

API and managed CLI execution consume the same session-owned step budget.
Proposals, user rejection and invalid approval edits consume no execution slot;
an admitted execution attempt consumes one, including tool failure/cancellation.
Parallel approvals cannot exceed the budget. Rejected edits settle in the session
and produce the same recorded result for either provider path.

Current code reads project schemas 1–6 and refuses newer schemas with an explanation.
New automatic turn directions carry an optional retention marker. Missing markers
in older schema 1–4 projects mean permanent retention; names alone never authorize
cleanup. Older format-4 apps can ignore the marker; if they omit it on resave,
those directions become permanently retained when reopened in the current app.
New saves use schema 6: branch and manual-undo heads reference immutable history
records with shared list membership. Schema 1–5 imports preserve their timelines,
pixels and provider-history sanitization. Before overwriting a schema 1–5 archive,
BadShop writes and verifies a byte-identical sibling named `NAME.pre-v6.badshop`
(with a numbered suffix if occupied). Backup failure prevents replacement; existing
backups are never overwritten. Opening alone does not alter the source archive.
Older releases cannot open schema 6 saves; use the pre-v6 backup for rollback.
See [manual corrections](manual-controls.md) for controls and their limits.
Save a copy before experimenting with a different application version; backward readability
by older apps is not promised. Saving is atomic and preserves the last good file on failure.
Autosave is recovery, not a substitute for explicitly saving important work. Imported privileged
transcript roles are removed; imported text is never trusted as system instructions.

Keep original installers and a copy of important projects for rollback. Do not overwrite your
only project with an older version. If an update fails, keep the current installer/session,
record diagnostics, and use a verified manual installer. Package-manager installations update
through their manager; self-update applies to supported NSIS, Mac app and AppImage builds.

### Schema 6 identities and storage rollback

Schema 6 records logical image uses independently of byte hashes and binds tool
inputs to invocation/output-port identities. Schemas 1–5 keep their existing
identities and a legacy marker; already-ambiguous identical-byte provenance cannot
be reconstructed. When a pre-v6 multi-output step runs again, BadShop matches
its old inputs by original bytes and source metadata, not return order. A missing or
ambiguous match stops the dependent edit until you select its input explicitly.
Unknown tools in structurally valid documents permit read-only
inspection, saving a copy and export; editing is refused with an explanation.

Upgrading SQLite storage 1 to 2 writes a verified SQLite backup named
`NAME.pre-v2.sqlite` (or a numbered unused sibling). Existing backups, including
damaged evidence, are never overwritten. Failure prevents the schema upgrade.
The older application can use the backup; it cannot write the upgraded database.
Save a portable copy as well. There is no downgrade exporter.

Binary media is capability-negotiated within protocol 1. The JSON/base64 adapter
remains for existing protocol-1 MCP/CLI clients; remove it only with a protocol
version that requires binary negotiation for every media consumer. Legacy archive
readers remain while direct upgrades from supported 0.4.x/0.5.x installations are
supported. These compatibility paths never retry a failed write using an older
storage format.
