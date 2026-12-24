use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::ctl;
use crate::envelope;
use crate::process;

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

struct JobControl {
    stop: AtomicBool,
    done: Mutex<bool>,
    done_cv: Condvar,
}

impl JobControl {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            stop: AtomicBool::new(false),
            done: Mutex::new(false),
            done_cv: Condvar::new(),
        })
    }

    fn request_stop(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }

    fn mark_done(&self) {
        let mut done = self
            .done
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *done = true;
        self.done_cv.notify_all();
    }

    fn wait_done(&self, timeout: Duration) -> bool {
        let start = Instant::now();
        let mut done = self
            .done
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        while !*done {
            let Some(remaining) = timeout.checked_sub(start.elapsed()) else {
                return false;
            };
            let (guard, _) = match self.done_cv.wait_timeout(done, remaining) {
                Ok(result) => result,
                Err(poisoned) => poisoned.into_inner(),
            };
            done = guard;
        }
        true
    }
}

#[derive(Clone, Default)]
struct JobRecord {
    generation: u64,
    running: bool,
    provider: Option<String>,
    pid: Option<u32>,
    result: Option<Value>,
    cancel_requested: bool,
    control: Option<Arc<JobControl>>,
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

fn failure_envelope(command: &str, message: &str) -> Value {
    envelope::error(
        command,
        "backend_unavailable",
        message,
        Some("Restart the application window."),
        json!({}),
    )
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
        kinds.iter().any(|kind| {
            state
                .records
                .get(kind)
                .map(|record| record.running)
                .unwrap_or(false)
        })
    }

    /// Spawn a background ctl job. ``restart`` stops the previous tree first.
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
        if restart {
            if let Some(old_control) = record.control.take() {
                old_control.request_stop();
                old_control.wait_done(Duration::from_secs(4));
            }
        }
        record.generation = record.generation.wrapping_add(1);
        record.running = false;
        record.pid = None;
        record.provider = None;
        record.result = None;
        record.cancel_requested = false;
        record.control = None;
        let generation = record.generation;
        let mut command = ctl::job_command(entrypoint, app_home, args);
        let child = command
            .spawn()
            .map_err(|_| "cannot start the bundled freeproxy-ctl process.".to_string())?;
        let pid = child.id();
        let control = JobControl::new();
        record.running = true;
        record.provider = provider;
        record.pid = Some(pid);
        record.result = None;
        record.cancel_requested = false;
        record.control = Some(control.clone());
        drop(state);
        let jobs = self.clone();
        std::thread::spawn(move || jobs.wait_for(kind, generation, child, control));
        Ok(())
    }

    fn wait_for(
        &self,
        kind: JobKind,
        generation: u64,
        mut child: std::process::Child,
        control: Arc<JobControl>,
    ) {
        let outcome = process::wait_child_bounded(
            &mut child,
            None,
            process::MAX_OUTPUT_BYTES,
            Some(&control.stop),
            process::KillMode::Tree,
        );
        drop(child);
        control.mark_done();
        let mut state = lock_jobs(&self.inner);
        let record = state.records.entry(kind).or_default();
        if record.generation != generation {
            return;
        }
        record.running = false;
        record.pid = None;
        record.control = None;
        let result = if record.cancel_requested && kind == JobKind::BrowserDeps {
            envelope::error(
                kind.ctl_command(),
                "browser_deps_cancelled",
                "browser dependency installation was cancelled.",
                None,
                json!({}),
            )
        } else {
            match outcome {
                process::BoundedOutcome::Completed(output) => {
                    match envelope::parse_ctl_envelope(&output.stdout) {
                        Some(value) => value,
                        None => failure_envelope(
                            kind.ctl_command(),
                            "freeproxy-ctl did not return a valid JSON envelope.",
                        ),
                    }
                }
                process::BoundedOutcome::OutputLimitExceeded => failure_envelope(
                    kind.ctl_command(),
                    "freeproxy-ctl output exceeded the 4 MiB limit.",
                ),
                process::BoundedOutcome::TimedOut => failure_envelope(
                    kind.ctl_command(),
                    "freeproxy-ctl did not finish in time.",
                ),
                process::BoundedOutcome::SpawnFailed => failure_envelope(
                    kind.ctl_command(),
                    "cannot start the bundled freeproxy-ctl process.",
                ),
                process::BoundedOutcome::WaitFailed => failure_envelope(
                    kind.ctl_command(),
                    "cannot wait for the bundled freeproxy-ctl process.",
                ),
            }
        };
        record.result = Some(result);
        record.cancel_requested = false;
    }

    /// Ask the running browser-deps installation tree to stop; the waiter
    /// reaps it and records ``browser_deps_cancelled``.
    pub fn cancel_browser_deps(&self) -> bool {
        let mut state = lock_jobs(&self.inner);
        let Some(record) = state.records.get_mut(&JobKind::BrowserDeps) else {
            return false;
        };
        if !record.running {
            return false;
        }
        let Some(control) = record.control.clone() else {
            return false;
        };
        record.cancel_requested = true;
        control.request_stop();
        true
    }

    /// Stop every background job tree on application exit and wait briefly for
    /// the waiter threads to kill and reap them. The gateway is not a job and is
    /// never stopped here.
    pub fn kill_all(&self) {
        let mut state = lock_jobs(&self.inner);
        let mut controls = Vec::new();
        for record in state.records.values_mut() {
            record.generation = record.generation.wrapping_add(1);
            record.running = false;
            record.pid = None;
            record.cancel_requested = false;
            if let Some(control) = record.control.take() {
                control.request_stop();
                controls.push(control);
            }
        }
        for control in controls {
            let _ = control.wait_done(Duration::from_secs(4));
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
    fn job_control_wakes_waiters() {
        let control = JobControl::new();
        let notifier = control.clone();
        let handle = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(50));
            notifier.mark_done();
        });
        assert!(control.wait_done(Duration::from_secs(2)));
        handle.join().unwrap();
    }
}
