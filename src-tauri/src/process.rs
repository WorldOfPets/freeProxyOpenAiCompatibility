use std::io::Read;
use std::process::{Child, Command, ExitStatus};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub const MAX_OUTPUT_BYTES: usize = 4 * 1024 * 1024;
const POLL_INTERVAL: Duration = Duration::from_millis(10);
const READER_JOIN_WAIT: Duration = Duration::from_secs(2);
const STOP_GRACE: Duration = Duration::from_millis(1500);

#[derive(Debug)]
pub struct BoundedOutput {
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    pub success: bool,
}

#[derive(Debug)]
pub enum BoundedOutcome {
    Completed(BoundedOutput),
    TimedOut,
    OutputLimitExceeded,
    SpawnFailed,
    WaitFailed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KillMode {
    Direct,
    /// Ask only the controller to unwind on POSIX; never signal a detached
    /// gateway or its process tree. Windows can only terminate it directly.
    GracefulDirect,
    Tree,
}

struct OutputCollector {
    buffer: Arc<Mutex<Vec<u8>>>,
    overflow: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl OutputCollector {
    fn spawn<R: Read + Send + 'static>(mut reader: R, cap: usize) -> Self {
        let buffer = Arc::new(Mutex::new(Vec::new()));
        let overflow = Arc::new(AtomicBool::new(false));
        let thread_buffer = buffer.clone();
        let thread_overflow = overflow.clone();
        let handle = thread::spawn(move || {
            let mut chunk = [0u8; 8 * 1024];
            loop {
                match reader.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(read) => {
                        let mut data = thread_buffer
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        let remaining = cap.saturating_sub(data.len());
                        let keep = read.min(remaining);
                        if keep > 0 {
                            data.extend_from_slice(&chunk[..keep]);
                        }
                        if read > keep {
                            thread_overflow.store(true, Ordering::SeqCst);
                        }
                    }
                }
            }
        });
        Self {
            buffer,
            overflow,
            handle: Some(handle),
        }
    }

    fn overflowed(&self) -> bool {
        self.overflow.load(Ordering::SeqCst)
    }

    fn snapshot(&self) -> Vec<u8> {
        self.buffer
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone()
    }

    fn join_until(mut self, deadline: Instant) -> (Vec<u8>, bool) {
        if let Some(handle) = self.handle.take() {
            while !handle.is_finished() {
                if Instant::now() >= deadline {
                    // A detached descendant may still hold the pipe; never hang the caller.
                    let overflowed = self.overflowed();
                    return (self.snapshot(), overflowed);
                }
                thread::sleep(Duration::from_millis(5));
            }
            let _ = handle.join();
        }
        let overflowed = self.overflowed();
        (self.snapshot(), overflowed)
    }
}

#[cfg(windows)]
pub(crate) fn taskkill_args(pid: u32) -> Vec<String> {
    vec![
        "/PID".to_string(),
        pid.to_string(),
        "/T".to_string(),
        "/F".to_string(),
    ]
}

#[cfg(windows)]
pub(crate) fn taskkill_command(pid: u32) -> (std::path::PathBuf, Vec<String>) {
    let system_root = std::env::var_os("SystemRoot")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| std::path::PathBuf::from(r"C:\Windows"));
    let executable = system_root.join("System32").join("taskkill.exe");
    (executable, taskkill_args(pid))
}

#[cfg(windows)]
fn run_taskkill(program: &std::path::Path, args: &[String]) -> bool {
    use std::process::Stdio;
    let mut command = Command::new(program);
    command
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    use std::os::windows::process::CommandExt;
    command.creation_flags(0x0800_0000);
    command
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(windows)]
pub(crate) fn kill_process_tree(pid: u32, _force: bool) -> bool {
    let (program, args) = taskkill_command(pid);
    run_taskkill(&program, &args)
}

#[cfg(unix)]
fn kill_process_tree_unix(pid: u32, force: bool) {
    let signal = if force { libc::SIGKILL } else { libc::SIGTERM };
    unsafe {
        libc::kill(-(pid as i32), signal);
    }
}

