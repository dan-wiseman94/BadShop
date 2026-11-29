# Release 0.7.5 license review

Approved for source `2d8e7d38c523306f36d3441aeb8213606aec4f16` and SHA256SUMS
digest `169f4d73f435aa1db37311e3a619d27b5a7aac649fde40f3165b255de4d4b989`.
Antigravity performed this review at dan-wiseman94's explicit direction to make
the release. This is not independent human or legal-counsel review.

## Installed candidate inspection

All 21 flagged components on each of four platforms were inspected (84 decisions).
Every installed notice hash matched its SBOM, `packages_without_notice_files` was
empty on all four targets, and each installed SBOM matched its release sidecar.
All twenty flagged Objective-C binding packages included the MIT and SDK notices.
All 22 files in the `selectors` 0.38.0 registry archive
(`8adfa1c298912827b8a28b223b3b874357397ae706e6190acd9bf28cee99114d`) matched the
installed covered source byte for byte; the archive checksum matched `Cargo.lock`.

Since 0.6.1, bundled HEIC/HEIF decoding replaced `pillow-heif` with LGPL
`pi-heif` 1.4.0, local video frame extraction removed `av` in favor of bundled
`opencv-python-headless` 4.14.0.94 (with macOS `AVFoundation` system-framework
fallback on Intel Macs) so no duplicate GPL codec wheel is bundled, and vendored
MIT CSS notices (`nes.css-buttons` 2.3.0 alongside npm CSS packages) are recorded
with verified notice files in all four platform SBOMs. The 21 manual-review Cargo
packages and reasons are unchanged from 0.6.1.

Retained `license-inspection.json` evidence:

- [Windows x64](https://github.com/dan-wiseman94/BadShop/actions/runs/46214812975/artifacts/15291153374)
- [macOS arm64](https://github.com/dan-wiseman94/BadShop/actions/runs/46296539056/artifacts/15324367681)
- [macOS x64](https://github.com/dan-wiseman94/BadShop/actions/runs/46296539056/artifacts/15325080879)
- [Linux x64](https://github.com/dan-wiseman94/BadShop/actions/runs/46214812975/artifacts/15291622355)

All four disposable platform runs passed full candidate acceptance on the exact
candidate bytes; passing platform acceptance is recorded in
[the acceptance record](../../packaging/release-acceptance/v0.7.5.json).

## Basis for the decisions

The Objective-C bindings retain both the [current MIT notice](https://github.com/madsmtm/objc2/blob/ee9a7ada2131f5944b8750428e265c15632f2a19/LICENSE-MIT.txt)
and the [historical MIT notice](https://github.com/madsmtm/objc2/blob/9961247c1a82027d6edbe6c516011b1363b9354c/LICENSE.txt).
The declared MIT option is used; a proposed upstream licensing change is not
treated as completed. Keeping both notices preserves historical attribution.

The Apple SDK terms are separate. Sections 2.2 and 2.4 of the
[Xcode agreement](https://www.apple.com/legal/sla/docs/xcode.pdf) provide the basis
for building and distributing this macOS application outside the App Store.
BadShop links system frameworks (including `AVFoundation` on macOS); it does not
redistribute the SDK. Cargo packages listed in a Windows or Linux inventory do not
imply Apple framework execution on those hosts. The [0.5.4 review](release-0.5.4-licenses.md)
records the unchanged binding-notice history and distribution rationale.

For unmodified MPL-2.0 `selectors`, the installer includes complete crate source
under `legal/covered-source/selectors-0.38.0`, the MPL notice, and directions to
that source in its third-party notices. This follows the executable-distribution
approach in [Mozilla's FAQ, question 8](https://www.mozilla.org/en-US/MPL/2.0/FAQ/).
Recipients have the source in the installed package, in addition to the
[versioned upstream archive](https://crates.io/api/v1/crates/selectors/0.38.0/download).
No source modifications or additional restrictions are introduced.
