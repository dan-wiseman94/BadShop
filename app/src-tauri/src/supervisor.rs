//! Owns the core process. Closing stdin is its cross-platform graceful shutdown protocol.
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, OpenOptions},
    io::{BufRead, BufReader, Read, Seek, SeekFrom, Write},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc, Condvar, Mutex},
    thread,
    time::{Duration, Instant},
};

const LOG_LIMIT: u64 = 2 * 1024 * 1024;
static LOG_WRITE_LOCK: Mutex<()> = Mutex::new(());

fn open_private_append(path: &std::path::Path) -> std::io::Result<fs::File> {
    let mut opts = OpenOptions::new();
    opts.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
        opts.mode(0o600);
        let file = opts.open(path)?;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
        return Ok(file);
    }
    #[cfg(not(unix))]
    {
        opts.open(path)
    }
}

fn drain_log(reader: &mut impl Read, path: &std::path::Path) -> std::io::Result<()> {
    let mut chunk = [0_u8; 8192];
    loop {
        let count = reader.read(&mut chunk)?;
        if count == 0 {
            return Ok(());
        }
        // A previous process's pipe may still be draining after restart. Open
        // the current file under the same lock instead of retaining a rotated fd.
        let _guard = LOG_WRITE_LOCK.lock().unwrap();
        let mut file = open_private_append(path)?;
        let size = file.metadata()?.len();
        if size + count as u64 > LOG_LIMIT {
            if size > LOG_LIMIT {
                // Upgrade from older versions that allowed unbounded logs.
                let mut old = fs::File::open(path)?;
                old.seek(SeekFrom::End(-(LOG_LIMIT as i64)))?;
                let mut tail = Vec::new();
                old.take(LOG_LIMIT).read_to_end(&mut tail)?;
                file.set_len(0)?;
                file.write_all(&tail)?;
            }
            drop(file);
            let previous = path.with_extension("previous.log");
            if previous.exists() {
                fs::remove_file(&previous)?;
            }
            fs::rename(path, &previous)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = fs::set_permissions(&previous, fs::Permissions::from_mode(0o600));
            }
            file = open_private_append(path)?;
        }
        file.write_all(&chunk[..count])?;
    }
}

fn read_tail_lines(path: &std::path::Path) -> std::io::Result<Vec<String>> {
    let mut file = fs::File::open(path)?;
    let len = file.metadata()?.len();
    let start = len.saturating_sub(64 * 1024);
    file.seek(SeekFrom::Start(start))?;
    let mut bytes = Vec::new();
    file.take(64 * 1024).read_to_end(&mut bytes)?;
    let slice = if start > 0 {
        match bytes.iter().position(|&b| b == b'\n') {
            Some(pos) => &bytes[pos + 1..],
            None => &bytes[..],
        }
    } else {
        &bytes[..]
    };
    let text = String::from_utf8_lossy(slice);
    let mut lines = text
        .lines()
        .rev()
        .take(200)
        .map(String::from)
        .collect::<Vec<_>>();
    lines.reverse();
    Ok(lines)
}

pub fn log_tail(path: &std::path::Path) -> std::io::Result<String> {
    let lines = match read_tail_lines(path) {
        Ok(lines) if !lines.is_empty() => lines,
        Ok(_) => read_tail_lines(&path.with_extension("previous.log")).unwrap_or_default(),
        Err(err) => {
            if let Ok(prev) = read_tail_lines(&path.with_extension("previous.log")) {
                if !prev.is_empty() {
                    return Ok(prev.join("\n"));
                }
            }
            return Err(err);
        }
    };
    Ok(lines.join("\n"))
}

#[derive(Clone)]
pub struct Launch {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub log_path: PathBuf,
}
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Connection {
    pub port: u16,
    pub token: String,
    #[serde(default)]
    pub log_path: String,
}
#[derive(Clone, Serialize)]
pub struct Status {
    pub state: String,
    pub attempt: usize,
    pub log_path: String,
    pub port: Option<u16>,
    pub token: Option<String>,
    pub error: Option<String>,
}
#[derive(Default)]
struct Snapshot {
    connection: Option<Connection>,
    error: Option<String>,
    stopped: bool,
}
enum Control {
    Stop,
    Restart,
}
pub struct Supervisor {
    snapshot: Arc<(Mutex<Snapshot>, Condvar)>,
    control: mpsc::Sender<Control>,
    thread: Mutex<Option<thread::JoinHandle<()>>>,
}