fn kill_child(child: &mut Child, pid: u32, mode: KillMode, force: bool) {
    if matches!(mode, KillMode::Direct | KillMode::GracefulDirect) {
        let _ = child.kill();
        return;
    }
    #[cfg(windows)]
    {
        if !kill_process_tree(pid, force) {
            let _ = child.kill();
        }
    }
    #[cfg(unix)]
    {
        kill_process_tree_unix(pid, force);
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (pid, force);
        let _ = child.kill();
    }
}

fn terminate_failed_child(child: &mut Child, pid: u32, mode: KillMode) {
    #[cfg(unix)]
    if mode == KillMode::GracefulDirect {
        // freeproxy-ctl handles SIGTERM as KeyboardInterrupt. Its start
        // flow can then clean up a gateway it spawned before this deadline.
        // Do not signal a process group: a successful gateway is independent.
        unsafe {
            libc::kill(pid as i32, libc::SIGTERM);
        }
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            match child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) if Instant::now() < deadline => thread::sleep(POLL_INTERVAL),
                _ => break,
            }
        }
    }
    kill_child(child, pid, mode, true);
}

/// Run a child with bounded stdout/stderr capture, an optional timeout and an
/// optional stop flag. The child is always reaped here.
pub fn wait_child_bounded(
    child: &mut Child,
    timeout: Option<Duration>,
    cap: usize,
    stop: Option<&AtomicBool>,
    kill_mode: KillMode,
) -> BoundedOutcome {
    let pid = child.id();
    let stdout_collector = child
        .stdout
        .take()
        .map(|reader| OutputCollector::spawn(reader, cap));
    let stderr_collector = child
        .stderr
        .take()
        .map(|reader| OutputCollector::spawn(reader, cap));
    let start = Instant::now();
    let mut stop_started: Option<Instant> = None;
    let mut stop_force_sent = false;
    let mut failure: Option<BoundedOutcome> = None;

    let status: Option<ExitStatus> = loop {
        if let Some(limit) = timeout {
            if start.elapsed() >= limit {
                terminate_failed_child(child, pid, kill_mode);
                let _ = child.wait();
                failure = Some(BoundedOutcome::TimedOut);
                break None;
            }
        }
        let overflowed = stdout_collector
            .as_ref()
            .map(OutputCollector::overflowed)
            .unwrap_or(false)
            || stderr_collector
                .as_ref()
                .map(OutputCollector::overflowed)
                .unwrap_or(false);
        if overflowed {
            terminate_failed_child(child, pid, kill_mode);
            let _ = child.wait();
            failure = Some(BoundedOutcome::OutputLimitExceeded);
            break None;
        }
        if stop.is_some_and(|flag| flag.load(Ordering::SeqCst)) {
            match stop_started {
                None => {
                    if cfg!(windows) && kill_mode == KillMode::Tree {
                        kill_child(child, pid, kill_mode, true);
                        stop_force_sent = true;
                    } else {
                        kill_child(child, pid, kill_mode, false);
                    }
                    stop_started = Some(Instant::now());
                }
                Some(at) => {
                    if !stop_force_sent && at.elapsed() >= STOP_GRACE {
                        kill_child(child, pid, kill_mode, true);
                        stop_force_sent = true;
                    }
                }
            }
        }
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => thread::sleep(POLL_INTERVAL),
            Err(_) => {
                terminate_failed_child(child, pid, kill_mode);
                let _ = child.wait();
                failure = Some(BoundedOutcome::WaitFailed);
                break None;
            }
        }
    };

    let reader_deadline = Instant::now() + READER_JOIN_WAIT;
    let (stdout, stdout_late_overflow) = stdout_collector
        .map(|collector| collector.join_until(reader_deadline))
        .unwrap_or_default();
    let (stderr, stderr_late_overflow) = stderr_collector
        .map(|collector| collector.join_until(reader_deadline))
        .unwrap_or_default();
    if let Some(outcome) = failure {
        return outcome;
    }
    if stdout_late_overflow || stderr_late_overflow {
        return BoundedOutcome::OutputLimitExceeded;
    }
    match status {
        Some(status) => BoundedOutcome::Completed(BoundedOutput {
            stdout,
            stderr,
            success: status.success(),
        }),
        None => BoundedOutcome::WaitFailed,
    }
}

