use std::path::{Path, PathBuf};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::mpsc;
use tokio::time::{timeout, Duration};

#[derive(Debug, Clone, serde::Serialize)]
pub struct ExecutionResult {
    pub stdout: String,
    pub result: Option<String>,
    pub error: Option<String>,
    pub duration_ms: u64,
    /// Base64-encoded PNG images captured from matplotlib plt.show() calls
    pub plots: Vec<String>,
    /// HTML string when the last expression was a DataFrame or Series
    pub html: Option<String>,
    /// Short model-facing text from the worker: trimmed output, short traceback
    pub summary: Option<String>,
}

#[derive(serde::Serialize)]
struct WorkerCommand {
    #[serde(rename = "type")]
    cmd_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    stream: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    path: Option<String>,
}

pub struct PythonRuntime {
    child: Child,
    stdin: tokio::process::ChildStdin,
    reader: BufReader<tokio::process::ChildStdout>,
    /// Host path of this worker's workspace (mounted at JAIL_WORKSPACE when jailed)
    workspace: PathBuf,
    /// Host dir that `install_packages` fills; read-only on the worker's PYTHONPATH
    pkgs: PathBuf,
    /// Workspace path as the worker sees it
    inside_workspace: String,
    /// Host uid the jailed worker runs as (None when unsandboxed)
    uid: Option<u32>,
    /// Interpreter, reused to run pip on the host
    python: String,
}

impl Drop for PythonRuntime {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.pkgs);
    }
}

fn nsjail_available() -> bool {
    std::process::Command::new("which")
        .arg("nsjail")
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

/// GREED_ALLOW_UNSANDBOXED=1 lets workers run without nsjail. Local dev only (nsjail is Linux-only).
fn unsandboxed_allowed() -> bool {
    std::env::var("GREED_ALLOW_UNSANDBOXED").as_deref() == Ok("1")
}

#[derive(Debug, PartialEq)]
pub enum SandboxMode {
    Jailed,
    Unsandboxed,
}

const NO_SANDBOX_ERR: &str =
    "nsjail not found: refusing to run user code unsandboxed (set GREED_ALLOW_UNSANDBOXED=1 for local dev only)";

fn decide_sandbox(nsjail: bool, allow_unsandboxed: bool) -> Result<SandboxMode, String> {
    match (nsjail, allow_unsandboxed) {
        (true, _) => Ok(SandboxMode::Jailed),
        (false, true) => Ok(SandboxMode::Unsandboxed),
        (false, false) => Err(NO_SANDBOX_ERR.into()),
    }
}

const JAIL_WORKSPACE: &str = "/workspace";
const CHECKPOINT_FILE: &str = ".greed-checkpoint.dill";
const RESTORE_FILE: &str = ".greed-restore.dill";
const JAIL_PKGS: &str = "/pkgs";

/// System paths the worker may read. Nothing else on the host is visible in the jail:
/// not the app dir, the database, checkpoints, or other sessions' workspaces.
const JAIL_RO_PATHS: &[&str] = &[
    "/usr", "/lib", "/lib64", "/bin",
    "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d",
    "/etc/alternatives", "/etc/fonts", "/etc/localtime",
];

static NEXT_JAIL_UID: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);

/// Each jailed worker runs as its own host uid, so workers can't touch each other's
/// files or share process limits.
fn next_jail_uid() -> u32 {
    200_000 + NEXT_JAIL_UID.fetch_add(1, std::sync::atomic::Ordering::Relaxed) % 50_000
}

/// CPU-seconds a worker may use over its whole life (background threads included).
fn session_cpu_seconds() -> String {
    std::env::var("GREED_SESSION_CPU_SECONDS").unwrap_or_else(|_| "600".into())
}

const WORKER_ENV: &[(&str, &str)] = &[
    ("GREED_PRELOAD", "1"),
    ("GREED_MAX_MEMORY_MB", "2048"),
    ("GREED_MAX_CPU_SECONDS", "30"),
    ("PYTHONDONTWRITEBYTECODE", "1"),
    ("MPLBACKEND", "Agg"),
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
];

