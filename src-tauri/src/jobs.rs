use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard};

use serde_json::{json, Value};

use crate::ctl;
use crate::envelope;

#[cfg(windows)]
use std::process::{Command, Stdio};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum JobKind {
    Auth,
    BrowserDownload,
    BrowserDeps,
    OpencodeInstall,
}

impl JobKind {
    pub fn from_key(key: &str) -> Option<Self> {
        match key {
            "auth" => Some(Self::Auth),
            "browser_download" => Some(Self::BrowserDownload),
            "browser_deps" => Some(Self::BrowserDeps),
            "opencode_install" => Some(Self::OpencodeInstall),
            _ => None,
        }
    }

    pub fn key(self) -> &'static str {
        match self {
            Self::Auth => "auth",
            Self::BrowserDownload => "browser_download",
            Self::BrowserDeps => "browser_deps",
            Self::OpencodeInstall => "opencode_install",
        }
    }

    pub fn ctl_command(self) -> &'static str {
        match self {
            Self::Auth => "auth login",
            Self::BrowserDownload => "browser download",
            Self::BrowserDeps => "browser deps-install",
            Self::OpencodeInstall => "opencode install",
        }
    }

    pub fn is_download(self) -> bool {
        matches!(self, Self::BrowserDownload | Self::OpencodeInstall)
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct JobSnapshot {
    pub running: bool,
    pub provider: Option<String>,
    pub result: Option<Value>,
}

#[derive(Debug, Clone, Default)]
struct JobRecord {
    generation: u64,
    running: bool,
    provider: Option<String>,
    pid: Option<u32>,
    result: Option<Value>,
    cancel_requested: bool,
}

#[derive(Default)]
struct JobsState {
    records: HashMap<JobKind, JobRecord>,
}

#[derive(Clone)]
pub struct Jobs {
    inner: Arc<Mutex<JobsState>>,
}

impl Default for Jobs {
    fn default() -> Self {
        Self::new()
    }
}

fn lock_jobs(inner: &Mutex<JobsState>) -> MutexGuard<'_, JobsState> {
    inner.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

#[cfg(any(windows, test))]
pub fn taskkill_args(pid: u32) -> Vec<String> {
    vec![
        "/PID".to_string(),
        pid.to_string(),
        "/T".to_string(),
        "/F".to_string(),
    ]
}

#[cfg(windows)]
fn taskkill_command(pid: u32) -> (std::path::PathBuf, Vec<String>) {
    let system_root = std::env::var_os("SystemRoot")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| std::path::PathBuf::from(r"C:\Windows"));
    let executable = system_root.join("System32").join("taskkill.exe");
    let program = if executable.is_file() {
        executable
    } else {
        std::path::PathBuf::from("taskkill")
    };
    (program, taskkill_args(pid))
}

pub fn kill_tree(pid: u32) {
    #[cfg(windows)]
    {
        let (program, args) = taskkill_command(pid);
        let mut command = Command::new(program);
        command
            .args(&args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        ctl::hide_console(&mut command);
        let _ = command.status();
    }
    #[cfg(unix)]
    {
        let target = -(pid as i32);
        unsafe {
            libc::kill(target, libc::SIGTERM);
        }
        std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(1500));
            unsafe {
                libc::kill(target, libc::SIGKILL);
            }
        });
    }
    #[cfg(not(any(windows, unix)))]
    {
        let _ = pid;
    }
}

impl Jobs {
    pub fn new() -> Self {
        let mut records = HashMap::new();
        for kind in [
            JobKind::Auth,
            JobKind::BrowserDownload,
            JobKind::BrowserDeps,
            JobKind::OpencodeInstall,
        ] {
            records.insert(kind, JobRecord::default());
        }
        Self {
            inner: Arc::new(Mutex::new(JobsState { records })),
        }
    }

    pub fn snapshot(&self, kind: JobKind) -> JobSnapshot {
        let state = lock_jobs(&self.inner);
        let record = state.records.get(&kind).cloned().unwrap_or_default();
        JobSnapshot {
            running: record.running,
            provider: record.provider,
            result: record.result,
        }
    }

    pub fn any_running(&self, kinds: &[JobKind]) -> bool {
        let state = lock_jobs(&self.inner);
        kinds
            .iter()
            .any(|kind| state.records.get(kind).map(|record| record.running).unwrap_or(false))
    }

