mod command_names;
mod commands;
mod ctl;
mod envelope;
mod jobs;
mod platform;
mod process;
mod runtime;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use jobs::Jobs;
use runtime::RuntimeInfo;
use tauri::path::BaseDirectory;
use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::{
    AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};

#[cfg(windows)]
const DATA_DIR_ERROR_PAGE: &str = "data-dir-error.html";
const PREPARING_WINDOW_LABEL: &str = "preparing";
#[cfg(windows)]
const DATA_ERROR_WINDOW_LABEL: &str = "data-error";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WindowKind {
    Launcher,
    Remote(String),
}

#[derive(Debug)]
pub struct WindowState {
    pub current_label: String,
    pub kind: WindowKind,
    pub next_id: u64,
}

impl WindowState {
    pub(crate) fn next_label(&mut self) -> String {
        let id = self.next_id;
        self.next_id += 1;
        format!("main-{id}")
    }

    pub(crate) fn next_remote_label(&mut self) -> String {
        let id = self.next_id;
        self.next_id += 1;
        format!("remote-ui-{id}")
    }
}

pub struct AppState {
    pub app_home: PathBuf,
    pub runtime_zip: Option<PathBuf>,
    pub jobs: Jobs,
    runtime: Mutex<Option<RuntimeInfo>>,
    lifecycle_busy: Arc<AtomicBool>,
    lifecycle_epoch: Arc<AtomicU64>,
    preparing: AtomicBool,
    remote_action_busy: Arc<AtomicBool>,
    opencode_version: Mutex<Option<(String, serde_json::Value)>>,
    pub(crate) init_lock: Mutex<()>,
    gateway_origin: Mutex<Option<platform::GatewayOrigin>>,
    home_guard: Mutex<Option<platform::AppHomeGuard>>,
    window_flow: Mutex<WindowState>,
}

pub struct LifecycleGuard {
    flag: Arc<AtomicBool>,
    epoch: Option<Arc<AtomicU64>>,
}

impl Drop for LifecycleGuard {
    fn drop(&mut self) {
        if let Some(epoch) = &self.epoch {
            epoch.fetch_add(1, Ordering::SeqCst);
        }
        self.flag.store(false, Ordering::SeqCst);
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl AppState {
    pub fn new(app_home: PathBuf, runtime_zip: Option<PathBuf>) -> Arc<Self> {
        Arc::new(Self {
            app_home,
            runtime_zip,
            jobs: Jobs::new(),
            runtime: Mutex::new(None),
            lifecycle_busy: Arc::new(AtomicBool::new(false)),
            lifecycle_epoch: Arc::new(AtomicU64::new(0)),
            preparing: AtomicBool::new(false),
            remote_action_busy: Arc::new(AtomicBool::new(false)),
            opencode_version: Mutex::new(None),
            init_lock: Mutex::new(()),
            gateway_origin: Mutex::new(None),
            home_guard: Mutex::new(None),
            window_flow: Mutex::new(WindowState {
                current_label: if cfg!(windows) { "preparing" } else { "main" }.to_string(),
                kind: WindowKind::Launcher,
                next_id: 1,
            }),
        })
    }

    /// Keep the pinned application data directory handle alive for the whole
    /// process lifetime (Windows ACL guard).
    pub fn hold_home_guard(&self, guard: platform::AppHomeGuard) {
        *lock(&self.home_guard) = Some(guard);
    }

    /// Windows runtime access must never precede successful ACL preparation.
    pub fn home_prepared(&self) -> bool {
        #[cfg(windows)]
        {
            lock(&self.home_guard).is_some()
        }
        #[cfg(not(windows))]
        {
            true
        }
    }

    pub fn runtime(&self) -> Result<RuntimeInfo, String> {
        if !self.home_prepared() {
            return Err("application data directory is not prepared".to_string());
        }
        let mut guard = lock(&self.runtime);
        if let Some(info) = guard.as_ref() {
            if info.entrypoint.is_file() && !platform::is_link_like(&info.entrypoint) {
                return Ok(info.clone());
            }
        }
        *guard = None;
        let Some(zip) = self.runtime_zip.as_ref() else {
            return Err("bundled runtime archive is missing".to_string());
        };
        let info = runtime::ensure_runtime(&self.app_home, zip)?;
        *guard = Some(info.clone());
        Ok(info)
    }

    /// Remove stale runtime builds for the cached runtime root. Call only when
    /// the gateway is confirmed not running.
    pub fn cleanup_stale_runtime(&self) -> Result<(), String> {
        let root = {
            let guard = lock(&self.runtime);
            let Some(info) = guard.as_ref() else {
                return Ok(());
            };
            info.root.clone()
        };
        runtime::cleanup_stale_versions(&self.app_home, &root)
    }

    pub fn acquire_lifecycle(&self) -> Option<LifecycleGuard> {
        // Serialize the beginning of a mutation with status commits and window creation.
        let _flow = lock(&self.window_flow);
        self.lifecycle_busy
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| {
                self.lifecycle_epoch.fetch_add(1, Ordering::SeqCst);
                LifecycleGuard {
                    flag: self.lifecycle_busy.clone(),
                    epoch: Some(self.lifecycle_epoch.clone()),
                }
            })
    }

    pub fn acquire_remote_action(&self) -> Option<LifecycleGuard> {
        self.remote_action_busy
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| LifecycleGuard {
                flag: self.remote_action_busy.clone(),
                epoch: None,
            })
    }