/// `python_path worker_path` inside a fresh jail.
fn jail_command(workspace: &Path, pkgs: &Path, uid: u32, python_path: &str, worker_path: &str) -> std::process::Command {
    let mut cmd = std::process::Command::new("nsjail");
    cmd.args(["--mode", "o", "--log", "/dev/null", "--quiet"])
        .args(["--user", &format!("1000:{uid}:1"), "--group", &format!("1000:{uid}:1")])
        .arg("--disable_proc")
        .args(["--cwd", JAIL_WORKSPACE])
        .args(["--max_cpus", "1"])
        // Address space, not RAM: numpy+pandas+sklearn+matplotlib reserve >1 GB on arm64.
        // ponytail: real per-session RAM caps need cgroups (nsjail --cgroup_mem_max).
        .args(["--rlimit_as", "2048"])
        .args(["--rlimit_nofile", "128"])
        .args(["--rlimit_nproc", "64"])      // per uid, and every worker has its own uid
        .args(["--rlimit_fsize", "256"])     // MB per file
        .args(["--rlimit_cpu", &session_cpu_seconds()])
        .args(["--time_limit", "0"]);
    for p in JAIL_RO_PATHS.iter().filter(|p| Path::new(p).exists()) {
        cmd.args(["-R", p]);
    }
    // The interpreter's venv, if any (python_path = <venv>/bin/python3)
    if let Some(venv) = Path::new(python_path).parent().and_then(|b| b.parent()) {
        if venv.join("pyvenv.cfg").exists() {
            cmd.args(["-R", &venv.to_string_lossy()]);
        }
    }
    if let Some(dir) = Path::new(worker_path).parent() {
        cmd.args(["-R", &dir.to_string_lossy()]);
    }
    cmd.args(["-R", &format!("{}:{}", pkgs.display(), JAIL_PKGS)])
        .args(["-B", &format!("{}:{}", workspace.display(), JAIL_WORKSPACE)])
        .args(["-B", "/dev/null", "-R", "/dev/urandom", "-R", "/dev/zero"])
        .args(["-T", "/tmp", "-T", "/dev/shm"]);
    for (k, v) in WORKER_ENV {
        cmd.args(["--env", &format!("{k}={v}")]);
    }
    cmd.args(["--env", &format!("GREED_WORKSPACE={JAIL_WORKSPACE}")])
        .args(["--env", &format!("HOME={JAIL_WORKSPACE}")])
        .args(["--env", &format!("PYTHONPATH={JAIL_PKGS}")])
        .arg("--")
        .arg(python_path)
        .arg(worker_path);
    cmd
}

/// Startup check: decide the sandbox mode and, when jailed, prove the jail actually
/// works on this host and hides what it must hide.
pub fn sandbox_self_test(python_path: &str, worker_path: &str) -> Result<SandboxMode, String> {
    let mode = decide_sandbox(nsjail_available(), unsandboxed_allowed())?;
    if mode == SandboxMode::Jailed {
        let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
        let (ws, pkgs) = (dir.path().join("ws"), dir.path().join("pkgs"));
        let uid = next_jail_uid();
        for d in [&ws, &pkgs] {
            std::fs::create_dir_all(d).map_err(|e| e.to_string())?;
            std::os::unix::fs::chown(d, Some(uid), Some(uid)).map_err(|e| e.to_string())?;
        }
        // A real worker must start, and must not see the server binary (the app dir is
        // hidden except for the mounted worker script)
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        let code = format!("import os\nprint(os.path.exists({:?}))", exe.to_string_lossy());
        let probe = format!("{}\n", serde_json::json!({ "type": "execute", "code": code }));
        let mut child = jail_command(&ws, &pkgs, uid, python_path, worker_path)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .map_err(|e| format!("nsjail self-test could not run: {}", e))?;
        {
            use std::io::Write;
            let _ = child.stdin.take().map(|mut i| i.write_all(probe.as_bytes()));
        }
        let out = child.wait_with_output().map_err(|e| e.to_string())?;
        let stdout = String::from_utf8_lossy(&out.stdout);
        if !stdout.contains("\"ready\"") || !stdout.contains("False") {
            return Err(format!(
                "nsjail self-test failed ({}): stdout={} stderr={}",
                out.status,
                stdout.trim(),
                String::from_utf8_lossy(&out.stderr).trim()
            ));
        }
    }
    Ok(mode)
}

