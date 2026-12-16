package io.github.danwiseman94.badshop;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowInsets;
import android.webkit.MimeTypeMap;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;
import androidx.webkit.WebMessageCompat;
import androidx.webkit.WebViewAssetLoader;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;
import java.io.File;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Collections;
import java.util.UUID;
import java.util.concurrent.Executor;
import java.util.concurrent.Executors;

/** Only packaged pages can be top-level documents. Remote cores are data, not web content. */
public final class MainActivity extends Activity {
    private static final String ORIGIN = "https://appassets.androidplatform.net";
    private static final String PHONE = ORIGIN + "/offline/phone.html";
    private static final String CONNECTED = ORIGIN + "/index.html";
    private static final int OPEN = 1, SAVE = 2;
    private static final Executor EXPORTS = Executors.newSingleThreadExecutor();
    private final ArrayList<Bundle> downloads = new ArrayList<>();
    private String filename;
    private WebView web;
    private ValueCallback<Uri[]> picker;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        if (state != null && state.containsKey("downloads")) {
            downloads.addAll(state.getParcelableArrayList("downloads"));
        } else {
            // A force-stop can abandon a picker without returning a result.
            File cache = getCacheDir();
            EXPORTS.execute(() -> {
                File[] leftovers = cache.listFiles((dir, name) -> name.startsWith("bs-export-"));
                if (leftovers != null) for (File file : leftovers) file.delete();
            });
        }
        web = new WebView(this);
        var container = new android.widget.FrameLayout(this);
        container.addView(web);
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            container.setOnApplyWindowInsetsListener((view, insets) -> {
                var edges = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime()
                        | WindowInsets.Type.displayCutout());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(container);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        var assets = new WebViewAssetLoader.Builder()
                .addPathHandler("/", new WebViewAssetLoader.AssetsPathHandler(this)).build();
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String target = request.getUrl().toString();
                return !request.isForMainFrame() || !(target.equals(PHONE) || target.equals(CONNECTED));
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                var response = assets.shouldInterceptRequest(uri);
                if (response == null) return null;
                String path = uri.getPath();
                if (path.endsWith(".wasm")) response.setMimeType("application/wasm");
                if (path.endsWith(".js")) response.setMimeType("text/javascript");
                if (path.equals("/index.html")) {
                    response.setResponseHeaders(Collections.singletonMap("Content-Security-Policy",
                            "default-src 'self'; connect-src https: wss:; img-src 'self' blob: data:; "
                            + "style-src 'self' 'unsafe-inline'; frame-src 'none'; object-src 'none'; base-uri 'none'"));
                }
                return response;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                                       FileChooserParams params) {
                if (picker != null) return false;
                picker = callback;
                Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType(PHONE.equals(view.getUrl()) ? "image/*" : "*/*")
                        .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE);
                try { startActivityForResult(intent, OPEN); }
                catch (ActivityNotFoundException e) { picker = null; callback.onReceiveValue(null); toast("No file picker available."); }
                return true;
            }
        });
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)
                || !WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_ARRAY_BUFFER)) {
            new AlertDialog.Builder(this).setMessage("Update Android System WebView to use BadShop.")
                    .setPositiveButton("Close", (dialog, which) -> finish()).setCancelable(false).show();
            return;
        }
        WebViewCompat.addWebMessageListener(web, "BadShopSave", Collections.singleton(ORIGIN),
                (view, message, origin, main, reply) -> {
                    if (!main) return;
                    if (message.getType() == WebMessageCompat.TYPE_STRING) {
                        filename = message.getData();
                    } else if (filename != null) {
                        queueSave(filename, message.getArrayBuffer());
                        filename = null;
                    }
                });
        if (Build.VERSION.SDK_INT >= 33) getOnBackInvokedDispatcher().registerOnBackInvokedCallback(0, this::back);
        web.loadUrl(PHONE);
    }

    // Documents can outlive our process. Save only queue metadata, never large blobs, in Binder.
    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putParcelableArrayList("downloads", new ArrayList<>(downloads));
    }

    private File pendingFile(Bundle item) {
        return new File(getCacheDir(), "bs-export-" + item.getString("id"));
    }

    private void cancelSaves(String message) {
        for (Bundle item : downloads) {
            File file = pendingFile(item);
            EXPORTS.execute(file::delete);
        }
        downloads.clear();
        toast(message);
    }

    // A hosted image download may be followed by a separate credits file.
    private void queueSave(String name, byte[] bytes) {
        if (downloads.size() >= 2 || bytes.length > 48 * 1024 * 1024) {
            toast("Download too large or another save in progress.");
            return;
        }
        Bundle item = new Bundle();
        item.putString("name", name.replaceAll("[^A-Za-z0-9._-]", "_"));
        item.putString("id", UUID.randomUUID().toString());
        item.putInt("size", bytes.length);
        boolean first = downloads.isEmpty();
        downloads.add(item);
        EXPORTS.execute(() -> {
            try {
                Files.write(pendingFile(item).toPath(), bytes);
            } catch (IOException | RuntimeException error) {
                pendingFile(item).delete();
            }
            if (first) runOnUiThread(() -> {
                if (!isDestroyed() && downloads.contains(item)) chooseDestination();
            });
        });
    }

    private void chooseDestination() {
        Bundle item = downloads.get(0);
        if (!pendingFile(item).isFile() || pendingFile(item).length() != item.getInt("size")) {
            cancelSaves("Could not prepare the export. Check free space and try again.");
            return;
        }
        String name = item.getString("name");
        String extension = MimeTypeMap.getFileExtensionFromUrl(name);
        String type = MimeTypeMap.getSingleton().getMimeTypeFromExtension(extension);
        Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType(type == null ? "application/octet-stream" : type).putExtra(Intent.EXTRA_TITLE, name);
        try { startActivityForResult(intent, SAVE); }
        catch (ActivityNotFoundException e) { cancelSaves("No file picker available."); }
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == OPEN && picker != null) {
            Uri[] uris = WebChromeClient.FileChooserParams.parseResult(result, data);
            if (result == RESULT_OK && data != null && data.getClipData() != null) {
                var items = data.getClipData();
                uris = new Uri[items.getItemCount()];
                for (int i = 0; i < uris.length; i++) uris[i] = items.getItemAt(i).getUri();
            }
            if (uris != null) for (Uri uri : uris) {
                if (uri == null || !"content".equals(uri.getScheme())) { uris = null; break; }
            }
            picker.onReceiveValue(uris);
            picker = null;
        } else if (request == SAVE) {
            Uri uri = data == null ? null : data.getData();
            if (result != RESULT_OK || uri == null || !"content".equals(uri.getScheme())) {
                cancelSaves("Save cancelled.");
                return;
            }
            if (downloads.isEmpty()) {
                toast("Export interrupted. Please save the file again.");
                return;
            }
            Bundle item = downloads.get(0);
            File file = pendingFile(item);
            EXPORTS.execute(() -> {
                try {
                    if (!file.isFile() || file.length() != item.getInt("size")) throw new IOException();
                    try (OutputStream stream = getContentResolver().openOutputStream(uri, "wt")) {
                        if (stream == null) throw new IOException();
                        Files.copy(file.toPath(), stream);
                    }
                } catch (IOException | RuntimeException error) {
                    runOnUiThread(() -> cancelSaves("Save failed. Check space or choose another folder."));
                    return;
                }
                file.delete();
                toast("Saved " + item.getString("name"));
                runOnUiThread(() -> {
                    downloads.remove(item);
                    if (!downloads.isEmpty() && !isDestroyed()) chooseDestination();
                });
            });
        }
    }

    private void toast(String message) {
        runOnUiThread(() -> Toast.makeText(getApplicationContext(), message, Toast.LENGTH_SHORT).show());
    }

    private void back() {
        if (!CONNECTED.equals(web.getUrl())) { finish(); return; }
        new AlertDialog.Builder(this).setTitle("Leave the server?")
                .setMessage("Save your project first. Unsent changes in this window will be lost.")
                .setNegativeButton("Stay", null)
                .setPositiveButton("Go offline", (dialog, which) -> web.loadUrl(PHONE)).show();
    }
    @Override public void onBackPressed() { back(); }
    @Override protected void onDestroy() {
        if (picker != null) picker.onReceiveValue(null);
        web.destroy();
        super.onDestroy();
    }
}