pub fn parse_handshake(line: &str, log_path: &std::path::Path) -> Result<Connection, String> {
    let mut c: Connection =
        serde_json::from_str(line).map_err(|_| "The core sent an invalid startup response")?;
    if c.port == 0 || c.token.len() < 16 || c.token.len() > 1024 {
        return Err("The core sent invalid connection details".into());
    }
    c.log_path = log_path.to_string_lossy().into();
    Ok(c)
}

#[cfg(windows)]
struct WinJob(std::os::windows::io::RawHandle);
#[cfg(windows)]
unsafe impl Send for WinJob {}
#[cfg(windows)]
impl WinJob {
    fn assign(child: &Child) -> Option<Self> {
        use std::os::windows::io::AsRawHandle;
        #[repr(C)]
        #[derive(Default)]
        struct BasicLimitInfo {
            per_process_user_time_limit: i64,
            per_job_user_time_limit: i64,
            limit_flags: u32,
            minimum_working_set_size: usize,
            maximum_working_set_size: usize,
            active_process_limit: u32,
            affinity: usize,
            priority_class: u32,
            scheduling_class: u32,
        }
        #[repr(C)]
        #[derive(Default)]
        struct IoCounters {
            read_ops: u64,
            write_ops: u64,
            other_ops: u64,
            read_bytes: u64,
            write_bytes: u64,
            other_bytes: u64,
        }
        #[repr(C)]
        #[derive(Default)]
        struct ExtendedLimitInfo {
            basic: BasicLimitInfo,
            io_info: IoCounters,
            process_memory_limit: usize,
            job_memory_limit: usize,
            peak_process_memory_used: usize,
            peak_job_memory_used: usize,
        }
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn CreateJobObjectW(
                attrs: *const core::ffi::c_void,
                name: *const u16,
            ) -> std::os::windows::io::RawHandle;
            fn SetInformationJobObject(
                job: std::os::windows::io::RawHandle,
                class: i32,
                info: *const core::ffi::c_void,
                len: u32,
            ) -> i32;
            fn AssignProcessToJobObject(
                job: std::os::windows::io::RawHandle,
                process: std::os::windows::io::RawHandle,
            ) -> i32;
            fn CloseHandle(handle: std::os::windows::io::RawHandle) -> i32;
        }
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job.is_null() {
                return None;
            }
            let mut info = ExtendedLimitInfo::default();
            info.basic.limit_flags = 0x00002000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if SetInformationJobObject(
                job,
                9, // JobObjectExtendedLimitInformation
                (&info as *const ExtendedLimitInfo).cast(),
                std::mem::size_of::<ExtendedLimitInfo>() as u32,
            ) == 0
                || AssignProcessToJobObject(job, child.as_raw_handle()) == 0
            {
                CloseHandle(job);
                return None;
            }
            Some(Self(job))
        }
    }

    fn kill_all(&mut self) {
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn TerminateJobObject(job: std::os::windows::io::RawHandle, exit_code: u32) -> i32;
            fn CloseHandle(handle: std::os::windows::io::RawHandle) -> i32;
        }
        if !self.0.is_null() {
            unsafe {
                TerminateJobObject(self.0, 1);
                CloseHandle(self.0);
            }
            self.0 = std::ptr::null_mut();
        }
    }
}
#[cfg(windows)]
impl Drop for WinJob {
    fn drop(&mut self) {
        self.kill_all();
    }
}