fn spawn_direct(
    workspace: &Path,
    pkgs: &Path,
    worker_path: &str,
    python_path: &str,
) -> Result<Child, String> {
    Command::new(python_path)
        .arg(worker_path)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .envs(WORKER_ENV.iter().copied())
        .env("GREED_WORKSPACE", workspace)
        .env("PYTHONPATH", pkgs)
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| format!("Failed to spawn Python worker: {}", e))
}

/// Files the server reads or writes in a workspace are direct children only, and never
/// through a symlink: the worker owns the workspace and could plant one pointing at
/// host files.
pub fn workspace_file_name(name: &str) -> Option<&str> {
    let ok = !name.is_empty() && name != "." && name != ".." && !name.contains('/') && !name.contains('\0');
    ok.then_some(name)
}

fn open_nofollow(path: &Path, write: bool) -> std::io::Result<std::fs::File> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut o = std::fs::OpenOptions::new();
    if write {
        // create_new (O_EXCL) never follows a symlink; remove any old entry first
        let _ = std::fs::remove_file(path);
        o.write(true).create_new(true);
    } else {
        o.read(true);
    }
    o.custom_flags(libc::O_NOFOLLOW).open(path)
}

pub fn read_workspace_file(workspace: &Path, name: &str) -> std::io::Result<Vec<u8>> {
    use std::io::Read;
    let name = workspace_file_name(name).ok_or(std::io::ErrorKind::InvalidInput)?;
    let mut f = open_nofollow(&workspace.join(name), false)?;
    if !f.metadata()?.is_file() {
        return Err(std::io::ErrorKind::InvalidInput.into());
    }
    let mut buf = Vec::new();
    f.read_to_end(&mut buf)?;
    Ok(buf)
}

pub fn write_workspace_file(workspace: &Path, name: &str, data: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    let name = workspace_file_name(name).ok_or(std::io::ErrorKind::InvalidInput)?;
    open_nofollow(&workspace.join(name), true)?.write_all(data)
}

/// pip arguments must be package specs, never options (`-r /etc/...`, `--index-url`).
pub fn valid_package_spec(p: &str) -> bool {
    p.chars().next().is_some_and(|c| c.is_ascii_alphanumeric())
        && p.len() <= 100
        && p.chars().all(|c| c.is_ascii_alphanumeric() || "._-[],=<>!~".contains(c))
}

