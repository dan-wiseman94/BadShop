#[cfg(target_os = "macos")]
mod macos_quit;
mod supervisor;
mod update_policy;
mod updates;
use std::path::PathBuf;
use std::sync::Arc;
use supervisor::{Connection, Launch, Supervisor};
use tauri::{Emitter, Manager, State};

struct Core(Arc<Supervisor>);

#[tauri::command]
fn smoke_probe_enabled() -> bool {
    std::env::var_os("BADSHOP_SMOKE_READY_FILE").is_some()
        && std::env::var_os("BADSHOP_SMOKE_NONCE").is_some()
}

#[tauri::command]
fn smoke_capture_enabled() -> bool {
    smoke_probe_enabled() && std::env::var("BADSHOP_SMOKE_CAPTURE").as_deref() == Ok("1")
}

#[tauri::command]
fn renderer_ready(
    core: State<'_, Core>,
    ready: bool,
    session_id: String,
    revision: u64,
    unsaved: bool,
    welcome: bool,
    close_pending: bool,
    tool_count: usize,
    clipboard_pixels: bool,
    capture_pixels: Option<bool>,
) -> Result<(), String> {
    // Only the isolated native harness supplies this path. No connection token
    // or project contents are exported; ordinary startup performs no probe I/O.
    if smoke_probe_enabled() {
        let path = PathBuf::from(std::env::var_os("BADSHOP_SMOKE_READY_FILE").unwrap());
        if !ready {
            let _ = std::fs::remove_file(path);
            return Ok(());
        }
        if session_id.is_empty() || tool_count == 0 || !clipboard_pixels {
            return Err(
                "Renderer readiness requires a session, tool catalog and clipboard pixel check"
                    .into(),
            );
        }
        if smoke_capture_enabled() && capture_pixels != Some(true) {
            return Err("Native capture probe has not verified screenshot pixels".into());
        }
        let Some(connection) = core.0.current_connection() else {
            let _ = std::fs::remove_file(path);
            return Ok(());
        };
        let state = serde_json::json!({
            "nonce": std::env::var("BADSHOP_SMOKE_NONCE").map_err(|e| e.to_string())?,
            "tool_count": tool_count,
            "clipboard_pixels": clipboard_pixels,
            "capture_pixels": capture_pixels,
            "shell_pid": std::process::id(), "port": connection.port,
            "session_id": session_id, "revision": revision,
            "unsaved": unsaved, "welcome": welcome, "close_pending": close_pending,
        });
        let temporary = path.with_extension("tmp");
        std::fs::write(&temporary, state.to_string()).map_err(|e| e.to_string())?;
        std::fs::rename(temporary, path).map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
async fn core_connection(core: State<'_, Core>) -> Result<Connection, String> {
    let supervisor = core.0.clone();
    tauri::async_runtime::spawn_blocking(move || supervisor.connection())
        .await
        .map_err(|e| e.to_string())?
}
#[tauri::command]
fn core_restart(core: State<'_, Core>) -> Result<(), String> {
    core.0.restart()
}
pub(crate) fn redact_diagnostics(body: &str) -> String {
    let data_uri = regex::Regex::new(r#"(?i)data:[^\s,;]+(?:;[^\s,]+)*,[^\s"']+"#).unwrap();
    let url_user = regex::Regex::new(r#"(?i)(https?://)[^\s/@]+(?::[^\s/@]*)?@"#).unwrap();
    let url_query = regex::Regex::new(r#"(?i)(https?://[^\s?"'<>]+)\?[^\s"'<>]+"#).unwrap();
    let rel_query = regex::Regex::new(
        r#"(?i)([?&](?:api[_-]?key|key|access[_-]?token|refresh[_-]?token|token|secret|password)=)[^\s&#"']+"#,
    )
    .unwrap();
    let auth_scheme = regex::Regex::new(r#"(?i)\b(bearer|basic)\s+[^\s"',;}]+"#).unwrap();
    let assignment = regex::Regex::new(
        r#"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|authorization)\b(?:\s+provided)?[\s"':=]+)(?:(?:bearer|basic)\s+)?(?:"[^"]*"|'[^']*'|[^\s",;}]+)"#,
    )
    .unwrap();
    let standalone_tokens = regex::Regex::new(
        r#"\b(?:sk-[A-Za-z0-9_-]{12,}|pk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"#,
    )
    .unwrap();

    let value = data_uri.replace_all(body, "[REDACTED]");
    let value = url_user.replace_all(&value, "${1}[REDACTED]@");
    let value = url_query.replace_all(&value, "${1}?[REDACTED]");
    let value = rel_query.replace_all(&value, "${1}[REDACTED]");
    let value = assignment.replace_all(&value, "${1}[REDACTED]");
    let value = auth_scheme.replace_all(&value, "${1} [REDACTED]");
    standalone_tokens
        .replace_all(&value, "[REDACTED]")
        .into_owned()
}

#[tauri::command]
fn diagnostics(app: tauri::AppHandle) -> Result<String, String> {
    let log = app
        .path()
        .app_log_dir()
        .map_err(|e| e.to_string())?
        .join("shell.log");
    let body = supervisor::log_tail(&log).unwrap_or_default();
    Ok(format!(
        "badshop {}\nOS: {} {}\nLog: {}\n\n{}",
        env!("CARGO_PKG_VERSION"),
        std::env::consts::OS,
        std::env::consts::ARCH,
        log.display(),
        redact_diagnostics(&body)
    ))
}

fn launch(app: &tauri::AppHandle) -> Result<Launch, Box<dyn std::error::Error>> {
    let resource = app.path().resource_dir()?;
    let executable = if cfg!(windows) {
        "badshop-core.exe"
    } else {
        "badshop-core"
    };
    let bundled = resource
        .join("core-dist")
        .join("badshop-core")
        .join(executable);
    let log_path = app.path().app_log_dir()?.join("shell.log");
    if cfg!(debug_assertions) {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("core");
        let program = std::env::var_os("BADSHOP_UV")
            .map(PathBuf::from)
            .unwrap_or_else(|| "uv".into());
        return Ok(Launch {
            program,
            args: vec![
                "run".into(),
                "--project".into(),
                root.to_string_lossy().into(),
                "badshop-core".into(),
                "serve".into(),
            ],
            log_path,
        });
    }
    // Let the supervisor report a visible startup failure instead of aborting the window.
    Ok(Launch {
        program: bundled,
        args: vec!["serve".into()],
        log_path,
    })
}

fn start_core(app: &tauri::AppHandle) -> Result<(), Box<dyn std::error::Error>> {
    let config = launch(app)?;
    let handle = app.clone();
    let supervisor = Supervisor::start(config, move |status| {
        let _ = handle.emit("core-status", status);
    });
    app.manage(Core(Arc::new(supervisor)));
    Ok(())
}

pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(updates::Updates::default())
        .invoke_handler(tauri::generate_handler![
            core_connection,
            core_restart,
            renderer_ready,
            smoke_probe_enabled,
            smoke_capture_enabled,
            updates::update_check,
            updates::update_download,
            updates::update_cancel,
            updates::update_install,
            diagnostics
        ])
        .setup(|app| {
            #[cfg(target_os = "macos")]
            macos_quit::install(app.handle())?;
            start_core(app.handle())?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("can't initialize badshop desktop")
        .run(|app, event| {
            if let tauri::RunEvent::ExitRequested { api: _api, .. } = event {
                // macOS Quit arrives without a window-close request. Route it through
                // the same unsaved-project decision as the titlebar close button.
                // Once the frontend destroys the window, the next exit can proceed.
                #[cfg(target_os = "macos")]
                if !app
                    .state::<updates::Updates>()
                    .restarting
                    .load(std::sync::atomic::Ordering::SeqCst)
                {
                    if let Some(window) = app.get_webview_window("main") {
                        _api.prevent_exit();
                        let _ = window.close();
                        return;
                    }
                }
                app.state::<Core>().0.stop();
            } else if matches!(event, tauri::RunEvent::Exit) {
                // AppKit termination can bypass ExitRequested and deliver Exit
                // directly. stop() is idempotent and must run before the shell dies.
                app.state::<Core>().0.stop();
            }
        });
}

#[cfg(test)]
mod tests {
    use super::redact_diagnostics;

    #[test]
    fn diagnostics_redact_provider_errors_query_keys_and_auth_headers() {
        let sample = [
            "badshop 0.7.2 started on 127.0.0.1:43123",
            "Error: Incorrect API key provided: sk-proj-secret1234567890abcdef.",
            "GET https://generativelanguage.googleapis.com/v1beta/models?key=AIzaSySecret123456789012345",
            "POST /v1beta/models:generateContent?key=AIzaSyInline123456789012345",
            "Authorization: Basic dXNlcjpzZWNyZXQ=",
            "https://alice:hunter2@example.com/v1/chat",
            "token=ghp_abcdefghijklmnopqrstuvwxyz1234",
        ]
        .join("\n");
        let redacted = redact_diagnostics(&sample);
        assert!(redacted.contains("badshop 0.7.2 started on 127.0.0.1:43123"));
        for leaked in [
            "sk-proj-secret1234567890abcdef",
            "AIzaSySecret123456789012345",
            "AIzaSyInline123456789012345",
            "dXNlcjpzZWNyZXQ=",
            "hunter2",
            "ghp_abcdefghijklmnopqrstuvwxyz1234",
        ] {
            assert!(
                !redacted.contains(leaked),
                "leaked secret: {leaked} in {redacted}"
            );
        }
    }
}