fn terminate(child: &mut Child) {
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline {
        if matches!(child.try_wait(), Ok(Some(_))) {
            kill_group(child);
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    kill_group(child);
    let _ = child.wait();
}

fn kill_group(_child: &Child) {
    #[cfg(unix)]
    {
        // The source launcher (uv) may exit before its Python child. Each launch
        // has its own group; never target the desktop's or caller's group.
        unsafe extern "C" {
            fn kill(pid: i32, signal: i32) -> i32;
        }
        unsafe {
            kill(-(_child.id() as i32), 9);
        }
    }
}

impl Supervisor {
    pub fn start(launch: Launch, emit: impl Fn(Status) + Send + 'static) -> Self {
        let snapshot = Arc::new((Mutex::new(Snapshot::default()), Condvar::new()));
        let shared = snapshot.clone();
        let (tx, rx) = mpsc::channel();
        let handle = thread::spawn(move || {
            let mut attempt = 0;
            let publish = |state: &str,
                           attempt: usize,
                           connection: Option<Connection>,
                           error: Option<String>| {
                let (lock, changed) = &*shared;
                let mut data = lock.lock().unwrap();
                data.connection = connection.clone();
                data.error = error.clone();
                data.stopped = state == "stopped";
                changed.notify_all();
                drop(data);
                emit(Status {
                    state: state.into(),
                    attempt,
                    log_path: launch.log_path.to_string_lossy().into(),
                    port: connection.as_ref().map(|c| c.port),
                    token: connection.map(|c| c.token),
                    error,
                });
            };
            loop {
                publish("starting", attempt, None, None);
                let launched = (|| -> Result<_, String> {
                    if let Some(parent) = launch.log_path.parent() {
                        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
                    }
                    let mut cmd = Command::new(&launch.program);
                    cmd.args(&launch.args)
                        .stdin(Stdio::piped())
                        .stdout(Stdio::piped())
                        .stderr(Stdio::piped());
                    #[cfg(unix)]
                    {
                        use std::os::unix::process::CommandExt;
                        cmd.process_group(0);
                    }
                    #[cfg(windows)]
                    {
                        use std::os::windows::process::CommandExt;
                        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
                    }
                    let mut child = cmd.spawn().map_err(|e| format!("Can't start core: {e}"))?;
                    #[cfg(windows)]
                    let job = WinJob::assign(&child);
                    let stdout = child.stdout.take().unwrap();
                    let mut stderr = child.stderr.take().unwrap();
                    let log_path = launch.log_path.clone();
                    thread::spawn(move || {
                        if drain_log(&mut stderr, &log_path).is_err() {
                            // A full/unwritable log disk must not block the core's stderr pipe.
                            let _ = std::io::copy(&mut stderr, &mut std::io::sink());
                        }
                    });
                    let (ready_tx, ready_rx) = mpsc::channel();
                    thread::spawn(move || {
                        let mut reader = BufReader::new(stdout);
                        let mut line = String::new();
                        let result = reader
                            .by_ref()
                            .take(65536)
                            .read_line(&mut line)
                            .map_err(|e| e.to_string())
                            .map(|_| line);
                        let _ = ready_tx.send(result);
                        // Keep draining if a dependency prints after startup, so its pipe cannot fill.
                        let _ = std::io::copy(&mut reader, &mut std::io::sink());
                    });
                    #[cfg(windows)]
                    return Ok(((child, job), ready_rx));
                    #[cfg(not(windows))]
                    Ok(((child, ()), ready_rx))
                })();
                let mut restart = false;
                let mut failure = None;
                let mut ready_since: Option<Instant> = None;
                match launched {
                    Err(e) => failure = Some(e),
                    Ok(((mut child, mut _job), ready)) => {
                        let deadline = Instant::now() + Duration::from_secs(30);
                        let mut connected = false;
                        loop {
                            match rx.try_recv() {
                                Ok(Control::Stop) | Err(mpsc::TryRecvError::Disconnected) => {
                                    terminate(&mut child);
                                    #[cfg(windows)]
                                    if let Some(mut j) = _job.take() {
                                        j.kill_all();
                                    }
                                    publish("stopped", attempt, None, None);
                                    return;
                                }
                                Ok(Control::Restart) => {
                                    restart = true;
                                    break;
                                }
                                Err(mpsc::TryRecvError::Empty) => {}
                            }
                            if !connected {
                                match ready.try_recv() {
                                    Ok(Ok(line)) => {
                                        match parse_handshake(&line, &launch.log_path) {
                                            Ok(c) => {
                                                publish("ready", attempt, Some(c), None);
                                                connected = true;
                                                ready_since = Some(Instant::now());
                                            }
                                            Err(e) => {
                                                failure = Some(e);
                                                break;
                                            }
                                        }
                                    }
                                    Ok(Err(e)) => {
                                        failure = Some(e);
                                        break;
                                    }
                                    Err(mpsc::TryRecvError::Disconnected) => {
                                        failure = Some("The core closed during startup".into());
                                        break;
                                    }
                                    Err(mpsc::TryRecvError::Empty)
                                        if Instant::now() >= deadline =>
                                    {
                                        failure =
                                            Some("The core did not start within 30 seconds".into());
                                        break;
                                    }
                                    _ => {}
                                }
                            }
                            match child.try_wait() {
                                Ok(Some(status)) => {
                                    failure = Some(format!("The core exited ({status})"));
                                    break;
                                }
                                Err(e) => {
                                    failure = Some(format!("Can't check core status: {e}"));
                                    break;
                                }
                                _ => {}
                            }
                            thread::sleep(Duration::from_millis(50));
                        }
                        terminate(&mut child);
                        #[cfg(windows)]
                        if let Some(mut j) = _job.take() {
                            j.kill_all();
                        }
                    }
                }
                if ready_since.is_some_and(|t| t.elapsed() >= Duration::from_secs(30)) {
                    attempt = 0;
                }
                if restart {
                    while let Ok(msg) = rx.try_recv() {
                        if matches!(msg, Control::Stop) {
                            publish("stopped", attempt, None, None);
                            return;
                        }
                    }
                    attempt = 0;
                    continue;
                }
                if attempt < 3 {
                    attempt += 1;
                    continue;
                }
                publish("failed", attempt, None, failure);
                match rx.recv() {
                    Ok(Control::Restart) => {
                        while let Ok(msg) = rx.try_recv() {
                            if matches!(msg, Control::Stop) {
                                publish("stopped", attempt, None, None);
                                return;
                            }
                        }
                        attempt = 0;
                    }
                    _ => {
                        publish("stopped", attempt, None, None);
                        return;
                    }
                }
            }
        });
        Self {
            snapshot,
            control: tx,
            thread: Mutex::new(Some(handle)),
        }
    }

    pub fn current_connection(&self) -> Option<Connection> {
        self.snapshot.0.lock().unwrap().connection.clone()
    }

    pub fn connection(&self) -> Result<Connection, String> {
        let (lock, changed) = &*self.snapshot;
        let (data, timeout) = changed
            .wait_timeout_while(lock.lock().unwrap(), Duration::from_secs(35), |s| {
                s.connection.is_none() && s.error.is_none() && !s.stopped
            })
            .unwrap();
        if let Some(c) = &data.connection {
            return Ok(c.clone());
        }
        if timeout.timed_out() {
            return Err("The core is still starting; check the log or retry".into());
        }
        Err(data
            .error
            .clone()
            .unwrap_or_else(|| "The core has stopped".into()))
    }
    pub fn restart(&self) -> Result<(), String> {
        {
            let mut s = self.snapshot.0.lock().unwrap();
            s.connection = None;
            s.error = None;
        }
        self.control
            .send(Control::Restart)
            .map_err(|_| "The core supervisor has stopped".into())
    }
    pub fn stop(&self) {
        let _ = self.control.send(Control::Stop);
        if let Some(handle) = self.thread.lock().unwrap().take() {
            let _ = handle.join();
        }
    }
}
impl Drop for Supervisor {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn logs_rotate_during_one_process_and_diagnostics_read_only_a_tail() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("shell.log");
        let mut bytes = vec![b'x'; (LOG_LIMIT * 3) as usize];
        bytes.extend_from_slice(b"\nlast diagnostic\n");
        drain_log(&mut bytes.as_slice(), &path).unwrap();
        assert!(path.metadata().unwrap().len() <= LOG_LIMIT);
        assert!(
            path.with_extension("previous.log")
                .metadata()
                .unwrap()
                .len()
                <= LOG_LIMIT
        );
        assert!(log_tail(&path).unwrap().ends_with("last diagnostic"));
        let mut large = fs::File::create(&path).unwrap();
        large.set_len(100 * LOG_LIMIT).unwrap();
        large.seek(SeekFrom::End(0)).unwrap();
        large.write_all(b"\xff\nrecent\n").unwrap();
        let tail = log_tail(&path).unwrap();
        assert!(tail.len() < 65540 && tail.ends_with("recent"));
        drop(large);
        drain_log(&mut b"after upgrade\n".as_slice(), &path).unwrap();
        assert_eq!(log_tail(&path).unwrap(), "after upgrade");
        assert_eq!(
            path.with_extension("previous.log")
                .metadata()
                .unwrap()
                .len(),
            LOG_LIMIT
        );
    }

    #[test]
    fn handshake_rejects_invalid_and_attaches_log() {
        let path = PathBuf::from("log.txt");
        for line in [
            "bad",
            r#"{"port":0,"token":"abcdefghijklmnop"}"#,
            r#"{"port":1234,"token":"x"}"#,
        ] {
            assert!(parse_handshake(line, &path).is_err());
        }
        let c = parse_handshake(r#"{"port":1234,"token":"abcdefghijklmnop"}"#, &path).unwrap();
        assert_eq!(c.port, 1234);
        assert_eq!(c.log_path, "log.txt");
    }
    #[test]
    fn missing_binary_stops_after_three_restarts_and_can_close() {
        let dir = tempfile::tempdir().unwrap();
        let (tx, rx) = mpsc::channel();
        let supervisor = Supervisor::start(
            Launch {
                program: dir.path().join("missing"),
                args: vec![],
                log_path: dir.path().join("log"),
            },
            move |s| {
                tx.send(s).unwrap();
            },
        );
        let mut starts = 0;
        loop {
            let status = rx.recv_timeout(Duration::from_secs(5)).unwrap();
            if status.state == "starting" {
                starts += 1;
            }
            if status.state == "failed" {
                break;
            }
        }
        assert_eq!(starts, 4);
        assert!(supervisor.connection().is_err());
        supervisor.stop();
    }
    #[cfg(unix)]
    #[test]
    fn stops_a_live_child_by_closing_stdin() {
        let dir = tempfile::tempdir().unwrap();
        let supervisor = Supervisor::start(
            Launch {
                program: "/bin/sh".into(),
                args: vec![
                    "-c".into(),
                    "echo '{\"port\":1234,\"token\":\"abcdefghijklmnop\"}'; cat >/dev/null".into(),
                ],
                log_path: dir.path().join("log"),
            },
            |_| {},
        );
        assert_eq!(supervisor.connection().unwrap().port, 1234);
        let start = Instant::now();
        supervisor.stop();
        assert!(start.elapsed() < Duration::from_secs(2));
    }

    #[cfg(unix)]
    #[test]
    fn termination_drains_descendants_after_wrapper_exits() {
        use std::os::unix::process::CommandExt;
        let dir = tempfile::tempdir().unwrap();
        let pidfile = dir.path().join("pid");
        let mut child = Command::new("/bin/sh")
            .args([
                "-c",
                "sleep 120 & echo $! > \"$1\"",
                "_",
                pidfile.to_str().unwrap(),
            ])
            .stdin(Stdio::piped())
            .process_group(0)
            .spawn()
            .unwrap();
        assert!(child.wait().unwrap().success());
        let pid = fs::read_to_string(&pidfile).unwrap();
        terminate(&mut child);
        // Linux's /proc distinguishes a killed, unreaped orphan from a live child.
        #[cfg(target_os = "linux")]
        {
            let path = format!("/proc/{}/stat", pid.trim());
            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                let text = fs::read_to_string(&path).unwrap_or_default();
                if text.is_empty() || text.split(") ").nth(1).unwrap_or("").starts_with('Z') {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "core descendant survived shutdown"
                );
                thread::sleep(Duration::from_millis(10));
            }
        }
        #[cfg(not(target_os = "linux"))]
        let _ = pid;
    }
}