impl PythonRuntime {
    pub async fn spawn(
        workspace: &PathBuf,
        worker_path: &str,
        python_path: &str,
    ) -> Result<Self, String> {
        let pkgs = std::env::temp_dir()
            .join("greed-compute")
            .join("pkgs")
            .join(uuid::Uuid::new_v4().to_string());
        for d in [workspace, &pkgs] {
            std::fs::create_dir_all(d).map_err(|e| format!("Failed to create {}: {}", d.display(), e))?;
        }
        let (mut child, inside_workspace, uid) = match decide_sandbox(nsjail_available(), unsandboxed_allowed())? {
            SandboxMode::Jailed => {
                let uid = next_jail_uid();
                for d in [workspace, &pkgs] {
                    std::os::unix::fs::chown(d, Some(uid), Some(uid))
                        .map_err(|e| format!("Failed to chown {}: {}", d.display(), e))?;
                }
                let child = Command::from(jail_command(workspace, &pkgs, uid, python_path, worker_path))
                    .stdin(std::process::Stdio::piped())
                    .stdout(std::process::Stdio::piped())
                    .stderr(std::process::Stdio::null())
                    .kill_on_drop(true)
                    .spawn()
                    .map_err(|e| format!("Failed to spawn jailed Python worker: {}", e))?;
                (child, JAIL_WORKSPACE.to_string(), Some(uid))
            }
            SandboxMode::Unsandboxed => (
                spawn_direct(workspace, &pkgs, worker_path, python_path)?,
                workspace.to_string_lossy().to_string(),
                None,
            ),
        };

        let stdin = child.stdin.take().ok_or("Failed to capture worker stdin")?;
        let stdout = child
            .stdout
            .take()
            .ok_or("Failed to capture worker stdout")?;
        let mut reader = BufReader::new(stdout);

        // Wait for {"type": "ready"} with 30s timeout
        let mut line = String::new();
        let read_result = timeout(Duration::from_secs(30), reader.read_line(&mut line)).await;

        match read_result {
            Ok(Ok(0)) => return Err("Worker process exited before sending ready signal".into()),
            Ok(Ok(_)) => {
                let msg: serde_json::Value = serde_json::from_str(line.trim())
                    .map_err(|e| format!("Invalid ready message from worker: {}", e))?;
                if msg.get("type").and_then(|v| v.as_str()) != Some("ready") {
                    return Err(format!(
                        "Expected ready signal from worker, got: {}",
                        line.trim()
                    ));
                }
            }
            Ok(Err(e)) => return Err(format!("IO error reading worker ready signal: {}", e)),
            Err(_) => return Err("Timeout waiting for worker ready signal (30s)".into()),
        }

        Ok(Self {
            child,
            stdin,
            reader,
            workspace: workspace.clone(),
            pkgs,
            inside_workspace,
            uid,
            python: python_path.to_string(),
        })
    }

    pub fn workspace(&self) -> &PathBuf {
        &self.workspace
    }

    fn inside(&self, name: &str) -> String {
        format!("{}/{}", self.inside_workspace.trim_end_matches('/'), name)
    }

    pub async fn execute(&mut self, code: &str) -> ExecutionResult {
        let cmd = WorkerCommand {
            cmd_type: "execute".to_string(),
            code: Some(code.to_string()),
            stream: Some(false),
            path: None,
        };

        let mut cmd_json =
            serde_json::to_string(&cmd).unwrap_or_else(|_| r#"{"type":"execute","code":""}"#.to_string());
        cmd_json.push('\n');

        // Send command to worker
        if let Err(e) = self.stdin.write_all(cmd_json.as_bytes()).await {
            return ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some(format!("Failed to write to worker stdin: {}", e)),
                duration_ms: 0,
                plots: vec![],
                html: None,
                summary: None,
            };
        }
        if let Err(e) = self.stdin.flush().await {
            return ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some(format!("Failed to flush worker stdin: {}", e)),
                duration_ms: 0,
                plots: vec![],
                html: None,
                summary: None,
            };
        }

        // Read response with 35s timeout
        let mut line = String::new();
        let read_result = timeout(Duration::from_secs(35), self.reader.read_line(&mut line)).await;

