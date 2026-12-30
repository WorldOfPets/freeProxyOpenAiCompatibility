mod command_names;
mod commands;
mod ctl;
mod envelope;
mod jobs;
mod platform;
mod process;
mod runtime;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use jobs::Jobs;
use runtime::RuntimeInfo;
use tauri::path::BaseDirectory;
use tauri::webview::NewWindowResponse;
use tauri::{AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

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
}

pub struct AppState {
    pub app_home: PathBuf,
    pub runtime_zip: Option<PathBuf>,
    pub jobs: Jobs,
    runtime: Mutex<Option<RuntimeInfo>>,
    lifecycle_busy: Arc<AtomicBool>,
    pub(crate) init_lock: Mutex<()>,
    gateway_origin: Mutex<Option<platform::GatewayOrigin>>,
    home_guard: Mutex<Option<platform::AppHomeGuard>>,
    window_flow: Mutex<WindowState>,
}

pub struct LifecycleGuard {
    flag: Arc<AtomicBool>,
}

impl Drop for LifecycleGuard {
    fn drop(&mut self) {
        self.flag.store(false, Ordering::SeqCst);
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

impl AppState {
    pub fn new(app_home: PathBuf, runtime_zip: Option<PathBuf>) -> Arc<Self> {
        Arc::new(Self {
            app_home,
            runtime_zip,
            jobs: Jobs::new(),
            runtime: Mutex::new(None),
            lifecycle_busy: Arc::new(AtomicBool::new(false)),
            init_lock: Mutex::new(()),
            gateway_origin: Mutex::new(None),
            home_guard: Mutex::new(None),
            window_flow: Mutex::new(WindowState {
                current_label: "main".to_string(),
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

    pub fn runtime(&self) -> Result<RuntimeInfo, String> {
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
        self.lifecycle_busy
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| LifecycleGuard {
                flag: self.lifecycle_busy.clone(),
            })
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

    pub fn lock_window_flow(&self) -> MutexGuard<'_, WindowState> {
        lock(&self.window_flow)
    }

    pub fn current_window_label(&self) -> String {
        lock(&self.window_flow).current_label.clone()
    }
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
    let app_for_nav = app.clone();
    let app_for_new_window = app.clone();
    WebviewWindowBuilder::new(app, label, url)
        .title("FreeProxyAPI")
        .inner_size(1180.0, 780.0)
        .min_inner_size(960.0, 640.0)
        .center()
        .visible(visible)
        .on_navigation(move |url| {
            if platform::navigation_allowed(url, state_for_nav.gateway_origin().as_ref()) {
                return true;
            }
            if let Some(external) = platform::external_browser_url(url) {
                let handle = app_for_nav.clone();
                tauri::async_runtime::spawn(async move {
                    use tauri_plugin_opener::OpenerExt;
                    let _ = handle.opener().open_url(external, None::<&str>);
                });
            }
            false
        })
        .on_new_window(move |url, _features| {
            if let Some(external) = platform::external_browser_url(&url) {
                let handle = app_for_new_window.clone();
                tauri::async_runtime::spawn(async move {
                    use tauri_plugin_opener::OpenerExt;
                    let _ = handle.opener().open_url(external, None::<&str>);
                });
            }
            NewWindowResponse::Deny
        })
        .build()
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
        .setup(|app| {
            let app_home = platform::current_app_home();
            let runtime_zip = app.path().resolve("runtime.zip", BaseDirectory::Resource).ok();
            let state = AppState::new(app_home, runtime_zip);
            #[cfg(windows)]
            {
                let acl_script = app
                    .path()
                    .resolve(platform::ACL_SCRIPT_RESOURCE, BaseDirectory::Resource)
                    .ok();
                match platform::prepare_windows_data_dir(&state.app_home, acl_script.as_deref()) {
                    Ok(guard) => state.hold_home_guard(guard),
                    Err(_) => {
                        app.manage(state.clone());
                        build_window(
                            app.handle(),
                            &state,
                            "main",
                            WebviewUrl::App("data-dir-error.html".into()),
                            true,
                        )?;
                        return Ok(());
                    }
                }
            }
            app.manage(state.clone());
            build_window(
                app.handle(),
                &state,
                "main",
                WebviewUrl::App("index.html".into()),
                true,
            )?;
            Ok(())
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
        assert!(error.contains("missing"));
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
        assert_eq!(flow.current_label, "main");
        assert_eq!(flow.kind, WindowKind::Launcher);
        assert_eq!(flow.next_label(), "main-1");
        assert_eq!(flow.next_label(), "main-2");
    }
}
