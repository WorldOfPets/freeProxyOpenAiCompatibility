use std::path::Path;
use std::process::{Command, Stdio};
use std::time::Duration;

use serde_json::{json, Value};

use crate::envelope;
use crate::process::{self, BoundedOutcome, MAX_OUTPUT_BYTES};
use crate::AppState;

const CLI_MODULE: &str = "freeproxy.contract.cli";

#[cfg(windows)]
pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;
#[cfg(windows)]
pub const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;

pub fn ctl_argv(args: &[String]) -> Vec<String> {
    let mut argv = vec!["-I".to_string(), "-m".to_string(), CLI_MODULE.to_string()];
    argv.extend(args.iter().cloned());
    argv
}

pub fn ctl_command(entrypoint: &Path, app_home: &Path, args: &[String]) -> Command {
    let mut command = Command::new(entrypoint);
    // Unix allows differently-cased aliases that pydantic treats as the same
    // setting. Remove them before pinning the desktop-only values.
    for (name, _) in std::env::vars_os() {
        let upper = name.to_string_lossy().to_ascii_uppercase();
        if matches!(
            upper.as_str(),
            "FP_HOST" | "FP_TRUST_PROXY_HEADERS" | "FREEPROXY_DESKTOP"
        ) {
            command.env_remove(name);
        }
    }
    command
        .args(ctl_argv(args))
        .current_dir(app_home)
        .env("FP_HOME", app_home)
        .env("FP_STATE_DIR", app_home.join("state"))
        // The desktop UI is local-only; process settings override .env.
        .env("FP_HOST", "127.0.0.1")
        .env("FP_TRUST_PROXY_HEADERS", "false")
        .env("FREEPROXY_DESKTOP", "1")
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    command
}

/// Hide the console window on Windows; normal console lifetime on POSIX.
pub fn hide_console(command: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    {
        let _ = command;
    }
}

/// Spawn a background job in its own process group/session so its tree can be killed.
pub fn job_command(entrypoint: &Path, app_home: &Path, args: &[String]) -> Command {
    let mut command = ctl_command(entrypoint, app_home, args);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    command
}

fn gateway_missing(command: &str, message: &str) -> Value {
    envelope::error(
        command,
        "gateway_missing",
        message,
        Some("Reinstall the application to restore the bundled runtime."),
        json!({}),
    )
}

fn backend_unavailable(command: &str, message: &str) -> Value {
    envelope::error(
        command,
        "backend_unavailable",
        message,
        Some("Restart the application window."),
        json!({}),
    )
}

/// Map a completed ctl process' stdout to either its verbatim envelope or a
/// synthesized ``backend_unavailable`` error.
pub fn map_ctl_output(stdout: &[u8], command_name: &str) -> Value {
    match envelope::parse_ctl_envelope(stdout) {
        Some(value) => value,
        None => backend_unavailable(
            command_name,
            "freeproxy-ctl did not return a valid JSON envelope.",
        ),
    }
}

// Match Python's default health timeout and gateway-lock budget. Desktop
// callers may not request unbounded waits.
pub const DEFAULT_HEALTH_TIMEOUT: u64 = 30;
pub const MAX_HEALTH_TIMEOUT: u64 = 120;

pub fn valid_lifecycle_timeout(timeout: i64) -> bool {
    (1..=MAX_HEALTH_TIMEOUT as i64).contains(&timeout)
}

/// The lock can wait max(120, health + 30) seconds. Reserve another 90
/// seconds for preflight, restart's stop, health probe overrun and cleanup.
/// The timeout is a watchdog, not the normal health deadline.
pub fn lifecycle_timeout(health: u64) -> Duration {
    let health = health.min(MAX_HEALTH_TIMEOUT);
    Duration::from_secs(120_u64.max(health + 30) + health + 90)
}

fn timeout_for_args(command_name: &str, args: &[String]) -> Duration {
    if matches!(command_name, "gateway_start" | "gateway_restart") {
        let health = args
            .windows(2)
            .find(|pair| pair[0] == "--timeout")
            .and_then(|pair| pair[1].parse::<u64>().ok())
            .filter(|value| (1..=MAX_HEALTH_TIMEOUT).contains(value))
            .unwrap_or(DEFAULT_HEALTH_TIMEOUT);
        lifecycle_timeout(health)
    } else {
        timeout_for_command(command_name)
    }
}