    // Only the native, user-approved version probe or path selection writes this cache.
    pub fn remember_opencode_version(
        &self,
        binary_path: Option<String>,
        value: &serde_json::Value,
    ) {
        let data = value.get("data");
        let entry = data.and_then(|data| {
            let binary = binary_path?;
            let version = data.get("version")?;
            version.as_str()?;
            Some((binary, version.clone()))
        });
        *lock(&self.opencode_version) = entry;
    }

    pub fn apply_cached_opencode_version(
        &self,
        binary_path: Option<String>,
        value: &mut serde_json::Value,
    ) {
        let cached = lock(&self.opencode_version);
        if let Some((binary, version)) = cached.as_ref() {
            if let Some(data) = value.get_mut("data") {
                if binary_path.as_deref() == Some(binary.as_str()) {
                    data["version"] = version.clone();
                }
            }
        }
    }

    pub fn gateway_origin(&self) -> Option<platform::GatewayOrigin> {
        lock(&self.gateway_origin).clone()
    }

    /// Update the confirmed gateway origin under the window-flow lock so a
    /// concurrent open_ui/stop cannot race capability registration.
    pub fn set_gateway_origin(&self, origin: Option<platform::GatewayOrigin>) {
        let _flow = lock(&self.window_flow);
        *lock(&self.gateway_origin) = origin;
    }

    /// Reserve a generation before querying the gateway. Older queries and
    /// queries during a mutation cannot commit a stale origin or cleanup.
    pub fn status_epoch(&self) -> Option<u64> {
        let _flow = lock(&self.window_flow);
        if self.lifecycle_busy.load(Ordering::SeqCst) {
            None
        } else {
            Some(
                self.lifecycle_epoch
                    .fetch_add(1, Ordering::SeqCst)
                    .wrapping_add(1),
            )
        }
    }

    /// Commit only if no newer query or lifecycle operation intervened.
    /// The flow lock also prevents a new mutation from starting during cleanup.
    pub fn apply_status_if_current(
        &self,
        epoch: Option<u64>,
        origin: Option<Option<platform::GatewayOrigin>>,
        cleanup: bool,
    ) {
        let _flow = lock(&self.window_flow);
        if self.lifecycle_busy.load(Ordering::SeqCst)
            || epoch != Some(self.lifecycle_epoch.load(Ordering::SeqCst))
        {
            return;
        }
        if let Some(origin) = origin {
            *lock(&self.gateway_origin) = origin;
        }
        if cleanup {
            let _ = self.cleanup_stale_runtime();
        }
    }

