use std::sync::Arc;

use serde::Deserialize;
use serde_json::{json, Value};
use tauri::ipc::CapabilityBuilder;
use tauri::{AppHandle, Manager};
use tauri_plugin_dialog::DialogExt;

use crate::command_names::COMMAND_NAMES;
use crate::ctl;
use crate::envelope;
use crate::jobs::JobKind;
use crate::platform;
use crate::AppState;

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

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OpencodeConfigureOptions {
    pub force: bool,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct OpencodeLaunchOptions {
    pub base_url: Option<String>,
    pub model: Option<String>,
    pub no_standalone: bool,
    pub allow_insecure_http: bool,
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

pub fn opencode_install_args() -> Vec<String> {
    vec!["opencode".to_string(), "install".to_string()]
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

pub fn opencode_launch_args(options: Option<&OpencodeLaunchOptions>) -> Vec<String> {
    let mut args = vec!["opencode".to_string(), "launch".to_string()];
    if let Some(options) = options {
        if let Some(base_url) = &options.base_url {
            args.push("--base-url".to_string());
            args.push(base_url.clone());
        }
        if let Some(model) = &options.model {
            args.push("--model".to_string());
            args.push(model.clone());
        }
        if options.no_standalone {
            args.push("--no-standalone".to_string());
        }
        if options.allow_insecure_http {
            args.push("--allow-insecure-http".to_string());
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

fn apply_status_origin(state: &AppState, value: &Value) {
    let parsed = value
        .pointer("/data/gateway/url")
        .and_then(Value::as_str)
        .and_then(platform::parse_gateway_origin);
    state.set_gateway_origin(parsed);
}

fn apply_start_origin(state: &AppState, value: &Value) {
    if let Some(origin) = value
        .pointer("/data/origin")
        .and_then(Value::as_str)
        .and_then(platform::parse_gateway_origin)
    {
        state.set_gateway_origin(Some(origin));
    }
}

fn success_envelope(command: &str, data: Value) -> Value {
    envelope::success(command, data)
}

fn remote_capability_id(origin: &str) -> String {
    let mut id = String::from("remote-ui-");
    for ch in origin.chars() {
        if ch.is_ascii_alphanumeric() {
            id.push(ch.to_ascii_lowercase());
        } else {
            id.push('-');
        }
    }
    id
}

fn ensure_remote_capability(
    app: &AppHandle,
    state: &AppState,
    origin: &platform::GatewayOrigin,
) -> Result<(), String> {
    if state.has_remote_origin(&origin.origin) {
        return Ok(());
    }
    let mut builder = CapabilityBuilder::new(remote_capability_id(&origin.origin))
        .local(false)
        .remote(origin.origin.clone())
        .window("main");
    for name in COMMAND_NAMES {
        builder = builder.permission(format!("allow-{}", name.replace('_', "-")));
    }
    app.add_capability(builder)
        .map_err(|_| "cannot authorize the gateway UI origin.".to_string())?;
    state.remember_remote_origin(origin.origin.clone());
    Ok(())
}

// ---------- gateway lifecycle ----------

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_status(app: AppHandle, options: Option<GatewayStatusOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_status", move || {
        let Some(_guard) = state.acquire_lifecycle() else {
            return state_busy("gateway_status");
        };
        let args = gateway_status_args(options.as_ref());
        let value = ctl::run_ctl(&state, &args, "gateway_status");
        if value.get("ok").and_then(Value::as_bool) == Some(true) {
            apply_status_origin(&state, &value);
        }
        value
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_start(app: AppHandle, options: Option<GatewayOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_start", move || {
        let Some(_guard) = state.acquire_lifecycle() else {
            return state_busy("gateway_start");
        };
        let args = gateway_start_args(options.as_ref());
        let value = ctl::run_ctl(&state, &args, "gateway_start");
        if value.get("ok").and_then(Value::as_bool) == Some(true) {
            apply_start_origin(&state, &value);
        }
        value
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
        ctl::run_ctl(&state, &args, "gateway_stop")
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn gateway_restart(app: AppHandle, options: Option<GatewayOptions>) -> Value {
    let state = state_from_app(&app);
    run_blocking("gateway_restart", move || {
        let Some(_guard) = state.acquire_lifecycle() else {
            return state_busy("gateway_restart");
        };
        let args = gateway_restart_args(options.as_ref());
        let value = ctl::run_ctl(&state, &args, "gateway_restart");
        if value.get("ok").and_then(Value::as_bool) == Some(true) {
            apply_start_origin(&state, &value);
        }
        value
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
        let snapshot = state.jobs.snapshot(JobKind::Auth);
        if snapshot.running && !request.restart {
            let provider = snapshot
                .provider
                .clone()
                .unwrap_or_else(|| request.provider.clone());
            return success_envelope(
                "auth_login_start",
                json!({"running": true, "provider": provider}),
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
            Err(message) => backend_unavailable("auth_login_start", &message),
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
        if state
            .jobs
            .any_running(&[JobKind::BrowserDownload, JobKind::OpencodeInstall])
        {
            return download_busy("browser_download_start");
        }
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
            Err(message) => backend_unavailable("browser_download_start", &message),
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn opencode_install_start(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("opencode_install_start", move || {
        if state
            .jobs
            .any_running(&[JobKind::BrowserDownload, JobKind::OpencodeInstall])
        {
            return download_busy("opencode_install_start");
        }
        let runtime = match state.runtime() {
            Ok(runtime) => runtime,
            Err(message) => return gateway_missing("opencode_install_start", &message),
        };
        let args = opencode_install_args();
        match state.jobs.start(
            JobKind::OpencodeInstall,
            &runtime.entrypoint,
            &state.app_home,
            &args,
            None,
            false,
        ) {
            Ok(()) => success_envelope("opencode_install_start", json!({"running": true})),
            Err(message) => backend_unavailable("opencode_install_start", &message),
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn browser_deps_install_start(app: AppHandle) -> Value {
    let state = state_from_app(&app);
    run_blocking("browser_deps_install_start", move || {
        if state.jobs.snapshot(JobKind::BrowserDeps).running {
            return success_envelope("browser_deps_install_start", json!({"running": true}));
        }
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
            Ok(()) => success_envelope("browser_deps_install_start", json!({"running": true})),
            Err(message) => backend_unavailable("browser_deps_install_start", &message),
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
        Err(message) => gateway_missing("app_info", &message),
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
pub async fn open_ui(app: AppHandle, request: OpenUiRequest) -> Value {
    let state = state_from_app(&app);
    let Some(origin) = state.gateway_origin() else {
        return envelope::error(
            "open_ui",
            "gateway_unavailable",
            "the gateway origin is not known yet.",
            Some("Refresh the gateway status and try again."),
            json!({}),
        );
    };
    let screen = request.screen.unwrap_or_else(|| "home".to_string());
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
    if let Err(message) = ensure_remote_capability(&app, &state, &origin) {
        return backend_unavailable("open_ui", &message);
    }
    let parsed = match tauri::Url::parse(&url) {
        Ok(parsed) => parsed,
        Err(_) => return backend_unavailable("open_ui", "cannot build the gateway UI URL."),
    };
    let Some(window) = app.get_webview_window("main") else {
        return backend_unavailable("open_ui", "the main window is not available.");
    };
    match window.navigate(parsed) {
        Ok(()) => success_envelope("open_ui", json!({"url": url})),
        Err(_) => backend_unavailable("open_ui", "cannot navigate to the gateway UI."),
    }
}

#[tauri::command(rename_all = "snake_case")]
pub async fn show_launcher(app: AppHandle) -> Value {
    let Some(window) = app.get_webview_window("main") else {
        return backend_unavailable("show_launcher", "the main window is not available.");
    };
    let url = platform::launcher_url();
    match window.navigate(url.clone()) {
        Ok(()) => success_envelope("show_launcher", json!({"url": url.as_str()})),
        Err(_) => backend_unavailable("show_launcher", "cannot navigate to the launcher."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
        assert_eq!(opencode_install_args(), vec!["opencode", "install"]);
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
            base_url: Some("http://127.0.0.1:8080".to_string()),
            model: Some("deepseek-chat".to_string()),
            no_standalone: true,
            allow_insecure_http: true,
        };
        assert_eq!(
            opencode_launch_args(Some(&options)),
            vec![
                "opencode",
                "launch",
                "--base-url",
                "http://127.0.0.1:8080",
                "--model",
                "deepseek-chat",
                "--no-standalone",
                "--allow-insecure-http",
            ]
        );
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
        let id = remote_capability_id("http://127.0.0.1:8080");
        assert!(id.starts_with("remote-ui-"));
        assert!(id
            .chars()
            .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '-'));
    }

    #[test]
    fn local_capability_allows_every_command_and_nothing_else() {
        let raw = include_str!("../capabilities/launcher.json");
        let value: Value = serde_json::from_str(raw).expect("valid capability JSON");
        assert_eq!(value["local"], true);
        assert_eq!(value["windows"], json!(["main"]));
        assert!(value.get("remote").is_none());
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
