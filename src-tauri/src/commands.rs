use std::path::Path;
use std::sync::Arc;

use serde::Deserialize;
use serde_json::{json, Value};
use tauri::ipc::CapabilityBuilder;
use tauri::{AppHandle, Manager, WebviewUrl};
use tauri_plugin_dialog::DialogExt;

use crate::command_names::REMOTE_COMMAND_NAMES;
use crate::ctl;
use crate::envelope;
use crate::jobs::{JobKind, StartError};
use crate::platform;
use crate::{build_window, AppState, WindowKind};

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct GatewayStatusOptions {
    pub no_network: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct GatewayOptions {
    pub force: bool,
    pub timeout: Option<i64>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct SettingsPatch {
    pub wizard_completed: Option<bool>,
    pub wizard_step: Option<i64>,
    pub default_provider: Option<String>,
    pub clear_default_provider: Option<bool>,
    pub opencode_path: Option<String>,
    pub clear_opencode_path: Option<bool>,
}

#[derive(Debug, Deserialize)]
pub struct AuthLoginRequest {
    pub provider: String,
    #[serde(default)]
    pub restart: bool,
}

#[derive(Debug, Deserialize)]
pub struct OpencodeInstallConfirmation {
    pub version: String,
    pub sha256: String,
    pub url: String,
    pub asset: String,
    pub size: u64,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OpencodeConfigureOptions {
    pub force: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OpencodeLaunchOptions {
    pub model: Option<String>,
    pub no_standalone: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OpenUiRequest {
    pub screen: Option<String>,
}

// ---------- argument builders ----------

pub fn gateway_status_args(options: Option<&GatewayStatusOptions>) -> Vec<String> {
    let mut args = vec!["status".to_string()];
    if options.map(|options| options.no_network).unwrap_or(false) {
        args.push("--no-network".to_string());
    }
    args
}

fn lifecycle_args(command: &str, options: Option<&GatewayOptions>) -> Vec<String> {
    let mut args = vec![command.to_string()];
    if let Some(options) = options {
        if options.force {
            args.push("--force".to_string());
        }
        if let Some(timeout) = options.timeout {
            args.push("--timeout".to_string());
            args.push(timeout.to_string());
        }
    }
    args
}

pub fn gateway_start_args(options: Option<&GatewayOptions>) -> Vec<String> {
    lifecycle_args("start", options)
}

pub fn gateway_restart_args(options: Option<&GatewayOptions>) -> Vec<String> {
    lifecycle_args("restart", options)
}

pub fn gateway_stop_args() -> Vec<String> {
    vec!["stop".to_string()]
}

pub fn wizard_state_args() -> Vec<String> {
    vec!["wizard".to_string(), "state".to_string()]
}

pub fn settings_get_args() -> Vec<String> {
    vec!["settings".to_string(), "get".to_string()]
}

pub fn settings_set_args(patch: &SettingsPatch) -> Vec<String> {
    let mut args = vec!["settings".to_string(), "set".to_string()];
    if let Some(completed) = patch.wizard_completed {
        args.push("--wizard-completed".to_string());
        args.push(if completed { "true" } else { "false" }.to_string());
    }
    if let Some(step) = patch.wizard_step {
        args.push("--wizard-step".to_string());
        args.push(step.to_string());
    }
    if patch.clear_default_provider == Some(true) {
        args.push("--default-provider".to_string());
        args.push("null".to_string());
    } else if let Some(provider) = &patch.default_provider {
        args.push("--default-provider".to_string());
        args.push(provider.clone());
    }
    if patch.clear_opencode_path == Some(true) {
        args.push("--opencode-path".to_string());
        args.push("null".to_string());
    } else if let Some(path) = &patch.opencode_path {
        args.push("--opencode-path".to_string());
        args.push(path.clone());
    }
    args
}

pub fn auth_login_args(provider: &str) -> Vec<String> {
    vec!["auth".to_string(), "login".to_string(), provider.to_string()]
}

pub fn browser_status_args() -> Vec<String> {
    vec!["browser".to_string(), "status".to_string()]
}

pub fn browser_deps_check_args() -> Vec<String> {
    vec!["browser".to_string(), "deps-check".to_string()]
}

pub fn browser_deps_install_args() -> Vec<String> {
    vec!["browser".to_string(), "deps-install".to_string()]
}

pub fn browser_download_args() -> Vec<String> {
    vec!["browser".to_string(), "download".to_string()]
}

pub fn download_cancel_args() -> Vec<String> {
    vec!["download".to_string(), "cancel".to_string()]
}

pub fn opencode_status_args() -> Vec<String> {
    vec!["opencode".to_string(), "status".to_string()]
}

pub fn opencode_release_info_args() -> Vec<String> {
    vec!["opencode".to_string(), "release-info".to_string()]
}

pub fn opencode_install_args(confirmation: &OpencodeInstallConfirmation) -> Vec<String> {
    vec![
        "opencode".to_string(),
        "install".to_string(),
        format!("--expected-version={}", confirmation.version),
        format!("--expected-sha256={}", confirmation.sha256),
        format!("--expected-url={}", confirmation.url),
        format!("--expected-asset={}", confirmation.asset),
        format!("--expected-size={}", confirmation.size),
    ]
}

pub fn opencode_configure_args(options: Option<&OpencodeConfigureOptions>) -> Vec<String> {
    let mut args = vec!["opencode".to_string(), "configure".to_string()];
    if options.map(|options| options.force).unwrap_or(false) {
        args.push("--force".to_string());
    }
    args
}

pub fn opencode_set_path_args(path: &str) -> Vec<String> {
    vec!["opencode".to_string(), "set-path".to_string(), path.to_string()]
}

pub fn opencode_clear_path_args() -> Vec<String> {
    vec!["opencode".to_string(), "clear-path".to_string()]
}

/// IPC launch arguments never accept a client base_url or insecure-HTTP opt-in.
pub fn opencode_launch_args(options: Option<&OpencodeLaunchOptions>) -> Vec<String> {
    let mut args = vec!["opencode".to_string(), "launch".to_string()];
    if let Some(options) = options {
        if let Some(model) = &options.model {
            args.push("--model".to_string());
            args.push(model.clone());
        }
        if options.no_standalone {
            args.push("--no-standalone".to_string());
        }
    }
    args
}

// ---------- helpers ----------

fn state_from_app(app: &AppHandle) -> Arc<AppState> {
    app.state::<Arc<AppState>>().inner().clone()
}

async fn run_blocking(
    command: &'static str,
    task: impl FnOnce() -> Value + Send + 'static,
) -> Value {
    match tauri::async_runtime::spawn_blocking(task).await {
        Ok(value) => value,
        Err(_) => envelope::error(
            command,
            "internal_error",
            "the desktop command failed to run.",
            Some("Restart the application window."),
            json!({}),
        ),
    }
}

fn state_busy(command: &str) -> Value {
    envelope::error(
        command,
        "state_busy",
        "another gateway operation is still running.",
        Some("Wait for the current operation to finish and try again."),
        json!({}),
    )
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

fn download_busy(command: &str) -> Value {
    envelope::error(
        command,
        "download_busy",
        "another download is already running.",
        Some("Wait for the current download to finish or cancel it."),
        json!({}),
    )
}

fn valid_provider_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && !value.starts_with('-')
        && value
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-'))
}

fn needs_initialization(app_home: &Path) -> bool {
    !(app_home.join(".env").is_file()
        && app_home.join("config").join("providers.json").is_file())
}

fn ensure_initialized_with<F>(state: &AppState, run_init: F) -> Result<(), Value>
where
    F: FnOnce() -> Value,
{
    if !needs_initialization(&state.app_home) {
        return Ok(());
    }
    let _guard = state
        .init_lock
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if !needs_initialization(&state.app_home) {
        return Ok(());
    }
    let value = run_init();
    if value.get("ok").and_then(Value::as_bool) == Some(true) {
        Ok(())
    } else {
        Err(value)
    }
}

fn init_args() -> Vec<String> {
    vec!["init".to_string()]
}

fn apply_status_origin(state: &AppState, value: &Value, full_status: bool) {
    let ok = value.get("ok").and_then(Value::as_bool) == Some(true);
    if ok && value.pointer("/data/gateway/up").and_then(Value::as_bool) == Some(true) {
        let parsed = value
            .pointer("/data/gateway/url")
            .and_then(Value::as_str)
            .and_then(platform::parse_gateway_origin);
        state.set_gateway_origin(parsed);
    } else if full_status {
        state.set_gateway_origin(None);
    }
}

fn apply_start_origin(state: &AppState, value: &Value) {
    let origin = if value.get("ok").and_then(Value::as_bool) == Some(true) {
        value
            .pointer("/data/origin")
            .and_then(Value::as_str)
            .and_then(platform::parse_gateway_origin)
    } else {
        None
    };
    state.set_gateway_origin(origin);
}

/// True only when a status envelope proves the gateway is definitely down.
fn status_confirms_gateway_down(value: &Value) -> bool {
    if value.get("ok").and_then(Value::as_bool) != Some(true) {
        return false;
    }
    let Some(gateway) = value.pointer("/data/gateway") else {
        return false;
    };
    gateway.get("up").and_then(Value::as_bool) == Some(false)
        && gateway.get("pid").is_some_and(Value::is_null)
}

/// True only when a stop envelope reports that nothing is running anymore.
fn stop_confirms_gateway_down(value: &Value) -> bool {
    value.get("ok").and_then(Value::as_bool) == Some(true)
        && value.pointer("/data/running").and_then(Value::as_bool) == Some(false)
}

fn gateway_status_flow<F, S>(
    state: &AppState,
    options: Option<&GatewayStatusOptions>,
    run_init: F,
    run_status: S,
) -> Value
where
    F: FnOnce() -> Value,
    S: FnOnce(&[String]) -> Value,
{
    let full_status = options.map(|options| !options.no_network).unwrap_or(true);
    if let Err(value) = ensure_initialized_with(state, run_init) {
        if full_status {
            state.set_gateway_origin(None);
        }
        return value;
    }
    let args = gateway_status_args(options);
    let value = run_status(&args);
    apply_status_origin(state, &value, full_status);
    if status_confirms_gateway_down(&value) {
        let _ = state.cleanup_stale_runtime();
    }
    value
}

fn gateway_lifecycle_flow<F, S>(
    state: &AppState,
    busy_command: &str,
    options: Option<&GatewayOptions>,
    build_args: fn(Option<&GatewayOptions>) -> Vec<String>,
    run_init: F,
    run_ctl: S,
) -> Value
where
    F: FnOnce() -> Value,
    S: FnOnce(&[String]) -> Value,
{
    let Some(_guard) = state.acquire_lifecycle() else {
        return state_busy(busy_command);
    };
    if let Err(value) = ensure_initialized_with(state, run_init) {
        return value;
    }
    let args = build_args(options);
    let value = run_ctl(&args);
    apply_start_origin(state, &value);
    value
}

fn stop_result(state: &AppState, value: Value) -> Value {
    // Stopping (or a not-running/refused stop) invalidates the confirmed origin.
    state.set_gateway_origin(None);
    value
}

pub(crate) fn close_old_window(app: &AppHandle, label: &str) {
    if let Some(old) = app.get_webview_window(label) {
        if old.close().is_err() {
            let _ = old.destroy();
        }
    }
}

fn success_envelope(command: &str, data: Value) -> Value {
    envelope::success(command, data)
}

fn remote_capability_id(label: &str) -> String {
    format!("remote-ui-{label}")
}

fn ensure_remote_capability<R: tauri::Runtime>(
    app: &AppHandle<R>,
    label: &str,
    origin: &platform::GatewayOrigin,
) -> Result<(), String> {
    let mut builder = CapabilityBuilder::new(remote_capability_id(label))
        .local(false)
        .remote(origin.origin.clone())
        .window(label);
    for name in REMOTE_COMMAND_NAMES {
        builder = builder.permission(format!("allow-{}", name.replace('_', "-")));
    }
    app.add_capability(builder)
        .map_err(|_| "cannot authorize the gateway UI origin.".to_string())
}

// ---------- gateway lifecycle ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_status(app: AppHandle, options: Option<GatewayStatusOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_status", move || {
        gateway_status_flow(
            &state,
            options.as_ref(),
            || ctl::run_ctl(&state, &init_args(), "init"),
            |args| ctl::run_ctl(&state, args, "gateway_status"),
        )
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_start(app: AppHandle, options: Option<GatewayOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_start", move || {
        gateway_lifecycle_flow(
            &state,
            "gateway_start",
            options.as_ref(),
            gateway_start_args,
            || ctl::run_ctl(&state, &init_args(), "init"),
            |args| ctl::run_ctl(&state, args, "gateway_start"),
        )
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_stop(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_stop", move || {
        let Some(_guard) = state.acquire_lifecycle() else {
            return state_busy("gateway_stop");
        };
        let args = gateway_stop_args();
        let value = ctl::run_ctl(&state, &args, "gateway_stop");
        let value = stop_result(&state, value);
        if stop_confirms_gateway_down(&value) {
            let _ = state.cleanup_stale_runtime();
        }
        value
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_restart(app: AppHandle, options: Option<GatewayOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_restart", move || {
        gateway_lifecycle_flow(
            &state,
            "gateway_restart",
            options.as_ref(),
            gateway_restart_args,
            || ctl::run_ctl(&state, &init_args(), "init"),
            |args| ctl::run_ctl(&state, args, "gateway_restart"),
        )
    })
    .await
}

// ---------- wizard and settings ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn wizard_state(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("wizard_state", move || {
        let args = wizard_state_args();
        ctl::run_ctl(&state, &args, "wizard_state")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn settings_get(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("settings_get", move || {
        let args = settings_get_args();
        ctl::run_ctl(&state, &args, "settings_get")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn settings_set(app: AppHandle, patch: SettingsPatch) -> Value {
    let state = state_from_app(&app);
    run_blocking("settings_set", move || {
        let args = settings_set_args(&patch);
        ctl::run_ctl(&state, &args, "settings_set")
    })
    .await
}

// ---------- auth ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn auth_login_start(app: AppHandle, request: AuthLoginRequest) -> Value {
    let state = state_from_app(&app);
    run_blocking("auth_login_start", move || {
        if !valid_provider_id(&request.provider) {
            return envelope::error(
                "auth_login_start",
                "usage_error",
                "provider must be a provider id.",
                Some("Use deepseek, qwen, glm, yandex or all."),
                json!({}),
            );
        }
        let runtime = match state.runtime() {
            Ok(runtime) => runtime,
            Err(message) => return gateway_missing("auth_login_start", &message),
        };
        let args = auth_login_args(&request.provider);
        match state.jobs.start(
            JobKind::Auth,
            &runtime.entrypoint,
            &state.app_home,
            &args,
            Some(request.provider.clone()),
            request.restart,
        ) {
            Ok(()) => success_envelope(
                "auth_login_start",
                json!({"running": true, "provider": request.provider}),
            ),
            Err(StartError::Busy(snapshot)) => {
                let provider = snapshot
                    .provider
                    .unwrap_or_else(|| request.provider.clone());
                success_envelope(
                    "auth_login_start",
                    json!({"running": true, "provider": provider}),
                )
            }
            Err(StartError::Failed(message)) => backend_unavailable("auth_login_start", &message),
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn auth_login_state(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("auth_login_state", move || {
        let snapshot = state.jobs.snapshot(JobKind::Auth);
        success_envelope(
            "auth_login_state",
            json!({
                "running": snapshot.running,
                "provider": snapshot.provider,
                "result": snapshot.result.unwrap_or(Value::Null),
            }),
        )
    })
    .await
}

// ---------- jobs ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn job_state(app: AppHandle, job: String) -> Value {
    let state = state_from_app(&app);
    run_blocking("job_state", move || {
        let Some(kind) = JobKind::from_key(&job) else {
            return envelope::error(
                "job_state",
                "usage_error",
                "unknown background job.",
                Some("job must be one of: auth, browser_download, browser_deps, opencode_install."),
                json!({}),
            );
        };
        let snapshot = state.jobs.snapshot(kind);
        success_envelope(
            "job_state",
            json!({
                "running": snapshot.running,
                "result": snapshot.result.unwrap_or(Value::Null),
            }),
        )
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_download_start(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_download_start", move || {
        let runtime = match state.runtime() {
            Ok(runtime) => runtime,
            Err(message) => return gateway_missing("browser_download_start", &message),
        };
        let args = browser_download_args();
        match state.jobs.start(
            JobKind::BrowserDownload,
            &runtime.entrypoint,
            &state.app_home,
            &args,
            None,
            false,
        ) {
            Ok(()) => success_envelope("browser_download_start", json!({"running": true})),
            Err(StartError::Busy(_)) => download_busy("browser_download_start"),
            Err(StartError::Failed(message)) => {
                backend_unavailable("browser_download_start", &message)
            }
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_install_start(app: AppHandle, confirmation: OpencodeInstallConfirmation) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_install_start", move || {
        let runtime = match state.runtime() {
            Ok(runtime) => runtime,
            Err(message) => return gateway_missing("opencode_install_start", &message),
        };
        let args = opencode_install_args(&confirmation);
        match state.jobs.start(
            JobKind::OpencodeInstall,
            &runtime.entrypoint,
            &state.app_home,
            &args,
            None,
            false,
        ) {
            Ok(()) => success_envelope("opencode_install_start", json!({"running": true})),
            Err(StartError::Busy(_)) => download_busy("opencode_install_start"),
            Err(StartError::Failed(message)) => {
                backend_unavailable("opencode_install_start", &message)
            }
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_deps_install_start(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_deps_install_start", move || {
        let runtime = match state.runtime() {
            Ok(runtime) => runtime,
            Err(message) => return gateway_missing("browser_deps_install_start", &message),
        };
        let args = browser_deps_install_args();
        match state.jobs.start(
            JobKind::BrowserDeps,
            &runtime.entrypoint,
            &state.app_home,
            &args,
            None,
            false,
        ) {
            Ok(()) | Err(StartError::Busy(_)) => {
                success_envelope("browser_deps_install_start", json!({"running": true}))
            }
            Err(StartError::Failed(message)) => {
                backend_unavailable("browser_deps_install_start", &message)
            }
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_deps_cancel(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_deps_cancel", move || {
        let cancelled = state.jobs.cancel_browser_deps();
        success_envelope("browser_deps_cancel", json!({"cancelled": cancelled}))
    })
    .await
}

// ---------- downloads ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn download_progress(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("download_progress", move || {
        let progress = platform::read_download_progress(&state.app_home);
        success_envelope("download_progress", progress)
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn download_cancel(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("download_cancel", move || {
        let args = download_cancel_args();
        ctl::run_ctl(&state, &args, "download_cancel")
    })
    .await
}

// ---------- browser ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_status(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_status", move || {
        let args = browser_status_args();
        ctl::run_ctl(&state, &args, "browser_status")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_deps_check(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_deps_check", move || {
        let args = browser_deps_check_args();
        ctl::run_ctl(&state, &args, "browser_deps_check")
    })
    .await
}

// ---------- opencode ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_status(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_status", move || {
        let args = opencode_status_args();
        ctl::run_ctl(&state, &args, "opencode_status")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_release_info(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_release_info", move || {
        let args = opencode_release_info_args();
        ctl::run_ctl(&state, &args, "opencode_release_info")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_configure(app: AppHandle, options: Option<OpencodeConfigureOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_configure", move || {
        let args = opencode_configure_args(options.as_ref());
        ctl::run_ctl(&state, &args, "opencode_configure")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_set_path(app: AppHandle, path: String) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_set_path", move || {
        let args = opencode_set_path_args(&path);
        ctl::run_ctl(&state, &args, "opencode_set_path")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_clear_path(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_clear_path", move || {
        let args = opencode_clear_path_args();
        ctl::run_ctl(&state, &args, "opencode_clear_path")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_launch(app: AppHandle, options: Option<OpencodeLaunchOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_launch", move || {
        let args = opencode_launch_args(options.as_ref());
        ctl::run_ctl(&state, &args, "opencode_launch")
    })
    .await
}

// ---------- file picker ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn pick_executable(app: AppHandle) -> Value {
    let (sender, receiver) = std::sync::mpsc::channel();
    let builder = app
        .dialog()
        .file()
        .set_title("Выберите исполняемый файл OpenCode");
    #[cfg(windows)]
    let builder = builder.add_filter("Executable", &["exe"]);
    builder.pick_file(move |path| {
        let _ = sender.send(path);
    });
    let received = tauri::async_runtime::spawn_blocking(move || receiver.recv()).await;
    let path = match received {
        Ok(Ok(path)) => path,
        _ => return dialog_failed(),
    };
    let Some(file) = path else {
        return success_envelope("pick_executable", json!({"path": null}));
    };
    let Ok(path_buf) = file.into_path() else {
        return dialog_failed();
    };
    let Ok(canonical) = std::fs::canonicalize(&path_buf) else {
        return dialog_failed();
    };
    let normalized = platform::normalize_canonical_path(canonical);
    success_envelope(
        "pick_executable",
        json!({"path": normalized.to_string_lossy()}),
    )
}

fn dialog_failed() -> Value {
    envelope::error(
        "pick_executable",
        "dialog_failed",
        "the file dialog failed.",
        Some("Select the file again or enter its path manually."),
        json!({}),
    )
}

// ---------- app, window and navigation ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn app_info(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    let version = app.package_info().version.to_string();
    run_blocking("app_info", move || match state.runtime() {
        Ok(runtime) => success_envelope(
            "app_info",
            json!({
                "version": version,
                "fp_home": state.app_home.to_string_lossy(),
                "runtime_version": runtime.version,
                "runtime_dir": runtime.root.to_string_lossy(),
            }),
        ),
        Err(_) => success_envelope(
            "app_info",
            json!({
                "version": version,
                "fp_home": state.app_home.to_string_lossy(),
                "runtime_version": "",
                "runtime_dir": state.app_home.join("runtime").to_string_lossy(),
            }),
        ),
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn open_ui(app: AppHandle, request: OpenUiRequest) -> Value {
    let state = state_from_app(&app);
    let screen = request.screen.unwrap_or_else(|| "home".to_string());
    let mut flow = state.lock_window_flow();
    let Some(origin) = state.gateway_origin() else {
        return envelope::error(
            "open_ui",
            "gateway_unavailable",
            "the gateway origin is not confirmed yet.",
            Some("Start the gateway and refresh its status, then try again."),
            json!({}),
        );
    };
    let url = match platform::open_ui_url(&origin.origin, Some(screen.as_str())) {
        Ok(url) => url,
        Err(()) => {
            return envelope::error(
                "open_ui",
                "usage_error",
                "unknown screen.",
                Some("screen must be one of: home, chat, playground, opencode, settings."),
                json!({}),
            )
        }
    };
    let parsed = match tauri::Url::parse(&url) {
        Ok(parsed) => parsed,
        Err(_) => return backend_unavailable("open_ui", "cannot build the gateway UI URL."),
    };
    let old_label = flow.current_label.clone();
    let label = flow.next_label();
    if let Err(message) = ensure_remote_capability(&app, &label, &origin) {
        return backend_unavailable("open_ui", &message);
    }
    let window = match build_window(
        &app,
        &state,
        &label,
        WebviewUrl::External(parsed),
        false,
    ) {
        Ok(window) => window,
        Err(_) => return backend_unavailable("open_ui", "cannot create the gateway UI window."),
    };
    if window.show().is_err() {
        let _ = window.close();
        return backend_unavailable("open_ui", "cannot show the gateway UI window.");
    }
    let _ = window.set_focus();
    close_old_window(&app, &old_label);
    flow.current_label = label;
    flow.kind = WindowKind::Remote(origin.origin.clone());
    success_envelope("open_ui", json!({"url": url}))
}

#[tauri::command(rename_all = "snake_case")]
pub async fn show_launcher(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    if !state.home_prepared() {
        return backend_unavailable(
            "show_launcher",
            "the application data directory is not prepared.",
        );
    }
    let mut flow = state.lock_window_flow();
    let url = platform::launcher_url();
    if flow.kind == WindowKind::Launcher {
        if let Some(window) = app.get_webview_window(&flow.current_label) {
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
        }
        return success_envelope("show_launcher", json!({"url": url.as_str()}));
    }
    let old_label = flow.current_label.clone();
    let label = flow.next_label();
    let window = match build_window(
        &app,
        &state,
        &label,
        WebviewUrl::App("index.html".into()),
        false,
    ) {
        Ok(window) => window,
        Err(_) => return backend_unavailable("show_launcher", "cannot create the launcher window."),
    };
    if window.show().is_err() {
        let _ = window.close();
        return backend_unavailable("show_launcher", "cannot show the launcher window.");
    }
    let _ = window.set_focus();
    close_old_window(&app, &old_label);
    flow.current_label = label;
    flow.kind = WindowKind::Launcher;
    success_envelope("show_launcher", json!({"url": url.as_str()}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::command_names::COMMAND_NAMES;

    #[test]
    fn gateway_arg_builders_match_contract() {
        assert_eq!(gateway_status_args(None), vec!["status"]);
        assert_eq!(
            gateway_status_args(Some(&GatewayStatusOptions { no_network: true })),
            vec!["status", "--no-network"]
        );
        assert_eq!(
            gateway_status_args(Some(&GatewayStatusOptions { no_network: false })),
            vec!["status"]
        );
        assert_eq!(gateway_start_args(None), vec!["start"]);
        assert_eq!(
            gateway_start_args(Some(&GatewayOptions {
                force: true,
                timeout: Some(45),
            })),
            vec!["start", "--force", "--timeout", "45"]
        );
        assert_eq!(
            gateway_start_args(Some(&GatewayOptions {
                force: false,
                timeout: None,
            })),
            vec!["start"]
        );
        assert_eq!(
            gateway_restart_args(Some(&GatewayOptions {
                force: false,
                timeout: Some(90),
            })),
            vec!["restart", "--timeout", "90"]
        );
        assert_eq!(gateway_stop_args(), vec!["stop"]);
    }

    #[test]
    fn settings_arg_builder_sends_only_supplied_options_and_null_clears() {
        assert_eq!(settings_set_args(&SettingsPatch::default()), vec!["settings", "set"]);
        let patch = SettingsPatch {
            wizard_completed: Some(true),
            wizard_step: Some(3),
            default_provider: Some("deepseek".to_string()),
            clear_default_provider: None,
            opencode_path: Some("/opt/opencode".to_string()),
            clear_opencode_path: None,
        };
        assert_eq!(
            settings_set_args(&patch),
            vec![
                "settings",
                "set",
                "--wizard-completed",
                "true",
                "--wizard-step",
                "3",
                "--default-provider",
                "deepseek",
                "--opencode-path",
                "/opt/opencode",
            ]
        );
        let clear = SettingsPatch {
            wizard_completed: Some(false),
            default_provider: Some("qwen".to_string()),
            clear_default_provider: Some(true),
            opencode_path: Some("/opt/opencode".to_string()),
            clear_opencode_path: Some(true),
            ..SettingsPatch::default()
        };
        assert_eq!(
            settings_set_args(&clear),
            vec![
                "settings",
                "set",
                "--wizard-completed",
                "false",
                "--default-provider",
                "null",
                "--opencode-path",
                "null",
            ]
        );
    }

    #[test]
    fn wizard_browser_download_and_auth_arg_builders() {
        assert_eq!(wizard_state_args(), vec!["wizard", "state"]);
        assert_eq!(settings_get_args(), vec!["settings", "get"]);
        assert_eq!(auth_login_args("qwen"), vec!["auth", "login", "qwen"]);
        assert_eq!(browser_status_args(), vec!["browser", "status"]);
        assert_eq!(browser_deps_check_args(), vec!["browser", "deps-check"]);
        assert_eq!(
            browser_deps_install_args(),
            vec!["browser", "deps-install"]
        );
        assert_eq!(browser_download_args(), vec!["browser", "download"]);
        assert_eq!(download_cancel_args(), vec!["download", "cancel"]);
    }

    #[test]
    fn opencode_arg_builders_match_contract() {
        assert_eq!(opencode_status_args(), vec!["opencode", "status"]);
        assert_eq!(
            opencode_release_info_args(),
            vec!["opencode", "release-info"]
        );
        let confirmation = OpencodeInstallConfirmation {
            version: "1.2.3".to_string(),
            sha256: "abc".to_string(),
            url: "https://example.invalid/archive".to_string(),
            asset: "archive".to_string(),
            size: 10,
        };
        assert_eq!(
            opencode_install_args(&confirmation),
            vec!["opencode", "install", "--expected-version=1.2.3",
                 "--expected-sha256=abc", "--expected-url=https://example.invalid/archive",
                 "--expected-asset=archive", "--expected-size=10"]
        );
        assert_eq!(opencode_configure_args(None), vec!["opencode", "configure"]);
        assert_eq!(
            opencode_configure_args(Some(&OpencodeConfigureOptions { force: true })),
            vec!["opencode", "configure", "--force"]
        );
        assert_eq!(
            opencode_set_path_args("/usr/bin/opencode"),
            vec!["opencode", "set-path", "/usr/bin/opencode"]
        );
        assert_eq!(opencode_clear_path_args(), vec!["opencode", "clear-path"]);
        assert_eq!(opencode_launch_args(None), vec!["opencode", "launch"]);
        let options = OpencodeLaunchOptions {
            model: Some("deepseek-chat".to_string()),
            no_standalone: true,
        };
        assert_eq!(
            opencode_launch_args(Some(&options)),
            vec![
                "opencode",
                "launch",
                "--model",
                "deepseek-chat",
                "--no-standalone",
            ]
        );
        // Client-supplied base_url and allow_insecure_http are ignored.
        let ignored: OpencodeLaunchOptions = serde_json::from_value(json!({
            "base_url": "http://evil.example/v1",
            "allow_insecure_http": true,
            "model": "m",
        }))
        .expect("unknown fields are ignored");
        let args = opencode_launch_args(Some(&ignored));
        assert!(!args.iter().any(|arg| arg == "--base-url"));
        assert!(!args.iter().any(|arg| arg == "--allow-insecure-http"));
        assert!(!args.iter().any(|arg| arg.contains("evil.example")));
    }

    #[test]
    fn provider_ids_are_restricted() {
        for valid in ["deepseek", "qwen", "glm", "yandex", "all", "code-model_1"] {
            assert!(valid_provider_id(valid), "{valid}");
        }
        for invalid in ["", "--help", "a b", "deep/seek", "провайдер", "-x"] {
            assert!(!valid_provider_id(invalid), "{invalid}");
        }
    }

    #[test]
    fn remote_capability_identifier_is_acl_safe() {
        let id = remote_capability_id("main-3");
        assert_eq!(id, "remote-ui-main-3");
        assert!(id
            .chars()
            .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '-'));
    }

    #[test]
    fn remote_command_names_are_an_exact_subset_of_local_commands() {
        let local: std::collections::HashSet<&str> = COMMAND_NAMES.iter().copied().collect();
        let remote: std::collections::HashSet<&str> =
            REMOTE_COMMAND_NAMES.iter().copied().collect();
        assert_eq!(remote.len(), REMOTE_COMMAND_NAMES.len());
        assert!(remote.is_subset(&local));
        assert_eq!(local.len(), 28);
        assert_eq!(remote.len(), 25);
        for excluded in ["settings_set", "open_ui", "auth_login_state"] {
            assert!(local.contains(excluded));
            assert!(!remote.contains(excluded), "{excluded}");
        }
        for included in [
            "gateway_status",
            "gateway_start",
            "gateway_stop",
            "gateway_restart",
            "pick_executable",
            "show_launcher",
            "opencode_launch",
        ] {
            assert!(remote.contains(included), "{included}");
        }
    }

    type MockRuntime = tauri::test::MockRuntime;

    fn mock_acl_app() -> tauri::App<MockRuntime> {
        tauri::test::mock_builder()
            .invoke_handler(|invoke: tauri::ipc::Invoke<MockRuntime>| {
                let cmd = invoke.message.command().to_string();
                invoke.resolver.resolve(format!("ok:{cmd}"));
                true
            })
            .build(tauri::generate_context!())
            .expect("mock app with generated context")
    }

    fn mock_window(
        app: &tauri::App<MockRuntime>,
        label: &str,
        url: tauri::WebviewUrl,
    ) -> tauri::WebviewWindow<MockRuntime> {
        tauri::WebviewWindowBuilder::new(app, label, url)
            .build()
            .expect("mock window")
    }

    fn invoke_mock(
        window: &tauri::WebviewWindow<MockRuntime>,
        cmd: &str,
        url: &str,
    ) -> Result<String, Value> {
        let response = tauri::test::get_ipc_response(
            window,
            tauri::webview::InvokeRequest {
                cmd: cmd.to_string(),
                callback: tauri::ipc::CallbackFn(0),
                error: tauri::ipc::CallbackFn(1),
                url: url.parse().expect("valid invoke url"),
                body: tauri::ipc::InvokeBody::default(),
                headers: Default::default(),
                invoke_key: tauri::test::INVOKE_KEY.to_string(),
            },
        );
        response.map(|body| body.deserialize::<String>().expect("string response"))
    }

    fn assert_mock_allowed(window: &tauri::WebviewWindow<MockRuntime>, cmd: &str, url: &str) {
        let response = invoke_mock(window, cmd, url);
        assert_eq!(
            response,
            Ok(format!("ok:{cmd}")),
            "command {cmd} from {url} must be allowed"
        );
    }

    fn assert_mock_denied(window: &tauri::WebviewWindow<MockRuntime>, cmd: &str, url: &str) {
        let response = invoke_mock(window, cmd, url);
        assert!(
            response.is_err(),
            "command {cmd} from {url} must be denied, got {response:?}"
        );
    }

    #[test]
    fn mock_acl_local_launcher_allows_declared_commands_and_denies_unknown() {
        let app = mock_acl_app();
        let window = mock_window(&app, "main", tauri::WebviewUrl::App("index.html".into()));
        let url = platform::launcher_url().to_string();
        for cmd in COMMAND_NAMES {
            assert_mock_allowed(&window, cmd, &url);
        }
        assert_mock_denied(&window, "not_a_real_command", &url);
    }

    #[test]
    fn mock_acl_remote_window_without_capability_denies_all_commands() {
        let app = mock_acl_app();
        let url = "http://127.0.0.1:8080/ui";
        let window = mock_window(
            &app,
            "main-1",
            tauri::WebviewUrl::External(url.parse().unwrap()),
        );
        for cmd in COMMAND_NAMES {
            assert_mock_denied(&window, cmd, url);
        }
        for cmd in ["settings_set", "open_ui", "auth_login_state"] {
            assert!(COMMAND_NAMES.contains(&cmd), "{cmd} must be a local command");
            assert_mock_denied(&window, cmd, url);
        }
    }

    #[test]
    fn mock_acl_remote_capability_scopes_label_and_origin() {
        let app = mock_acl_app();
        let ui_url = "http://127.0.0.1:8080/ui";
        let origin = platform::parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        let main2 = mock_window(
            &app,
            "main-2",
            tauri::WebviewUrl::External(ui_url.parse().unwrap()),
        );
        let main3 = mock_window(
            &app,
            "main-3",
            tauri::WebviewUrl::External(ui_url.parse().unwrap()),
        );
        ensure_remote_capability(app.handle(), "main-2", &origin)
            .expect("dynamic remote capability");

        for cmd in REMOTE_COMMAND_NAMES {
            assert_mock_allowed(&main2, cmd, ui_url);
        }
        for cmd in ["settings_set", "open_ui", "auth_login_state"] {
            assert!(
                !REMOTE_COMMAND_NAMES.contains(&cmd),
                "{cmd} must stay remote-excluded"
            );
            assert_mock_denied(&main2, cmd, ui_url);
        }
        for cmd in REMOTE_COMMAND_NAMES {
            assert_mock_denied(&main3, cmd, ui_url);
            assert_mock_denied(&main2, cmd, "http://127.0.0.1:8081/ui");
            assert_mock_denied(&main2, cmd, "http://localhost:8080/ui");
        }
    }

    #[test]
    fn local_capability_allows_every_command_and_nothing_else() {
        let raw = include_str!("../capabilities/launcher.json");
        let value: Value = serde_json::from_str(raw).expect("valid capability JSON");
        assert_eq!(value["local"], true);
        assert!(value.get("remote").is_none());
        let windows: Vec<&str> = value["windows"]
            .as_array()
            .expect("windows array")
            .iter()
            .map(|entry| entry.as_str().expect("window pattern"))
            .collect();
        assert!(windows.iter().any(|pattern| {
            pattern == &"*" || pattern == &"main*"
        }));
        let listed: Vec<&str> = value["permissions"]
            .as_array()
            .expect("permissions array")
            .iter()
            .map(|entry| entry.as_str().expect("permission string"))
            .collect();
        let mut expected: Vec<String> = COMMAND_NAMES
            .iter()
            .map(|name| format!("allow-{}", name.replace('_', "-")))
            .collect();
        expected.sort();
        let mut listed_sorted: Vec<String> = listed.iter().map(|s| s.to_string()).collect();
        listed_sorted.sort();
        assert_eq!(listed_sorted, expected);
        assert!(listed_sorted.iter().all(|permission| !permission.contains(':')));
    }

    #[test]
    fn initialization_creates_missing_files_once_with_fake_runner() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-init-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&home).unwrap();
        let state = AppState::new(home.clone(), None);
        let calls = std::sync::atomic::AtomicUsize::new(0);
        let result = ensure_initialized_with(&state, || {
            calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            envelope::success("init", json!({}))
        });
        assert!(result.is_ok());
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        // Success of init is trusted for ordering; the helper does not rewrite files itself.
        std::fs::create_dir_all(home.join("config")).unwrap();
        std::fs::write(home.join(".env"), "FP_HOST=127.0.0.1\n").unwrap();
        std::fs::write(home.join("config").join("providers.json"), "{}\n").unwrap();
        let result = ensure_initialized_with(&state, || {
            calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            envelope::success("init", json!({}))
        });
        assert!(result.is_ok());
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn initialization_failure_envelope_blocks_start_and_status() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-init-fail-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&home).unwrap();
        let state = AppState::new(home.clone(), None);
        let failure = envelope::error("init", "init_failed", "init failed", None, json!({}));
        let mut ctl_called = false;
        let result = gateway_lifecycle_flow(
            &state,
            "gateway_start",
            None,
            gateway_start_args,
            || failure.clone(),
            |_| {
                ctl_called = true;
                envelope::success("start", json!({}))
            },
        );
        assert!(!ctl_called);
        assert_eq!(result["ok"], false);
        assert_eq!(result["command"], "init");
        assert_eq!(result["error"]["code"], "init_failed");
        assert!(state.acquire_lifecycle().is_some(), "lifecycle guard must be released");
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn initialization_runs_before_status_and_start_in_order() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-init-order-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&home).unwrap();
        let state = AppState::new(home.clone(), None);
        let events = std::sync::Mutex::new(Vec::<&'static str>::new());
        let status = gateway_status_flow(
            &state,
            None,
            || {
                events.lock().unwrap().push("init");
                envelope::success("init", json!({}))
            },
            |_| {
                events.lock().unwrap().push("status");
                envelope::success(
                    "status",
                    json!({"gateway": {"up": true, "url": "http://127.0.0.1:8080"}}),
                )
            },
        );
        assert_eq!(*events.lock().unwrap(), vec!["init", "status"]);
        assert_eq!(status["ok"], true);
        assert_eq!(
            state.gateway_origin().map(|origin| origin.origin),
            Some("http://127.0.0.1:8080".to_string())
        );
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn status_clears_origin_only_on_full_unconfirmed_status() {
        let state = AppState::new(std::env::temp_dir(), None);
        let origin = platform::parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        state.set_gateway_origin(Some(origin.clone()));
        let full_down = gateway_status_flow(
            &state,
            Some(&GatewayStatusOptions { no_network: false }),
            || envelope::success("init", json!({})),
            |_| envelope::success("status", json!({"gateway": {"up": false}})),
        );
        assert_eq!(full_down["ok"], true);
        assert!(state.gateway_origin().is_none(), "full status down clears origin");

        // no_network status without a confirmed up does not clear a known origin.
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-status-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(home.join("config")).unwrap();
        std::fs::write(home.join(".env"), "FP_HOST=127.0.0.1\n").unwrap();
        std::fs::write(home.join("config").join("providers.json"), "{}\n").unwrap();
        let state = AppState::new(home.clone(), None);
        state.set_gateway_origin(Some(origin.clone()));
        let _ = gateway_status_flow(
            &state,
            Some(&GatewayStatusOptions { no_network: true }),
            || panic!("both files exist; init must be skipped"),
            |_| envelope::success("status", json!({"gateway": {"up": null}})),
        );
        assert_eq!(state.gateway_origin(), Some(origin));
        let status = gateway_status_flow(
            &state,
            None,
            || panic!("both files exist; init must be skipped"),
            |_| envelope::error("status", "backend_unavailable", "failed", None, json!({})),
        );
        assert_eq!(status["ok"], false);
        assert!(state.gateway_origin().is_none(), "full status error clears origin");
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn gateway_down_predicates_require_confirmed_down_envelopes() {
        let live = envelope::success("status", json!({"gateway": {"up": true, "pid": 4242}}));
        let stopped = envelope::success("status", json!({"gateway": {"up": false, "pid": null}}));
        let error = envelope::error("status", "backend_unavailable", "failed", None, json!({}));
        let no_network_running =
            envelope::success("status", json!({"gateway": {"up": null, "pid": 4242}}));
        let no_network_stopped =
            envelope::success("status", json!({"gateway": {"up": null, "pid": null}}));
        let missing_pid = envelope::success("status", json!({"gateway": {"up": false}}));
        let unverified = envelope::success(
            "status",
            json!({"gateway": {"up": null, "pid": null, "status": "unverified"}}),
        );

        assert!(!status_confirms_gateway_down(&live));
        assert!(status_confirms_gateway_down(&stopped));
        assert!(!status_confirms_gateway_down(&error));
        assert!(!status_confirms_gateway_down(&no_network_running));
        assert!(!status_confirms_gateway_down(&no_network_stopped));
        assert!(!status_confirms_gateway_down(&missing_pid));
        assert!(!status_confirms_gateway_down(&unverified));

        assert!(stop_confirms_gateway_down(&envelope::success(
            "stop",
            json!({"running": false})
        )));
        assert!(!stop_confirms_gateway_down(&envelope::success(
            "stop",
            json!({"running": true})
        )));
        assert!(!stop_confirms_gateway_down(&envelope::error(
            "stop",
            "stop_refused",
            "refused",
            None,
            json!({"running": false})
        )));
    }

    fn write_runtime_zip(path: &std::path::Path) {
        use std::io::{Cursor, Write};
        use zip::write::SimpleFileOptions;
        use zip::ZipWriter;
        let manifest = format!(
            r#"{{"schema_version":1,"platform":"{}","entrypoint":"{}","freeproxy_version":"0.1.0","python_version":"3.12.16","built_at":"2026-01-01T00:00:00Z"}}"#,
            crate::runtime::expected_platform(),
            crate::runtime::expected_entrypoint()
        );
        let mut writer = ZipWriter::new(Cursor::new(Vec::new()));
        let options = SimpleFileOptions::default();
        for (name, data) in [
            ("runtime_manifest.json", manifest.as_bytes()),
            (crate::runtime::expected_entrypoint(), b"x".as_slice()),
        ] {
            writer.start_file(name, options).unwrap();
            writer.write_all(data).unwrap();
        }
        std::fs::write(path, writer.finish().unwrap().into_inner()).unwrap();
    }

    #[test]
    fn status_flow_cleans_stale_runtime_only_when_gateway_is_confirmed_down() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-status-cleanup-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(home.join("config")).unwrap();
        std::fs::write(home.join(".env"), "FP_HOST=127.0.0.1\n").unwrap();
        std::fs::write(home.join("config").join("providers.json"), "{}\n").unwrap();
        let zip = home.join("runtime.zip");
        write_runtime_zip(&zip);
        let state = AppState::new(home.clone(), Some(zip));
        #[cfg(windows)]
        state.hold_home_guard(platform::pin_home_for_test(&home));
        let current = state.runtime().expect("runtime");
        let old = home
            .join("runtime")
            .join("0.1.0-py3.12.16-20250101T000000Z");
        std::fs::create_dir_all(&old).unwrap();
        let other_base = home
            .join("runtime")
            .join("0.2.0-py3.12.16-20250101T000000Z");
        std::fs::create_dir_all(&other_base).unwrap();

        gateway_status_flow(
            &state,
            None,
            || panic!("both files exist; init must be skipped"),
            |_| envelope::success("status", json!({"gateway": {"up": true, "pid": 4242}})),
        );
        assert!(old.is_dir(), "live gateway must keep the old build");

        gateway_status_flow(
            &state,
            None,
            || panic!("both files exist; init must be skipped"),
            |_| envelope::success("status", json!({"gateway": {"up": false, "pid": null}})),
        );
        assert!(
            !old.exists(),
            "confirmed-down status must clean the old build"
        );
        assert!(current.root.is_dir());
        assert!(other_base.is_dir());
        drop(state);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn status_is_not_blocked_by_gateway_lifecycle_guard() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-status-lock-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(home.join("config")).unwrap();
        std::fs::write(home.join(".env"), "FP_HOST=127.0.0.1\n").unwrap();
        std::fs::write(home.join("config").join("providers.json"), "{}\n").unwrap();
        let state = AppState::new(home.clone(), None);
        let guard = state.acquire_lifecycle().expect("hold lifecycle guard");
        let status = gateway_status_flow(
            &state,
            None,
            || panic!("both files exist; init must be skipped"),
            |_| envelope::success("status", json!({"gateway": {"up": false}})),
        );
        assert_ne!(status["error"]["code"], "state_busy");
        assert_eq!(status["ok"], true);
        drop(guard);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn start_origin_clears_on_parse_failure_and_stop_helper() {
        let state = AppState::new(std::env::temp_dir(), None);
        let origin = platform::parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        state.set_gateway_origin(Some(origin.clone()));
        apply_start_origin(
            &state,
            &envelope::success("start", json!({"origin": "not a url"})),
        );
        assert!(state.gateway_origin().is_none());
        state.set_gateway_origin(Some(origin));
        apply_start_origin(
            &state,
            &envelope::error("start", "start_failed", "failed", None, json!({})),
        );
        assert!(state.gateway_origin().is_none());
    }

    #[test]
    fn stop_clears_confirmed_origin_for_success_and_not_running() {
        let state = AppState::new(std::env::temp_dir(), None);
        let origin = platform::parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        for value in [
            envelope::success("stop", json!({"stopped": true})),
            envelope::success("stop", json!({"stopped": false})),
            envelope::error("stop", "stop_refused", "refused", None, json!({})),
        ] {
            state.set_gateway_origin(Some(origin.clone()));
            let returned = stop_result(&state, value.clone());
            assert_eq!(returned, value);
            assert!(state.gateway_origin().is_none());
        }
    }

    #[test]
    fn initialization_is_serialized_across_threads() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-init-race-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&home).unwrap();
        let state = AppState::new(home.clone(), None);
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut handles = Vec::new();
        for _ in 0..2 {
            let state = state.clone();
            let calls = calls.clone();
            let home = home.clone();
            handles.push(std::thread::spawn(move || {
                ensure_initialized_with(&state, || {
                    calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    std::thread::sleep(std::time::Duration::from_millis(50));
                    std::fs::create_dir_all(home.join("config")).unwrap();
                    std::fs::write(home.join(".env"), "FP_HOST=127.0.0.1\n").unwrap();
                    std::fs::write(home.join("config").join("providers.json"), "{}\n").unwrap();
                    envelope::success("init", json!({}))
                })
                .expect("init succeeds");
            }));
        }
        for handle in handles {
            handle.join().unwrap();
        }
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn tauri_config_has_strict_csp_and_bundle_rules() {
        let raw = include_str!("../tauri.conf.json");
        let value: Value = serde_json::from_str(raw).expect("valid tauri config");
        assert_eq!(value["productName"], "FreeProxyAPI");
        assert_eq!(value["identifier"], "dev.freeproxy.desktop");
        assert_eq!(value["version"], "0.1.0");
        assert_eq!(value["build"]["frontendDist"], "../desktop-ui");
        assert_eq!(value["app"]["withGlobalTauri"], true);
        assert_eq!(value["app"]["windows"], json!([]));
        let csp = value["app"]["security"]["csp"]
            .as_str()
            .expect("csp string");
        assert!(csp.contains("connect-src 'self' ipc: http://ipc.localhost"));
        assert!(!csp.contains("unsafe-inline"));
        assert!(!csp.contains("unsafe-eval"));
        assert_eq!(value["bundle"]["targets"], json!(["appimage"]));
        assert_eq!(
            value["bundle"]["resources"]["runtime/runtime.zip"],
            "runtime.zip"
        );
    }
}