/// Spawn a command and collect bounded output with a hard timeout.
pub fn run_command_bounded(command: &mut Command, timeout: Duration, cap: usize) -> BoundedOutcome {
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(_) => return BoundedOutcome::SpawnFailed,
    };
    wait_child_bounded(&mut child, Some(timeout), cap, None, KillMode::Direct)
}

/// Lifecycle controllers may have started a detached gateway. On Unix allow
/// their SIGTERM handler to unwind before forcing termination of the controller.
pub fn run_command_bounded_graceful(
    command: &mut Command,
    timeout: Duration,
    cap: usize,
) -> BoundedOutcome {
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(_) => return BoundedOutcome::SpawnFailed,
    };
    wait_child_bounded(
        &mut child,
        Some(timeout),
        cap,
        None,
        KillMode::GracefulDirect,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Stdio;

    fn output_command(payload: &str) -> Command {
        let mut command = if cfg!(windows) {
            let mut command = Command::new("cmd");
            command.args(["/C", &format!("echo {payload}")]);
            command
        } else {
            let mut command = Command::new("sh");
            command.args(["-c", &format!("printf '%s' '{payload}'")]);
            command
        };
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        command
    }

    fn sleep_command() -> Command {
        let mut command = if cfg!(windows) {
            let mut command = Command::new("ping");
            command.args(["-n", "10", "127.0.0.1"]);
            command
        } else {
            let mut command = Command::new("sh");
            command.args(["-c", "sleep 5"]);
            command
        };
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        command
    }

    #[test]
    fn captures_bounded_output() {
        let mut command = output_command("hello");
        let outcome = run_command_bounded(&mut command, Duration::from_secs(5), 1024);
        match outcome {
            BoundedOutcome::Completed(output) => {
                assert!(output.success);
                assert!(String::from_utf8_lossy(&output.stdout).contains("hello"));
            }
            other => panic!("unexpected outcome: {other:?}"),
        }
    }

    #[test]
    fn rejects_output_overflow() {
        let mut command = output_command("0123456789abcdef");
        let outcome = run_command_bounded(&mut command, Duration::from_secs(5), 8);
        assert!(matches!(outcome, BoundedOutcome::OutputLimitExceeded));
    }

    #[test]
    fn kills_child_on_timeout() {
        let mut command = sleep_command();
        let started = Instant::now();
        let outcome = run_command_bounded(&mut command, Duration::from_millis(150), 4096);
        assert!(matches!(outcome, BoundedOutcome::TimedOut));
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[cfg(unix)]
    #[test]
    fn lifecycle_timeout_allows_controller_cleanup() {
        let marker = std::env::temp_dir().join(format!(
            "freeproxy-controller-cleanup-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut command = Command::new("sh");
        command
            .args([
                "-c",
                "trap 'echo cleaned > \"$1\"; exit 0' TERM; while :; do :; done",
                "sh",
            ])
            .arg(&marker);
        let outcome = run_command_bounded_graceful(&mut command, Duration::from_millis(300), 4096);
        assert!(matches!(outcome, BoundedOutcome::TimedOut));
        assert_eq!(std::fs::read_to_string(&marker).unwrap().trim(), "cleaned");
        let _ = std::fs::remove_file(marker);
    }

    #[test]
    fn stop_flag_terminates_child_tree() {
        let mut command = sleep_command();
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0000_0200);
        }
        let mut child = command.spawn().expect("spawn sleep");
        let stop = AtomicBool::new(true);
        let started = Instant::now();
        let outcome = wait_child_bounded(&mut child, None, 4096, Some(&stop), KillMode::Tree);
        assert!(matches!(outcome, BoundedOutcome::Completed(_)));
        assert!(started.elapsed() < Duration::from_secs(4));
    }

    #[cfg(windows)]
    #[test]
    fn taskkill_missing_program_reports_failure_for_fallback() {
        let missing = std::env::temp_dir().join("definitely-missing-taskkill.exe");
        assert!(!run_taskkill(&missing, &taskkill_args(42)));
    }

    #[cfg(windows)]
    #[test]
    fn taskkill_uses_absolute_system_binary() {
        let (program, args) = taskkill_command(42);
        assert!(program.is_absolute());
        assert!(program.ends_with(r"System32\taskkill.exe"));
        assert_eq!(args, vec!["/PID", "42", "/T", "/F"]);
    }
}
