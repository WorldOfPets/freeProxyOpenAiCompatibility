use std::path::Path;
use std::process::{Command, Stdio};

use serde_json::{json, Value};

use crate::envelope;
use crate::AppState;

const CLI_MODULE: &str = "freeproxy.contract.cli";

#[cfg(windows)]
pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;
#[cfg(windows)]
pub const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;

pub fn ctl_argv(args: &[String]) -> Vec<String> {
    let mut argv = vec![
        "-I".to_string(),
        "-m".to_string(),
        CLI_MODULE.to_string(),
    ];
    argv.extend(args.iter().cloned());
    argv
}

pub fn ctl_command(entrypoint: &Path, app_home: &Path, args: &[String]) -> Command {
    let mut command = Command::new(entrypoint);
    command
        .args(ctl_argv(args))
        .current_dir(app_home)
        .env("FP_HOME", app_home)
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

/// Run ``freeproxy-ctl`` synchronously and forward its envelope verbatim.
pub fn run_ctl(state: &AppState, args: &[String], command_name: &str) -> Value {
    let runtime = match state.runtime() {
        Ok(runtime) => runtime,
        Err(message) => return gateway_missing(command_name, &message),
    };
    let mut command = ctl_command(&runtime.entrypoint, &state.app_home, args);
    hide_console(&mut command);
    let output = match command.output() {
        Ok(output) => output,
        Err(_) => {
            return backend_unavailable(
                command_name,
                "cannot start the bundled freeproxy-ctl process.",
            )
        }
    };
    map_ctl_output(&output.stdout, command_name)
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

        for bad in [&b""[..], b"not json", b"{}", b"{\"schema_version\":1,\"ok\":true}"] {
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
}
