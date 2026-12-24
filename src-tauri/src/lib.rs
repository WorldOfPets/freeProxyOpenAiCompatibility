mod command_names;
mod commands;
mod ctl;
mod envelope;
mod jobs;
mod platform;
mod runtime;

use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use jobs::Jobs;
use runtime::RuntimeInfo;
use tauri::path::BaseDirectory;
use tauri::webview::NewWindowResponse;
use tauri::{Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};

pub struct AppState {
    pub app_home: PathBuf,
    pub runtime_zip: Option<PathBuf>,
    pub jobs: Jobs,
    runtime: Mutex<Option<RuntimeInfo>>,
    lifecycle_busy: Arc<AtomicBool>,
    gateway_origin: Mutex<Option<platform::GatewayOrigin>>,
    remote_origins: Mutex<HashSet<String>>,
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
            gateway_origin: Mutex::new(None),
            remote_origins: Mutex::new(HashSet::new()),
        })
    }

    pub fn runtime(&self) -> Result<RuntimeInfo, String> {
        let mut guard = lock(&self.runtime);
        if let Some(info) = guard.as_ref() {
            if info.entrypoint.is_file() {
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

    pub fn set_gateway_origin(&self, origin: Option<platform::GatewayOrigin>) {
        *lock(&self.gateway_origin) = origin;
    }

    pub fn has_remote_origin(&self, origin: &str) -> bool {
        lock(&self.remote_origins).contains(origin)
    }

    pub fn remember_remote_origin(&self, origin: String) {
        lock(&self.remote_origins).insert(origin);
    }
}

/// Tauri application entry point.
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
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
            app.manage(state.clone());

            // One window label ("main") is used for both the local launcher and
            // the remote gateway UI. The static launcher capability is local-only;
            // open_ui registers an exact-origin remote capability before
            // navigating. Same-label navigation keeps the window alive, so the
            // app never exits on launcher <-> /ui switches.
            let state_for_nav = state.clone();
            let app_for_nav = app.handle().clone();
            let app_for_new_window = app.handle().clone();
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("FreeProxyAPI")
                .inner_size(1180.0, 780.0)
                .min_inner_size(960.0, 640.0)
                .center()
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
                .build()?;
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
}
