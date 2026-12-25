use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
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

#[derive(Debug, Clone, PartialEq)]
pub enum StartError {
    Busy(JobSnapshot),
    Failed(String),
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

impl JobRecord {
    fn snapshot(&self) -> JobSnapshot {
        JobSnapshot {
            running: self.running,
            provider: self.provider.clone(),
            result: self.result.clone(),
        }
    }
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

fn conflicting_kinds(kind: JobKind) -> &'static [JobKind] {
    match kind {
        JobKind::Auth => &[JobKind::Auth],
        JobKind::BrowserDownload | JobKind::OpencodeInstall => {
            &[JobKind::BrowserDownload, JobKind::OpencodeInstall]
        }
        JobKind::BrowserDeps => &[JobKind::BrowserDeps],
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
        state
            .records
            .get(&kind)
            .map(JobRecord::snapshot)
            .unwrap_or_default()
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

    /// Spawn a background ctl job. Conflict check, record reservation and
    /// spawn happen under one lock so concurrent starts cannot both spawn.
    pub fn start(
        &self,
        kind: JobKind,
        entrypoint: &Path,
        app_home: &Path,
        args: &[String],
        provider: Option<String>,
        restart: bool,
    ) -> Result<(), StartError> {
        let command = ctl::job_command(entrypoint, app_home, args);
        self.start_command(kind, command, provider, restart)
    }

    fn start_command(
        &self,
        kind: JobKind,
        mut command: Command,
        provider: Option<String>,
        restart: bool,
    ) -> Result<(), StartError> {
        let mut state = lock_jobs(&self.inner);
        let stopped_old = if restart {
            let old_control = state
                .records
                .get(&kind)
                .and_then(|record| record.control.clone());
            match old_control {
                Some(control) => {
                    control.request_stop();
                    control.wait_done(Duration::from_secs(4))
                }
                None => true,
            }
        } else {
            if let Some(snapshot) = conflicting_kinds(kind).iter().find_map(|conflict| {
                state
                    .records
                    .get(conflict)
                    .filter(|record| record.running)
                    .map(JobRecord::snapshot)
            }) {
                return Err(StartError::Busy(snapshot));
            }
            false
        };
        let child = match command.spawn() {
            Ok(child) => child,
            Err(_) => {
                if restart && stopped_old {
                    let record = state.records.entry(kind).or_default();
                    record.generation = record.generation.wrapping_add(1);
                    record.running = false;
                    record.provider = None;
                    record.pid = None;
                    record.result = None;
                    record.cancel_requested = false;
                    record.control = None;
                }
                return Err(StartError::Failed(
                    "cannot start the bundled freeproxy-ctl process.".to_string(),
                ));
            }
        };
        let pid = child.id();
        let control = JobControl::new();
        let record = state.records.entry(kind).or_default();
        record.generation = record.generation.wrapping_add(1);
        let generation = record.generation;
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
    use std::process::Stdio;

    fn sleeper_command() -> Command {
        let mut command = if cfg!(windows) {
            let mut command = Command::new("ping");
            command.args(["-n", "30", "127.0.0.1"]);
            command
        } else {
            let mut command = Command::new("sleep");
            command.arg("30");
            command
        };
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(ctl::CREATE_NO_WINDOW | ctl::CREATE_NEW_PROCESS_GROUP);
        }
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        command
    }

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
        assert!(matches!(result, Err(StartError::Failed(_))));
        let snapshot = jobs.snapshot(JobKind::Auth);
        assert!(!snapshot.running);
        assert!(snapshot.result.is_none());
    }

    #[test]
    fn spawn_failure_preserves_previous_idle_result() {
        let jobs = Jobs::new();
        {
            let mut state = lock_jobs(&jobs.inner);
            let record = state.records.get_mut(&JobKind::Auth).unwrap();
            record.provider = Some("qwen".to_string());
            record.result = Some(json!({"ok": true, "marker": 1}));
        }
        let error = jobs
            .start_command(
                JobKind::Auth,
                Command::new("/definitely/missing/freeproxy-python"),
                Some("deepseek".to_string()),
                false,
            )
            .unwrap_err();
        assert!(matches!(error, StartError::Failed(_)));
        let snapshot = jobs.snapshot(JobKind::Auth);
        assert!(!snapshot.running);
        assert_eq!(snapshot.provider.as_deref(), Some("qwen"));
        assert_eq!(snapshot.result, Some(json!({"ok": true, "marker": 1})));
    }

    #[test]
    fn restart_spawn_failure_stops_old_job_and_leaves_record_not_running() {
        let jobs = Jobs::new();
        jobs.start_command(
            JobKind::Auth,
            sleeper_command(),
            Some("qwen".to_string()),
            false,
        )
        .expect("start sleeper job");
        assert!(jobs.snapshot(JobKind::Auth).running);
        {
            let mut state = lock_jobs(&jobs.inner);
            let record = state.records.get_mut(&JobKind::Auth).unwrap();
            record.result = Some(json!({"ok": true, "stale": true}));
        }
        let error = jobs
            .start_command(
                JobKind::Auth,
                Command::new("/definitely/missing/freeproxy-python"),
                Some("deepseek".to_string()),
                true,
            )
            .unwrap_err();
        assert!(matches!(error, StartError::Failed(_)));
        let snapshot = jobs.snapshot(JobKind::Auth);
        assert!(!snapshot.running);
        assert!(snapshot.provider.is_none());
        assert!(snapshot.result.is_none());
        jobs.kill_all();
    }

    #[test]
    fn concurrent_starts_spawn_at_most_one_child() {
        let jobs = Jobs::new();
        let barrier = Arc::new(std::sync::Barrier::new(2));
        let mut handles = Vec::new();
        for _ in 0..2 {
            let jobs = jobs.clone();
            let barrier = barrier.clone();
            handles.push(std::thread::spawn(move || {
                barrier.wait();
                jobs.start_command(JobKind::BrowserDownload, sleeper_command(), None, false)
            }));
        }
        let results: Vec<_> = handles
            .into_iter()
            .map(|handle| handle.join().unwrap())
            .collect();
        let started = results.iter().filter(|result| result.is_ok()).count();
        let busy = results
            .iter()
            .filter(|result| matches!(result, Err(StartError::Busy(_))))
            .count();
        assert_eq!(started, 1, "results: {results:?}");
        assert_eq!(busy, 1, "results: {results:?}");
        assert!(jobs.snapshot(JobKind::BrowserDownload).running);
        jobs.kill_all();
        assert!(!jobs.snapshot(JobKind::BrowserDownload).running);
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
