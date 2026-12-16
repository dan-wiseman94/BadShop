# Host BadShop for one trusted operator

Serve `app/dist` from an HTTPS static host and run one `badshop-core` container behind a TLS endpoint that supports WebSocket upgrades. Each core owns one shared session. Anyone holding its bearer token can act on that session and access the tools, files and provider capabilities available to the core. Use a separate core, token and storage for each independent operator. The browser origin allowlist cannot isolate users.

## Run the core

From the repository root on the container host, set the token from a secret store or generate one and keep it for the browser login. For example, in a POSIX shell:

```sh
export BADSHOP_TOKEN="$(openssl rand -hex 32)"
docker build -t badshop-core .
docker run -d --name badshop-core -p 127.0.0.1:8080:8080 \
  -e BADSHOP_TOKEN -e BADSHOP_ALLOWED_ORIGINS=https://badshop.pages.dev \
  -v badshop-state:/tmp/badshop badshop-core
curl --fail http://127.0.0.1:8080/healthz
```

Replace the example origin with the frontend's exact HTTPS origin. Multiple origins are comma-separated, without paths, wildcards or trailing slashes. Forward both the WebSocket upgrade and root-level `/healthz` through the proxy. The unauthenticated health response contains `status: ok` and the core version.

The image runs `badshop-core serve` as user `badshop` with `BADSHOP_HOSTED=1`. Outside Docker, use that setting or `badshop-core serve --hosted` to enable `BADSHOP_HOST`, `PORT` (preferred over `BADSHOP_PORT`), `BADSHOP_TOKEN`, `BADSHOP_ALLOWED_ORIGINS` and `BADSHOP_NO_STDIN_EOF`. Desktop launches ignore these variables by default. Explicit flags work in either mode. Each `--allowed-origin` adds an origin. The core removes the token from its environment before starting workers or CLI providers.

The image sets `BADSHOP_HOST=0.0.0.0`, `PORT=8080` and `BADSHOP_NO_STDIN_EOF=1` so closed stdin leaves the server running. A non-loopback bind requires an explicit token. The volume above retains configuration, data, logs and exports when the container is replaced. Save projects explicitly and back up the volume.

The default build fetches the compact `u2netp` weights into `U2NET_HOME=/var/cache/badshop/rembg`. Set the build argument `--build-arg PREBAKE_MODELS="u2netp,silueta"` to bake selected models, or `--build-arg PREBAKE_MODELS=` to defer all downloads until use. Model names can be comma- or whitespace-separated. The runtime setting `BADSHOP_DEFAULT_CUTOUT_MODEL` selects the default independently and defaults to `u2netp`. [Model licences](model-licenses.md)

Offline setup offers the configured default cutout model. The runtime image includes `LICENSE`, `model-licenses.md` and `THIRD_PARTY_NOTICES.md` in `/usr/share/doc/badshop/`.

## Publish the frontend

```sh
pnpm --dir app install --frozen-lockfile
VITE_BADSHOP_CORE_URL=wss://core.example.org pnpm --dir app build
```

Publish `app/dist` at the root of your HTTPS site. Open it and enter your server token. This fixed-endpoint build also accepts a private `#core_token=…` fragment, removes it from the address bar and keeps the token in session storage for that core in the current tab. Keep the token out of frontend build variables, query strings and published links. See [Android](android.md) for the portable web build and APK, which ask for a server address and token instead. On a cold start, the frontend probes `/healthz` and can display “Waking up processing server…” while connecting.

On reconnect, a new core instance triggers autosave recovery even if the URL and token are unchanged. If no autosave is available for an existing document, the browser keeps the previous session and drafts in the window, offers in-place **Reconnect** and draft copying without reloading the page, and lets operators clear stored credentials via **Settings → Storage → Disconnect & forget server token**.

With `BADSHOP_HOSTED=1` or `badshop-core serve --hosted`, **Share → Download image**
transfers the selected file to your browser. For an animation, **Download original**
keeps the animation; copying a frame does not. **Download credits** saves a separate
JSON file. Check the source fields before sending it to anyone else.

Use **Download project** for a private backup or **Download editable remix** for the
selected picture and its dependencies. **Upload project…** opens a browser file on
the server. Project transfers are limited to 47 MiB per archive. For larger projects,
use the desktop app or share the finished image. A browser download can be blocked
or cancelled. The server cannot see whether the browser saved it, so a download
does not clear the unsaved marker. When switching projects, check the downloaded
file before selecting **I saved the download — continue**.

**Save project on server** writes a new named `.badshop` file in the server output
folder. With recent history enabled, reopen it from **Projects**. **Save image on
server** writes the selected image there instead of downloading it. Both are server
files, not browser backups: mount persistent storage or download a separate copy.

## Choose a host

- **Oracle Cloud Always Free** — On an eligible Ampere A1 VM in your home region, build or pull for `linux/arm64`. Put the TLS proxy on the VM and keep the container port bound to loopback as above. Capacity and free allowances depend on the tenancy. [Oracle Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- **Google Cloud Run** — Deploy a `linux/amd64` image, use the injected `PORT`, and supply the token as a runtime secret. Allow browser requests to reach the service, including the health probe. Set a maximum of one instance for the shared session. WebSockets count as active requests and close at the configured request timeout. Instance replacement loses local files and in-memory state, so arrange durable storage for work you need to keep. [Container contract](https://cloud.google.com/run/docs/container-contract) · [WebSockets and billing](https://cloud.google.com/run/docs/triggering/websockets)

The [container smoke workflow](../.github/workflows/container-smoke.yml) builds both architectures with model downloads disabled. It checks production imports, health, browser origins, the authenticated handshake and SIGTERM shutdown. Model inference and live cloud deployments require separate checks.