/// Outer timeout for one `freeproxy-ctl` invocation.
pub fn timeout_for_command(command_name: &str) -> Duration {
    match command_name {
        "gateway_start" | "gateway_restart" => lifecycle_timeout(DEFAULT_HEALTH_TIMEOUT),
        "gateway_status" => Duration::from_secs(30),
        "gateway_stop" => Duration::from_secs(180),
        "settings_get" | "settings_set" => Duration::from_secs(15),
        "browser_deps_check" => Duration::from_secs(60),
        "opencode_release_info" => Duration::from_secs(30),
        _ => Duration::from_secs(60),
    }
}

pub fn timeout_error(command_name: &str, timeout: Duration) -> Value {
    let seconds = timeout.as_secs();
    if matches!(command_name, "gateway_start" | "gateway_restart") {
        envelope::error(
            command_name,
            "start_timeout",
            "freeproxy-ctl start did not finish in time.",
            Some("Check the gateway log and retry, or restart the application window."),
            json!({"timeout_seconds": seconds}),
        )
    } else {
        envelope::error(
            command_name,
            "backend_timeout",
            "freeproxy-ctl did not finish in time.",
            Some("Retry the operation or restart the application window."),
            json!({"timeout_seconds": seconds}),
        )
    }
}

/// Run ``freeproxy-ctl`` synchronously and forward its envelope verbatim.
pub fn run_ctl(state: &AppState, args: &[String], command_name: &str) -> Value {
    let runtime = match state.runtime() {
        Ok(runtime) => runtime,
        Err(message) => return gateway_missing(command_name, &message),
    };
    let timeout = timeout_for_args(command_name, args);
    let mut command = ctl_command(&runtime.entrypoint, &state.app_home, args);
    hide_console(&mut command);
    let outcome = if matches!(
        command_name,
        "gateway_start" | "gateway_restart" | "gateway_stop"
    ) {
        process::run_command_bounded_graceful(&mut command, timeout, MAX_OUTPUT_BYTES)
    } else {
        process::run_command_bounded(&mut command, timeout, MAX_OUTPUT_BYTES)
    };
    match outcome {
        BoundedOutcome::Completed(output) => {
            let _ = (&output.stderr, output.success);
            map_ctl_output(&output.stdout, command_name)
        }
        BoundedOutcome::TimedOut => timeout_error(command_name, timeout),
        BoundedOutcome::OutputLimitExceeded => backend_unavailable(
            command_name,
            "freeproxy-ctl output exceeded the 4 MiB limit.",
        ),
        BoundedOutcome::SpawnFailed => backend_unavailable(
            command_name,
            "cannot start the bundled freeproxy-ctl process.",
        ),
        BoundedOutcome::WaitFailed => backend_unavailable(
            command_name,
            "cannot wait for the bundled freeproxy-ctl process.",
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ctl_argv_prefixes_python_isolated_module() {
        let args = vec!["browser".to_string(), "status".to_string()];
        assert_eq!(
            ctl_argv(&args),
            vec![
                "-I".to_string(),
                "-m".to_string(),
                "freeproxy.contract.cli".to_string(),
                "browser".to_string(),
                "status".to_string()
            ]
        );
    }

    #[test]
    fn ctl_command_sets_fp_home_and_cwd() {
        let home = std::env::temp_dir();
        let command = ctl_command(Path::new("/nonexistent/python"), &home, &[]);
        let envs: Vec<_> = command.get_envs().collect();
        assert!(envs
            .iter()
            .any(|(key, value)| *key == "FP_HOME" && *value == Some(home.as_os_str())));
        let state_dir = home.join("state");
        assert!(envs.iter().any(|(key, value)| {
            *key == "FP_STATE_DIR" && *value == Some(state_dir.as_os_str())
        }));
        assert!(envs.iter().any(|(key, value)| {
            *key == "FP_HOST" && *value == Some(std::ffi::OsStr::new("127.0.0.1"))
        }));
        assert!(envs.iter().any(|(key, value)| {
            *key == "FP_TRUST_PROXY_HEADERS" && *value == Some(std::ffi::OsStr::new("false"))
        }));
        assert!(envs.iter().any(|(key, value)| {
            *key == "FREEPROXY_DESKTOP" && *value == Some(std::ffi::OsStr::new("1"))
        }));
        assert_eq!(command.get_current_dir(), Some(home.as_path()));
        let args: Vec<_> = command.get_args().collect();
        assert_eq!(args.len(), 3);
    }

    #[test]
    fn map_ctl_output_forwards_valid_envelopes_and_maps_bad_output() {
        let raw = br#"{"schema_version":1,"ok":false,"command":"start","error":{"code":"port_in_use","message":"busy","hint":null,"details":{"port":8080}}}"#;
        let forwarded = map_ctl_output(raw, "gateway_start");
        assert_eq!(forwarded["command"], "start");
        assert_eq!(forwarded["error"]["code"], "port_in_use");

        for bad in [
            &b""[..],
            b"not json",
            b"{}",
            b"{\"schema_version\":1,\"ok\":true}",
        ] {
            let mapped = map_ctl_output(bad, "gateway_status");
            assert_eq!(mapped["schema_version"], 1);
            assert_eq!(mapped["ok"], false);
            assert_eq!(mapped["command"], "gateway_status");
            assert_eq!(mapped["error"]["code"], "backend_unavailable");
            assert!(mapped["error"]["hint"].is_string());
        }
    }

    #[test]
    fn missing_runtime_maps_to_gateway_missing_envelope() {
        let state = AppState::new(
            std::env::temp_dir().join("freeproxy-missing-runtime-ctl"),
            None,
        );
        let value = run_ctl(&state, &["status".to_string()], "gateway_status");
        assert_eq!(value["ok"], false);
        assert_eq!(value["command"], "gateway_status");
        assert_eq!(value["error"]["code"], "gateway_missing");
        let direct = gateway_missing("app_info", "bundled runtime archive is missing");
        assert_eq!(direct["error"]["code"], "gateway_missing");
        let backend = backend_unavailable("open_ui", "cannot navigate");
        assert_eq!(backend["error"]["code"], "backend_unavailable");
    }

    #[test]
    fn lifecycle_watchdog_covers_lock_health_and_cleanup() {
        assert_eq!(
            lifecycle_timeout(DEFAULT_HEALTH_TIMEOUT),
            Duration::from_secs(240)
        );
        assert_eq!(lifecycle_timeout(90), Duration::from_secs(300));
        assert_eq!(
            lifecycle_timeout(MAX_HEALTH_TIMEOUT),
            Duration::from_secs(360)
        );
        assert!(valid_lifecycle_timeout(1));
        assert!(valid_lifecycle_timeout(MAX_HEALTH_TIMEOUT as i64));
        for invalid in [i64::MIN, -1, 0, MAX_HEALTH_TIMEOUT as i64 + 1, i64::MAX] {
            assert!(!valid_lifecycle_timeout(invalid));
        }
        let args = vec![
            "restart".to_string(),
            "--timeout".to_string(),
            "120".to_string(),
        ];
        assert_eq!(
            timeout_for_args("gateway_restart", &args),
            Duration::from_secs(360)
        );
        assert_eq!(
            timeout_for_args("gateway_start", &[]),
            Duration::from_secs(240)
        );
    }

    #[test]
    fn timeouts_match_the_contract() {
        assert_eq!(
            timeout_for_command("gateway_start"),
            Duration::from_secs(240)
        );
        assert_eq!(
            timeout_for_command("gateway_restart"),
            Duration::from_secs(240)
        );
        assert_eq!(
            timeout_for_command("gateway_stop"),
            Duration::from_secs(180)
        );
        assert_eq!(
            timeout_for_command("gateway_status"),
            Duration::from_secs(30)
        );
        assert_eq!(timeout_for_command("settings_get"), Duration::from_secs(15));
        assert_eq!(timeout_for_command("settings_set"), Duration::from_secs(15));
        assert_eq!(
            timeout_for_command("browser_deps_check"),
            Duration::from_secs(60)
        );
        assert_eq!(
            timeout_for_command("opencode_release_info"),
            Duration::from_secs(30)
        );
        assert_eq!(
            timeout_for_command("opencode_status"),
            Duration::from_secs(60)
        );

        let start = timeout_error("gateway_start", Duration::from_secs(240));
        assert_eq!(start["ok"], false);
        assert_eq!(start["command"], "gateway_start");
        assert_eq!(start["error"]["code"], "start_timeout");
        assert_eq!(start["error"]["details"]["timeout_seconds"], 240);

        let restart = timeout_error("gateway_restart", Duration::from_secs(240));
        assert_eq!(restart["error"]["code"], "start_timeout");

        let status = timeout_error("gateway_status", Duration::from_secs(30));
        assert_eq!(status["error"]["code"], "backend_timeout");
        assert_eq!(status["error"]["details"]["timeout_seconds"], 30);
    }
}