    /// Spawn a background ctl job. ``restart`` kills the previous tree first.
    pub fn start(
        &self,
        kind: JobKind,
        entrypoint: &Path,
        app_home: &Path,
        args: &[String],
        provider: Option<String>,
        restart: bool,
    ) -> Result<(), String> {
        let mut state = lock_jobs(&self.inner);
        let record = state.records.entry(kind).or_default();
        let old_pid = if restart { record.pid.take() } else { None };
        let generation = record.generation.wrapping_add(1);
        record.generation = generation;
        record.running = false;
        record.pid = None;
        record.provider = None;
        record.result = None;
        record.cancel_requested = false;
        if let Some(pid) = old_pid {
            kill_tree(pid);
        }
        let mut command = ctl::job_command(entrypoint, app_home, args);
        let child = command
            .spawn()
            .map_err(|_| "cannot start the bundled freeproxy-ctl process.".to_string())?;
        let pid = child.id();
        record.generation = generation.wrapping_add(1);
        let generation = record.generation;
        record.running = true;
        record.provider = provider;
        record.pid = Some(pid);
        record.result = None;
        record.cancel_requested = false;
        drop(state);
        let jobs = self.clone();
        std::thread::spawn(move || jobs.wait_for(kind, generation, child));
        Ok(())
    }

    fn wait_for(&self, kind: JobKind, generation: u64, child: std::process::Child) {
        let output = child.wait_with_output();
        let mut state = lock_jobs(&self.inner);
        let record = state.records.entry(kind).or_default();
        if record.generation != generation {
            return;
        }
        record.running = false;
        record.pid = None;
        let result = if record.cancel_requested && kind == JobKind::BrowserDeps {
            envelope::error(
                kind.ctl_command(),
                "browser_deps_cancelled",
                "browser dependency installation was cancelled.",
                None,
                json!({}),
            )
        } else {
            match output {
                Ok(output) => match envelope::parse_ctl_envelope(&output.stdout) {
                    Some(value) => value,
                    None => envelope::error(
                        kind.ctl_command(),
                        "backend_unavailable",
                        "freeproxy-ctl did not return a valid JSON envelope.",
                        Some("Restart the application window."),
                        json!({}),
                    ),
                },
                Err(_) => envelope::error(
                    kind.ctl_command(),
                    "backend_unavailable",
                    "cannot read the freeproxy-ctl response.",
                    Some("Restart the application window."),
                    json!({}),
                ),
            }
        };
        record.result = Some(result);
        record.cancel_requested = false;
    }

    /// Kill the running browser-deps installation tree; the result becomes
    /// ``browser_deps_cancelled`` when the waiter finishes.
    pub fn cancel_browser_deps(&self) -> bool {
        let mut state = lock_jobs(&self.inner);
        let Some(record) = state.records.get_mut(&JobKind::BrowserDeps) else {
            return false;
        };
        if !record.running {
            return false;
        }
        let Some(pid) = record.pid else {
            return false;
        };
        record.cancel_requested = true;
        kill_tree(pid);
        true
    }

    /// Kill every background job tree on application exit. The gateway itself
    /// is not a job and is never stopped here.
    pub fn kill_all(&self) {
        let mut state = lock_jobs(&self.inner);
        for record in state.records.values_mut() {
            record.generation = record.generation.wrapping_add(1);
            record.running = false;
            record.cancel_requested = false;
            if let Some(pid) = record.pid.take() {
                kill_tree(pid);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn job_keys_match_ipc_contract() {
        for (key, kind) in [
            ("auth", JobKind::Auth),
            ("browser_download", JobKind::BrowserDownload),
            ("browser_deps", JobKind::BrowserDeps),
            ("opencode_install", JobKind::OpencodeInstall),
        ] {
            assert_eq!(JobKind::from_key(key), Some(kind));
            assert_eq!(kind.key(), key);
        }
        assert_eq!(JobKind::from_key("unknown"), None);
        assert_eq!(JobKind::from_key(""), None);
        assert!(JobKind::BrowserDownload.is_download());
        assert!(JobKind::OpencodeInstall.is_download());
        assert!(!JobKind::Auth.is_download());
    }

    #[test]
    fn fresh_jobs_are_idle_and_cancel_is_noop() {
        let jobs = Jobs::new();
        for kind in [
            JobKind::Auth,
            JobKind::BrowserDownload,
            JobKind::BrowserDeps,
            JobKind::OpencodeInstall,
        ] {
            let snapshot = jobs.snapshot(kind);
            assert!(!snapshot.running);
            assert!(snapshot.provider.is_none());
            assert!(snapshot.result.is_none());
        }
        assert!(!jobs.any_running(&[JobKind::BrowserDownload, JobKind::OpencodeInstall]));
        assert!(!jobs.cancel_browser_deps());
        jobs.kill_all();
    }

    #[test]
    fn spawn_failure_leaves_job_idle() {
        let jobs = Jobs::new();
        let home = std::env::temp_dir();
        let result = jobs.start(
            JobKind::Auth,
            Path::new("/definitely/missing/freeproxy-python"),
            &home,
            &["auth".to_string(), "login".to_string()],
            Some("deepseek".to_string()),
            false,
        );
        assert!(result.is_err());
        let snapshot = jobs.snapshot(JobKind::Auth);
        assert!(!snapshot.running);
        assert!(snapshot.result.is_none());
    }

    #[test]
    fn taskkill_args_target_tree_forcefully() {
        assert_eq!(taskkill_args(42), vec!["/PID", "42", "/T", "/F"]);
    }
}
