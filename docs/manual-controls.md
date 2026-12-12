# Manual corrections

Use **Select elements** on the canvas to outline recorded pictures, captions and
layout slots. Click an outline or choose **Recorded element** for overlapping
items to open that step's existing controls. Selection preserves the final canvas;
**Preview final result** includes later steps before **Apply & replay** commits.
Bounds are recorded when paste/text steps run and survive project save/reopen.
Older steps acquire bounds when replayed. Overlays stop at unknown geometric
transforms; those steps remain editable from the timeline.

Open **Art director**, select a timeline step, and use its quick corrections or
full parameter form. Every committed correction uses the normal session tool
and replay path. The AI sees the updated timeline and manual-change notes.

- **Placement:** drag the anchor or focus its guide and use arrow keys. Shift
  moves ten pixels. Paste controls include width, rotation, flip and a resize
  handle for unrotated pieces. Fit-box placement converts to an explicit centered
  position when moved. Repeated scatter stays in the full parameter form.
- **Captions:** edit exact wording and line breaks together. **Fit these words
  automatically** shrinks the existing text renderer and refuses clipping. Impact
  keeps its existing uppercase style unless **Preserve case** is enabled. New
  manual captions preserve capitalization, spaces and blank lines by default.
  **Box** limits the caption area; **Align** controls left, center or right
  alignment. **Overflow** can shrink all words or refuse clipping. Existing
  recorded captions retain their original wrapping and capitalization defaults.
- **Canvas placement:** select a recorded paste and drag it on the canvas.
  Its outline moves during the gesture. Releasing moves the draft, and
  **Escape** cancels the drag. The saved image stays in view until you inspect
  a preview or apply the edit.
- **Replacement:** change the Piece image in a paste step. Position, scale and
  rotation remain recorded independently. Preview before applying.
- **Portable font:** new manual captions default to the bundled Aileron font.
  It supports Latin-1 text without font lookup or downloads and is recorded as
  `font: bundled`. Choose a local font for other scripts; local font files must
  also exist on another machine to replay the same lettering. Existing captions
  retain their recorded font behavior.
- **Caption frames:** choose Box or Bubble, padding, background, border color
  and border width. Bubble tails use a tip picked in image coordinates and attach
  to the bottom edge. Framed text uses hard edges; fitting includes frame padding.
  New text can be previewed before Apply. Cancel changes leaves no project artifacts.
- **Automatic preview** renders eligible local drafts in the inspector and in
  Quick ideas. Turn it off to render with **Preview changes**. While a preview
  renders, you can keep editing or cancel. Apply becomes available when the
  current request finishes. If the editor pauses automatic preview after a slow
  render, use **Update preview** or **Resume automatic preview**. Use **View preview
  on canvas** to inspect the draft at canvas size. Choose **Return to saved image**
  to share the committed output.
- **Preview final result, including later steps** can replay up to 60 local
  operations in a disposable session. The preview labels show whether you are
  seeing the final result or the selected step. The divider compares the draft
  and committed output for that scope. Background choices make hard-alpha
  cutouts visible. **Cancel changes** discards the draft. Network and file-writing
  operations cannot preview. Enable a bypassed effect before previewing its
  settings.
- **Cutout repair:** mark keep/remove polygons on the original image, zoom for
  detail, undo points or regions, and preview before applying. Removal wins where
  regions overlap. Repairs keep original RGB values and use only hard alpha.
- **Variants:** compare three rotation, caption-size or seed choices. Selecting a
  thumbnail changes only that parameter; Apply commits it. Changing other draft
  values invalidates old thumbnails.
- **Pins:** pin source images, caption wording or placement. The core requires
  approval for later AI operations on the protected result or descendants, even
  in Auto mode. Unrelated images remain available. This is a review boundary over
  recorded operations, not automatic recognition or protection of arbitrary
  pixel regions. Manual edits and explicit approvals remain available.
- **Applied effects:** select an effect to adjust its parameters or disable it.
  Bypass replays dependents from its input. Enabling it restores the effect.
  Projects and exported recipes preserve the bypass decision.
  Animated inputs cannot be bypassed; they are refused without changing the step.
- **Pause after operation** finishes the current operation before yielding control.
  An approval wait can pause immediately. **Pause before finishing effects** yields
  before finishing/export tools. **Resume and allow finishing** acknowledges that
  checkpoint and starts a continuation using the corrected state.
- **Undo last AI turn** restores its checkpoint and preserves the attempt as a
  direction. Visiting a checkpoint creates an editable copy. Undo is unavailable
  for turns started while an independent caller owns a pending operation.
  The app retains up to ten automatic before/after directions, always keeping
  the active direction and latest undo checkpoint. Rename a direction or switch
  to it to keep it permanently. Explicitly created directions and directions
  from older projects are never removed by this automatic retention policy.

- The viewer's **Undo** and **Redo** restore manual imports, tool runs, edits with
  their dependent replay, effect controls, creative settings and recipe batches.
  Up to 30 entries persist in the project. A new manual change clears redo;
  changing creative direction or starting an AI turn clears manual history.
  Pending operations must finish before undo. Exported files remain on disk.

Under the viewer, **Manual tools** provides crop, resize, quarter-turn rotation,
horizontal/vertical flips, text, arrows/shapes and censoring without an AI call.
Geometry uses nearest-neighbor pixels, with a 1000-pixel working-size limit.
The original images remain in the project.

The **Materials** tray searches project images and saved characters/materials.
Use a selected image as subject, background or prop. Manual composition uses those
recorded roles; layout image slots also accept material thumbnails by drag/drop.

**Projects** opens the project home with previews and search for up to 20 recently
saved or opened projects. Missing files are marked unavailable; Open project file
can locate a moved file. Removing an entry leaves the file untouched. Opening a
project asks how to handle unsaved work. Recovery from the previous run is available
in the home as well as the recovery banner.

New saves use portable project schema 6 (separating immutable artifact entries from
content-addressed blob hashes and recording UUID step invocations and named output ports).
Full saves can include undo history, other directions and the images they reference.
**Save clean copy…** omits those histories and chat, not the active inputs or originals.
See [privacy](privacy.md). Schema 1–5 projects remain readable, and saving creates a
verified pre-v6 backup before replacing an older format.