        match read_result {
            Ok(Ok(0)) => ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some("Worker process died during execution".to_string()),
                duration_ms: 0,
                plots: vec![],
                html: None,
                summary: None,
            },
            Ok(Ok(_)) => {
                match serde_json::from_str::<serde_json::Value>(line.trim()) {
                    Ok(msg) => ExecutionResult {
                        stdout: msg
                            .get("stdout")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string(),
                        result: msg
                            .get("result")
                            .and_then(|v| v.as_str())
                            .map(|s| s.to_string()),
                        error: msg
                            .get("error")
                            .and_then(|v| {
                                if v.is_null() {
                                    None
                                } else {
                                    v.as_str().map(|s| s.to_string())
                                }
                            }),
                        duration_ms: msg
                            .get("duration_ms")
                            .and_then(|v| v.as_u64())
                            .unwrap_or(0),
                        plots: msg
                            .get("plots")
                            .and_then(|v| v.as_array())
                            .map(|arr| {
                                arr.iter()
                                    .filter_map(|v| v.as_str().map(|s| s.to_string()))
                                    .collect()
                            })
                            .unwrap_or_default(),
                        html: msg
                            .get("html")
                            .and_then(|v| {
                                if v.is_null() { None } else { v.as_str().map(|s| s.to_string()) }
                            }),
                        summary: msg.get("summary").and_then(|v| v.as_str()).map(|s| s.to_string()),
                    },
                    Err(e) => ExecutionResult {
                        stdout: String::new(),
                        result: None,
                        error: Some(format!("Invalid JSON from worker: {}", e)),
                        duration_ms: 0,
                        plots: vec![],
                        html: None,
                        summary: None,
                    },
                }
            }
            Ok(Err(e)) => ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some(format!("IO error reading from worker: {}", e)),
                duration_ms: 0,
                plots: vec![],
                html: None,
                summary: None,
            },
            Err(_) => { let _ = self.child.start_kill(); ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some("Execution timed out (35s); the session's worker was stopped".to_string()),
                duration_ms: 35_000,
                plots: vec![],
                html: None,
                summary: None,
            }},
        }
    }

    /// Streaming execution — sends {"type":"stream"} lines to `tx` as they arrive,
    /// then returns the final ExecutionResult when {"type":"result"} is received.
    pub async fn execute_streaming(
        &mut self,
        code: &str,
        tx: mpsc::Sender<String>,
    ) -> ExecutionResult {
        let cmd = WorkerCommand {
            cmd_type: "execute".to_string(),
            code: Some(code.to_string()),
            stream: Some(true),
            path: None,
        };

        let mut cmd_json = serde_json::to_string(&cmd)
            .unwrap_or_else(|_| r#"{"type":"execute","code":"","stream":true}"#.to_string());
        cmd_json.push('\n');

        if self.stdin.write_all(cmd_json.as_bytes()).await.is_err()
            || self.stdin.flush().await.is_err()
        {
            return ExecutionResult {
                stdout: String::new(),
                result: None,
                error: Some("Failed to send execute command".into()),
                duration_ms: 0,
                plots: vec![],
                html: None,
                summary: None,
            };
        }

        // Read lines until we get {"type":"result"}. Intermediate {"type":"stream"}
        // lines are forwarded to the SSE channel.
        let deadline = Duration::from_secs(35);
        loop {
            let mut line = String::new();
            match timeout(deadline, self.reader.read_line(&mut line)).await {
                Ok(Ok(0)) => {
                    return ExecutionResult {
                        stdout: String::new(),
                        result: None,
                        error: Some("Worker process died during execution".into()),
                        duration_ms: 0,
                        plots: vec![],
                        html: None,
                        summary: None,
                    };
                }
                Ok(Ok(_)) => {
                    let trimmed = line.trim();
                    if let Ok(msg) = serde_json::from_str::<serde_json::Value>(trimmed) {
                        match msg.get("type").and_then(|v| v.as_str()) {
                            Some("stream") => {
                                // Forward stream chunk to SSE channel; ignore send errors
                                // (client may have disconnected).
                                let _ = tx.send(trimmed.to_string()).await;
                            }
                            Some("result") => {
                                return ExecutionResult {
                                    stdout: msg.get("stdout").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                                    result: msg.get("result").and_then(|v| v.as_str()).map(|s| s.to_string()),
                                    error: msg.get("error").and_then(|v| if v.is_null() { None } else { v.as_str().map(|s| s.to_string()) }),
                                    duration_ms: msg.get("duration_ms").and_then(|v| v.as_u64()).unwrap_or(0),
                                    plots: msg.get("plots").and_then(|v| v.as_array())
                                        .map(|arr| arr.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect())
                                        .unwrap_or_default(),
                                    html: msg.get("html").and_then(|v| if v.is_null() { None } else { v.as_str().map(|s| s.to_string()) }),
                                    summary: msg.get("summary").and_then(|v| v.as_str()).map(|s| s.to_string()),
                                };
                            }
                            _ => {}
                        }
                    }
                }
                _ => {
                    let _ = self.child.start_kill();
                    return ExecutionResult {
                        stdout: String::new(),
                        result: None,
                        error: Some("Execution timed out (35s); the session's worker was stopped".into()),
                        duration_ms: 35_000,
                        plots: vec![],
                        html: None,
                        summary: None,
                    };
                }
            }
        }
    }

    /// pip runs outside the jail (the jail has no network), as the worker's uid, wheels
    /// only (no build scripts run), into the worker's read-only package dir.
    pub async fn install_packages(&mut self, packages: &[String]) -> (String, Option<String>, u64) {
        let start = std::time::Instant::now();
        if packages.is_empty() {
            return (String::new(), Some("No packages specified".into()), 0);
        }
        if let Some(bad) = packages.iter().find(|p| !valid_package_spec(p)) {
            return (String::new(), Some(format!("Invalid package name: '{}'", bad)), 0);
        }
        let mut cmd = Command::new(&self.python);
        cmd.args(["-m", "pip", "install", "--quiet", "--only-binary=:all:", "--no-cache-dir"])
            .args(["--disable-pip-version-check", "--no-warn-script-location", "--target"])
            .arg(&self.pkgs)
            .arg("--")
            .args(packages)
            .env("HOME", &self.pkgs)
            .stdin(std::process::Stdio::null())
            .kill_on_drop(true);
        if let Some(uid) = self.uid {
            cmd.uid(uid).gid(uid);
        }
        let (stdout, error) = match timeout(Duration::from_secs(120), cmd.output()).await {
            Ok(Ok(out)) => {
                let text = format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
                let err = (!out.status.success()).then(|| {
                    format!("pip failed ({}). Only packages with prebuilt wheels can be installed.", out.status)
                });
                (text, err)
            }
            Ok(Err(e)) => (String::new(), Some(format!("Could not run pip: {}", e))),
            Err(_) => (String::new(), Some("pip install timed out after 120s".into())),
        };
        if error.is_none() {
            // Tell the worker to pick up the new modules
            let msg = "{\"type\":\"install\",\"packages\":[]}\n";
            if self.stdin.write_all(msg.as_bytes()).await.is_ok() && self.stdin.flush().await.is_ok() {
                let mut line = String::new();
                let _ = timeout(Duration::from_secs(5), self.reader.read_line(&mut line)).await;
            }
        }
        (stdout, error, start.elapsed().as_millis() as u64)
    }

    pub async fn clear_state(&mut self) {
        let cmd = WorkerCommand {
            cmd_type: "clear".to_string(),
            code: None,
            stream: None,
            path: None,
        };
        let mut cmd_json = serde_json::to_string(&cmd).unwrap_or_else(|_| r#"{"type":"clear"}"#.to_string());
        cmd_json.push('\n');

        if self.stdin.write_all(cmd_json.as_bytes()).await.is_ok() {
            let _ = self.stdin.flush().await;
            let mut line = String::new();
            let _ = timeout(Duration::from_secs(5), self.reader.read_line(&mut line)).await;
        }
    }

    /// Save session globals to `dest` (a host path). The worker writes into its own
    /// workspace; the server copies the file out without following symlinks.
    pub async fn create_checkpoint(&mut self, dest: &str) -> (u64, Option<String>) {
        let (_, error) = self.worker_file_cmd("checkpoint", CHECKPOINT_FILE, 30).await;
        if let Some(e) = error {
            return (0, Some(e));
        }
        let copied = read_workspace_file(&self.workspace, CHECKPOINT_FILE)
            .and_then(|data| std::fs::write(dest, &data).map(|_| data.len() as u64));
        let _ = std::fs::remove_file(self.workspace.join(CHECKPOINT_FILE));
        match copied {
            Ok(size) => (size, None),
            Err(e) => (0, Some(format!("Could not save checkpoint: {}", e))),
        }
    }

    /// Load a checkpoint from `src` (a host path) and merge it into the worker's globals.
    pub async fn restore_checkpoint(&mut self, src: &str) -> (Vec<String>, Option<String>) {
        let staged = std::fs::read(src)
            .and_then(|data| write_workspace_file(&self.workspace, RESTORE_FILE, &data));
        if let Err(e) = staged {
            return (vec![], Some(format!("Could not read checkpoint: {}", e)));
        }
        let (msg, error) = self.worker_file_cmd("restore", RESTORE_FILE, 30).await;
        let _ = std::fs::remove_file(self.workspace.join(RESTORE_FILE));
        let vars = msg
            .as_ref()
            .and_then(|m| m.get("vars"))
            .and_then(|v| v.as_array())
            .map(|arr| arr.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect())
            .unwrap_or_default();
        (vars, error)
    }

    /// Send a checkpoint/restore command for a file in the workspace; returns (reply, error).
    async fn worker_file_cmd(&mut self, cmd_type: &str, file: &str, secs: u64) -> (Option<serde_json::Value>, Option<String>) {
        let cmd = WorkerCommand {
            cmd_type: cmd_type.to_string(),
            code: None,
            stream: None,
            path: Some(self.inside(file)),
        };
        let mut cmd_json = serde_json::to_string(&cmd).unwrap_or_default();
        cmd_json.push('\n');
        if self.stdin.write_all(cmd_json.as_bytes()).await.is_err() || self.stdin.flush().await.is_err() {
            return (None, Some(format!("Failed to send {} command", cmd_type)));
        }
        let mut line = String::new();
        match timeout(Duration::from_secs(secs), self.reader.read_line(&mut line)).await {
            Ok(Ok(n)) if n > 0 => match serde_json::from_str::<serde_json::Value>(line.trim()) {
                Ok(msg) => {
                    let error = msg.get("error").and_then(|v| v.as_str()).map(|s| s.to_string());
                    (Some(msg), error)
                }
                Err(_) => (None, Some("Invalid response from worker".into())),
            },
            _ => (None, Some(format!("{} timed out or worker died", cmd_type))),
        }
    }

    pub fn is_alive(&mut self) -> bool {
        match self.child.try_wait() {
            Ok(None) => true,    // still running
            Ok(Some(_)) => false, // exited
            Err(_) => false,      // error checking
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn never_runs_unsandboxed_without_opt_in() {
        assert_eq!(decide_sandbox(true, false), Ok(SandboxMode::Jailed));
        assert_eq!(decide_sandbox(true, true), Ok(SandboxMode::Jailed));
        assert_eq!(decide_sandbox(false, true), Ok(SandboxMode::Unsandboxed));
        assert!(decide_sandbox(false, false).is_err());
    }

    #[test]
    fn pip_gets_package_specs_only() {
        for ok in ["numpy", "pandas==2.2.0", "requests[socks]>=2", "scikit-learn"] {
            assert!(valid_package_spec(ok), "{ok}");
        }
        for bad in ["-r/etc/passwd", "--index-url=http://x", "", "a b", "pkg;rm", "../x", "git+https://x"] {
            assert!(!valid_package_spec(bad), "{bad}");
        }
    }

    #[test]
    fn workspace_files_never_follow_symlinks() {
        let dir = tempfile::tempdir().unwrap();
        let ws = dir.path().join("ws");
        std::fs::create_dir(&ws).unwrap();
        let secret = dir.path().join("secret.db");
        std::fs::write(&secret, b"keys").unwrap();
        std::os::unix::fs::symlink(&secret, ws.join("link")).unwrap();

        assert!(read_workspace_file(&ws, "link").is_err());
        write_workspace_file(&ws, "link", b"x").unwrap(); // replaces the link itself
        assert_eq!(std::fs::read(&secret).unwrap(), b"keys");
        assert_eq!(read_workspace_file(&ws, "link").unwrap(), b"x");
        for bad in ["../secret.db", "a/b", "..", ".", ""] {
            assert!(read_workspace_file(&ws, bad).is_err(), "{bad}");
        }
    }
}