    pub fn lock_window_flow(&self) -> MutexGuard<'_, WindowState> {
        lock(&self.window_flow)
    }

    pub fn current_window_label(&self) -> String {
        lock(&self.window_flow).current_label.clone()
    }

    /// True while the Windows ACL preparation runs and the preparing window
    /// must stay open so the blocking helper is never orphaned.
    pub fn prepare_in_progress(&self) -> bool {
        self.preparing.load(Ordering::SeqCst)
    }

    fn set_prepare_in_progress(&self, value: bool) {
        self.preparing.store(value, Ordering::SeqCst);
    }
}

fn marker_path_in_temp_dir(path: &Path) -> bool {
    let Some(parent) = path.parent() else {
        return false;
    };
    let Ok(temp) = std::env::temp_dir().canonicalize() else {
        return false;
    };
    let Ok(parent) = parent.canonicalize() else {
        return false;
    };
    parent == temp
}

/// Write a fresh file and rename it over the marker. Never truncate an
/// existing file: it may be a hard link to a different file.
fn write_marker_value(path: &Path, value: &str) -> bool {
    use std::fs::{self, OpenOptions};
    use std::io::{ErrorKind, Write};
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT: AtomicU64 = AtomicU64::new(0);
    let Some(parent) = path.parent() else {
        return false;
    };
    match fs::symlink_metadata(path) {
        Ok(meta) if !meta.is_file() || platform::is_link_like(path) => return false,
        Ok(_) => {}
        Err(err) if err.kind() == ErrorKind::NotFound => {}
        Err(_) => return false,
    }
    for _ in 0..64 {
        let temp = parent.join(format!(
            ".freeproxy-marker-{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        let mut file = match OpenOptions::new().write(true).create_new(true).open(&temp) {
            Ok(file) => file,
            Err(err) if err.kind() == ErrorKind::AlreadyExists => continue,
            Err(_) => return false,
        };
        let written = file.write_all(value.as_bytes()).is_ok();
        drop(file);
        let renamed = written && fs::rename(&temp, path).is_ok();
        if !renamed {
            let _ = fs::remove_file(&temp);
        }
        return renamed;
    }
    false
}

fn write_test_page_marker(url: &tauri::Url) {
    let value = platform::page_marker_value(url);
    if !platform::page_marker_writable(value) {
        return;
    }
    let Some(path) = std::env::var_os("FREEPROXY_TEST_PAGE_MARKER") else {
        return;
    };
    if path.is_empty() {
        return;
    }
    let path = PathBuf::from(path);
    if !marker_path_in_temp_dir(&path) {
        return;
    }
    let _ = write_marker_value(&path, value);
}

/// Build one shell window. Every transition uses a fresh, never-reused label.
pub(crate) fn build_window(
    app: &AppHandle,
    state: &Arc<AppState>,
    label: &str,
    url: WebviewUrl,
    visible: bool,
) -> tauri::Result<WebviewWindow> {
    let state_for_nav = state.clone();
    let remote = matches!(&url, WebviewUrl::External(_));
    WebviewWindowBuilder::new(app, label, url)
        .title("FreeProxyAPI")
        .inner_size(1180.0, 780.0)
        .min_inner_size(960.0, 640.0)
        .center()
        .visible(visible)
        .on_page_load(move |_webview, payload| {
            if payload.event() == PageLoadEvent::Finished {
                write_test_page_marker(payload.url());
            }
        })
        .on_navigation(move |url| {
            // HTTP and bundled pages are never allowed to reuse each other's window role.
            platform::navigation_allowed(url, state_for_nav.gateway_origin().as_ref(), remote)
        })
        // A remote document must not be able to launch the system browser merely
        // by navigating or opening a popup. Login uses the explicit auth command.
        .on_new_window(|_url, _features| NewWindowResponse::Deny)
        .build()
}

#[cfg(windows)]
fn data_dir_error_url(error: platform::PrepareError) -> WebviewUrl {
    WebviewUrl::App(format!("{DATA_DIR_ERROR_PAGE}#{}", error.code()).into())
}

#[cfg(windows)]
fn data_dir_error_title(code: &str) -> String {
    format!("FreeProxyAPI - ошибка папки данных ({code})")
}

/// Release the preparing-window close guard and close that window. The flag is
/// cleared first so the programmatic close is not blocked by the close handler.
#[cfg(windows)]
fn close_preparing_window(app: &AppHandle, state: &Arc<AppState>, label: &str) {
    state.set_prepare_in_progress(false);
    commands::close_old_window(app, label);
}

#[cfg(windows)]
fn finish_windows_prepare(
    app: &AppHandle,
    state: &Arc<AppState>,
    result: Result<platform::AppHomeGuard, platform::PrepareError>,
) {
    let mut flow = state.lock_window_flow();
    let preparing_label = flow.current_label.clone();
    let label = flow.next_label();
    match result {
        Ok(guard) => {
            state.hold_home_guard(guard);
            match build_window(
                app,
                state,
                &label,
                WebviewUrl::App("index.html".into()),
                false,
            ) {
                Ok(window) => match window.show() {
                    Ok(()) => {
                        let _ = window.set_focus();
                        close_preparing_window(app, state, &preparing_label);
                        flow.current_label = label;
                        flow.kind = WindowKind::Launcher;
                        return;
                    }
                    Err(_) => {
                        let _ = window.close();
                    }
                },
                Err(_) => {}
            }
            if let Ok(window) = build_window(
                app,
                state,
                DATA_ERROR_WINDOW_LABEL,
                WebviewUrl::App(DATA_DIR_ERROR_PAGE.into()),
                true,
            ) {
                let _ = window.set_title("FreeProxyAPI - ошибка запуска");
                let _ = window.set_focus();
                close_preparing_window(app, state, &preparing_label);
                flow.current_label = DATA_ERROR_WINDOW_LABEL.to_string();
                flow.kind = WindowKind::Launcher;
            } else {
                close_preparing_window(app, state, &preparing_label);
            }
        }
        Err(error) => {
            if let Ok(window) = build_window(
                app,
                state,
                DATA_ERROR_WINDOW_LABEL,
                data_dir_error_url(error),
                true,
            ) {
                let _ = window.set_title(&data_dir_error_title(error.code()));
                let _ = window.set_focus();
                close_preparing_window(app, state, &preparing_label);
                flow.current_label = DATA_ERROR_WINDOW_LABEL.to_string();
                flow.kind = WindowKind::Launcher;
            } else {
                close_preparing_window(app, state, &preparing_label);
            }
        }
    }
}

/// Tauri application entry point.
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            let label = app
                .try_state::<Arc<AppState>>()
                .map(|state| state.inner().current_window_label())
                .unwrap_or_else(|| "main".to_string());
            if let Some(window) = app.get_webview_window(&label) {
                let _ = window.unminimize();
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == PREPARING_WINDOW_LABEL
                    && window
                        .try_state::<Arc<AppState>>()
                        .is_some_and(|state| state.prepare_in_progress())
                {
                    api.prevent_close();
                }
            }
        })
        .setup(|app| {
            let app_home = platform::current_app_home();
            let runtime_zip = app
                .path()
                .resolve("runtime.zip", BaseDirectory::Resource)
                .ok();
            let state = AppState::new(app_home, runtime_zip);
            #[cfg(windows)]
            {
                app.manage(state.clone());
                let acl_script = app
                    .path()
                    .resolve(platform::ACL_SCRIPT_RESOURCE, BaseDirectory::Resource)
                    .ok();
                state.set_prepare_in_progress(true);
                let preparing = match build_window(
                    app.handle(),
                    &state,
                    PREPARING_WINDOW_LABEL,
                    WebviewUrl::App("preparing.html".into()),
                    true,
                ) {
                    Ok(window) => window,
                    Err(error) => {
                        state.set_prepare_in_progress(false);
                        return Err(error.into());
                    }
                };
                let _ = preparing.set_focus();
                let app_home = state.app_home.clone();
                let app_handle = app.handle().clone();
                tauri::async_runtime::spawn_blocking(move || {
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        platform::prepare_windows_data_dir(&app_home, acl_script.as_deref())
                    }))
                    .unwrap_or_else(|_| Err(platform::PrepareError::preparation_panicked()));
                    let finish_handle = app_handle.clone();
                    let state_for_finish = state.clone();
                    let state_for_fail = state;
                    if app_handle
                        .run_on_main_thread(move || {
                            finish_windows_prepare(&finish_handle, &state_for_finish, result);
                        })
                        .is_err()
                    {
                        state_for_fail.set_prepare_in_progress(false);
                    }
                });
                Ok(())
            }
            #[cfg(not(windows))]
            {
                app.manage(state.clone());
                build_window(
                    app.handle(),
                    &state,
                    "main",
                    WebviewUrl::App("index.html".into()),
                    true,
                )?;
                Ok(())
            }
        })
        .invoke_handler(tauri::generate_handler![
            commands::gateway_status,
            commands::gateway_start,
            commands::gateway_stop,
            commands::gateway_restart,
            commands::wizard_state,
            commands::settings_get,
            commands::settings_set,
            commands::auth_login_start,
            commands::auth_login_state,
            commands::job_state,
            commands::browser_download_start,
            commands::opencode_install_start,
            commands::browser_deps_install_start,
            commands::browser_deps_cancel,
            commands::download_progress,
            commands::download_cancel,
            commands::browser_status,
            commands::browser_deps_check,
            commands::opencode_status,
            commands::opencode_release_info,
            commands::opencode_configure,
            commands::opencode_set_path,
            commands::opencode_clear_path,
            commands::opencode_launch,
            commands::pick_executable,
            commands::app_info,
            commands::open_ui,
            commands::show_launcher,
            commands::remote_gateway_status,
            commands::remote_opencode_status,
            commands::request_desktop_action,
        ])
        .build(tauri::generate_context!())
        .expect("error while building the FreeProxyAPI desktop application")
        .run(|app_handle, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app_handle.try_state::<Arc<AppState>>() {
                    // Background jobs die with the window; the gateway itself is
                    // detached by freeproxy-up and keeps running.
                    state.jobs.kill_all();
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_runtime_archive_reports_error_not_panic() {
        let state = AppState::new(std::env::temp_dir().join("freeproxy-missing-home"), None);
        let error = state.runtime().expect_err("missing runtime");
        assert!(error.contains("missing") || (cfg!(windows) && error.contains("not prepared")));
    }

    #[cfg(windows)]
    #[test]
    fn unprepared_home_never_extracts_runtime() {
        let home = unique_temp_marker_path("unprepared-home");
        let state = AppState::new(home.clone(), Some(home.join("runtime.zip")));
        assert!(!state.home_prepared());
        assert_eq!(
            state.runtime().unwrap_err(),
            "application data directory is not prepared"
        );
        assert!(!home.exists());
    }

    #[test]
    fn page_marker_value_matches_platform_pages() {
        for (raw, expected) in [
            ("http://tauri.localhost/", "launcher"),
            ("http://tauri.localhost/index.html", "launcher"),
            (
                "http://tauri.localhost/data-dir-error.html#data_dir_link",
                "error",
            ),
            ("http://tauri.localhost/preparing.html", "preparing"),
            ("http://tauri.localhost/elsewhere.html", "other"),
        ] {
            let url = tauri::Url::parse(raw).unwrap();
            assert_eq!(platform::page_marker_value(&url), expected, "{raw}");
        }
    }

    #[test]
    fn marker_writes_only_into_the_process_temp_dir() {
        let inside = std::env::temp_dir().join("freeproxy-marker-test.txt");
        assert!(marker_path_in_temp_dir(&inside));
        if let Some(parent) = std::env::temp_dir().parent() {
            let outside = parent.join("freeproxy-marker-test.txt");
            assert!(!marker_path_in_temp_dir(&outside));
        }
    }

    fn unique_temp_marker_path(label: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        std::env::temp_dir().join(format!(
            "freeproxy-marker-{label}-{}-{nanos}.txt",
            std::process::id()
        ))
    }

    #[test]
    fn marker_writer_creates_and_overwrites_regular_file() {
        let path = unique_temp_marker_path("regular");
        assert!(marker_path_in_temp_dir(&path));
        assert!(write_marker_value(&path, "launcher"));
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "launcher");
        assert!(write_marker_value(&path, "error"));
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "error");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn marker_writer_does_not_truncate_a_hard_link_target() {
        let target = unique_temp_marker_path("hard-target");
        let link = unique_temp_marker_path("hard-link");
        std::fs::write(&target, "original").unwrap();
        std::fs::hard_link(&target, &link).unwrap();
        assert!(write_marker_value(&link, "launcher"));
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "original");
        assert_eq!(std::fs::read_to_string(&link).unwrap(), "launcher");
        let _ = std::fs::remove_file(link);
        let _ = std::fs::remove_file(target);
    }

    #[test]
    fn marker_writer_skips_existing_non_regular_path() {
        let dir_path = unique_temp_marker_path("dir");
        std::fs::create_dir(&dir_path).unwrap();
        assert!(!write_marker_value(&dir_path, "launcher"));
        assert!(dir_path.is_dir());
        let _ = std::fs::remove_dir(&dir_path);

        let target = unique_temp_marker_path("target");
        std::fs::write(&target, "original").unwrap();
        let link = unique_temp_marker_path("link");
        #[cfg(unix)]
        let linked = std::os::unix::fs::symlink(&target, &link).is_ok();
        #[cfg(windows)]
        let linked = std::os::windows::fs::symlink_file(&target, &link).is_ok();
        if linked {
            assert!(!write_marker_value(&link, "launcher"));
            assert_eq!(std::fs::read_to_string(&target).unwrap(), "original");
            let _ = std::fs::remove_file(&link);
        }
        let _ = std::fs::remove_file(&target);
    }

    #[test]
    fn prepare_flag_guards_the_preparing_window() {
        let state = AppState::new(std::env::temp_dir(), None);
        assert!(!state.prepare_in_progress());
        state.set_prepare_in_progress(true);
        assert!(state.prepare_in_progress());
        state.set_prepare_in_progress(false);
        assert!(!state.prepare_in_progress());
    }

    #[test]
    fn lifecycle_guard_serializes_and_releases() {
        let state = AppState::new(std::env::temp_dir(), None);
        let first = state.acquire_lifecycle().expect("first lock");
        assert!(state.acquire_lifecycle().is_none());
        drop(first);
        assert!(state.acquire_lifecycle().is_some());
    }

    #[test]
    fn gateway_origin_cache_roundtrip() {
        let state = AppState::new(std::env::temp_dir(), None);
        assert!(state.gateway_origin().is_none());
        let origin = platform::parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        state.set_gateway_origin(Some(origin.clone()));
        assert_eq!(state.gateway_origin(), Some(origin));
        state.set_gateway_origin(None);
        assert!(state.gateway_origin().is_none());
    }

    #[test]
    fn window_state_allocates_never_reused_labels() {
        let state = AppState::new(std::env::temp_dir(), None);
        let mut flow = state.lock_window_flow();
        assert_eq!(
            flow.current_label,
            if cfg!(windows) { "preparing" } else { "main" }
        );
        assert_eq!(flow.kind, WindowKind::Launcher);
        assert_eq!(flow.next_label(), "main-1");
        assert_eq!(flow.next_remote_label(), "remote-ui-2");
        assert_eq!(flow.next_label(), "main-3");
    }
}
