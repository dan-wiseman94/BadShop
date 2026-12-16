# BadShop on Android (development preview)

The APK has two modes. The installable website is a second way to use the connected mode. Neither is a Play Store release.

## Edit on this phone

Use Android 9 or newer with an up-to-date Android System WebView. Install the debug APK on a test device, open **BadShop**, then **Choose photo** or **Try the pigeon**. Add a headline and punchline, pick a type style and filter, adjust **Deep fry**, then **Apply edits**. **Save PNG** opens Android's file saver. Cancelling does not clear the picture.

- Works from first launch without a network, account, PC or provider. Use a still JPEG, PNG or WebP up to 20 MiB and 20 megapixels. The working copy is RGB, at most 1,000 pixels on the long edge. Captions use the engine's portable Latin-1 font. Large imports and first-time engine startup can take a few seconds.
- One private draft contains the working copy, last applied settings and rendered PNG. Reapplying starts from that working copy. **Reset edits** removes the effects. **Clear photo** deletes the draft. A successful new import replaces it. Apply before leaving and save copies you want to keep; uninstalling or clearing app storage removes the draft.
- This is a single Quick edit, not a `.badshop` project. It uses the existing Python engine functions and parameter models in a packaged Pyodide runtime. No desktop subprocesses, provider calls, model weights or alternate pixel implementation. The bundled runtime and its required packages are verified at build time, not downloaded at launch.

## Connect to a private core

Use [the hosting guide](hosting.md) to run `badshop-core serve --hosted` behind HTTPS with WebSocket upgrades. A server runs one shared workspace. Anyone with the token can access that workspace and the server's configured capabilities. Do not expose the desktop handshake or share a token between independent users.

- **APK:** allow `https://appassets.androidplatform.net` in `BADSHOP_ALLOWED_ORIGINS`. This is Android's local packaged page origin, not authentication or a unique app ID. Tap **Connect to server**, enter your HTTPS/WSS **core** address (not the website URL) and server token. Android Back returns to local editing after confirmation. Download important work before leaving.
- **Installable web app:** extract the web ZIP and serve its contents at the root of a dedicated HTTPS origin. Allow that exact origin on the core. Serve `.webmanifest` as `application/manifest+json` and `hosted-worker.js` as JavaScript. In Android Chrome open the site, then **Add to Home screen → Install**. Enter your server address and token. The site needs a connection; its service worker shows recovery instructions without caching photos, projects or credentials.

For both origins, use a comma-separated allowlist without trailing slashes. The portable builds keep the address and token in memory until reload, disconnect or leaving the page. Use a trusted TLS certificate; the APK does not accept HTTP or raw ws://. Only explicitly imported images go to the server. The APK never sends the on-device draft when connecting. To take a local edit online, save the PNG and deliberately import it in the connected workspace.

## Build and check

Use the repo's [development prerequisites](development.md) for the Python core and frontend. For the APK add JDK 17, Gradle 8.14.3 and an Android SDK containing platform 36 and Build Tools 35.0.0. Set `JAVA_HOME` and `ANDROID_HOME`. No NDK or system Python on the phone is needed. From the repository root:

```sh
uv sync --project core --locked
pnpm --dir app install --frozen-lockfile
pnpm --dir app exec tsc -b
# Standalone web distribution: zip the contents of app/dist, not the directory.
pnpm --dir app exec vite build --mode pwa
# APK: build in this order; Vite clears only the generated site directory.
pnpm --dir app exec vite build --mode android --outDir ../android/build/site --emptyOutDir
uv run --project core --locked python android/prepare.py
gradle -p android assembleDebug
```

The APK is `android/build/outputs/apk/debug/BadShop-debug.apk`. Rebuild the generated site and prepare the assets after a clean or source change. Build on a trusted machine: Android debug builds are debuggable and signed with a development key. Do not use production credentials for testing. Public distribution needs release signing, third-party notice review, device coverage and store policy review.

With both builds prepared and `VITE_BADSHOP_CORE_URL` unset, run `pnpm --dir app exec playwright install chromium` once, then `pnpm --dir app test:android`. These opt-in browser checks exercise the local runtime, real hosted core and production PWA. They do not test the APK. On an isolated emulator, separately install the APK, import an image in airplane mode, edit and save it through Documents, compare the PNG to the reopened draft, then check connected editing and cancelled exports against a disposable TLS server. Keep evidence under `artifacts/verification/`.

To check export recovery, save the same draft again. While Documents is in front, use `adb -s <private-emulator> shell am kill io.github.danwiseman94.badshop` (not `force-stop`). Confirm the process exited, complete the save and compare the new PNG byte for byte with the first one. Repeat with Cancel: the draft must reopen and no destination should be created. After either result, `adb -s <private-emulator> shell run-as io.github.danwiseman94.badshop find cache -name 'bs-export-*'` should list no pending files.
