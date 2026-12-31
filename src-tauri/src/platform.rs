use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
#[cfg(windows)]
use std::time::Duration;

use serde_json::{json, Value};
use tauri::Url;

const APP_DIR_NAME: &str = "FreeProxyAPI";
const WINDOWS_DATA_DIR_NAME: &str = "data";
const POSIX_APP_NAME: &str = "freeproxy";
const HOME_ENV: &str = "FP_HOME";
#[cfg(windows)]
pub const ACL_SCRIPT_RESOURCE: &str = "restrict-acl.ps1";
#[cfg(windows)]
pub const ACL_SCRIPT_TIMEOUT: Duration = Duration::from_secs(120);

/// Startup data-directory failure with a stable, safe code for the error page.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PrepareError {
    code: &'static str,
    message: &'static str,
}

impl PrepareError {
    const fn new(code: &'static str, message: &'static str) -> Self {
        Self { code, message }
    }

    pub fn code(&self) -> &'static str {
        self.code
    }

    #[allow(dead_code)]
    pub fn message(&self) -> &'static str {
        self.message
    }

    /// Fallback for an unexpected panic in the preparation helper; maps onto a
    /// stable existing code so the preparing window is always released.
    #[cfg(windows)]
    pub const fn preparation_panicked() -> Self {
        Self::new(
            "acl_script_wait_failed",
            "cannot wait for the ACL helper script",
        )
    }
}
const DOWNLOAD_STATE_LIMIT: u64 = 64 * 1024;
const DOWNLOAD_STATES: &[&str] = &[
    "idle",
    "downloading",
    "verifying",
    "installing",
    "done",
    "failed",
    "cancelled",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GatewayOrigin {
    pub origin: String,
    pub port: u16,
}

fn env_trimmed(get: &dyn Fn(&str) -> Option<String>, name: &str) -> Option<String> {
    get(name)
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

fn expand_tilde(value: &str, get: &dyn Fn(&str) -> Option<String>, windows: bool) -> PathBuf {
    let home = || {
        if windows {
            env_trimmed(get, "USERPROFILE").or_else(|| env_trimmed(get, "HOME"))
        } else {
            env_trimmed(get, "HOME").or_else(|| env_trimmed(get, "USERPROFILE"))
        }
        .unwrap_or_else(|| ".".to_string())
    };
    if value == "~" {
        return PathBuf::from(home());
    }
    if let Some(rest) = value.strip_prefix("~/").or_else(|| value.strip_prefix("~\\")) {
        return PathBuf::from(home()).join(rest);
    }
    PathBuf::from(value)
}

/// Resolve the desktop launcher ``FP_HOME``. On Windows the launcher overrides
/// ``FP_HOME`` to ``%LOCALAPPDATA%\FreeProxyAPI\data``; the Python/portable
/// default in ``freeproxy.paths.app_home`` stays ``%LOCALAPPDATA%\FreeProxyAPI``.
/// POSIX mirrors ``freeproxy.paths.app_home``.
pub fn app_home_from(get: &dyn Fn(&str) -> Option<String>, windows: bool) -> PathBuf {
    if let Some(explicit) = env_trimmed(get, HOME_ENV) {
        return expand_tilde(&explicit, get, windows);
    }
    if windows {
        windows_local_app_data(get, windows)
            .join(APP_DIR_NAME)
            .join(WINDOWS_DATA_DIR_NAME)
    } else {
        let root = match env_trimmed(get, "XDG_DATA_HOME") {
            Some(data) => expand_tilde(&data, get, windows),
            None => {
                let home = env_trimmed(get, "HOME").unwrap_or_else(|| ".".to_string());
                expand_tilde(&home, get, windows)
                    .join(".local")
                    .join("share")
            }
        };
        root.join(POSIX_APP_NAME)
    }
}

fn windows_local_app_data(get: &dyn Fn(&str) -> Option<String>, windows: bool) -> PathBuf {
    match env_trimmed(get, "LOCALAPPDATA") {
        Some(local) => expand_tilde(&local, get, windows),
        None => {
            let home = env_trimmed(get, "USERPROFILE").unwrap_or_else(|| ".".to_string());
            expand_tilde(&home, get, windows)
                .join("AppData")
                .join("Local")
        }
    }
}

/// Match Python's ``auth.fslinks.is_link_like``: symlinks and junctions only.
pub(crate) fn is_link_like(path: &Path) -> bool {
    let Ok(metadata) = fs::symlink_metadata(path) else {
        return false;
    };
    if metadata.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        // Junctions/mount points are reparse points that `read_link` resolves;
        // cloud placeholders do not expose a link target.
        return fs::read_link(path).is_ok();
    }
    #[cfg(not(windows))]
    {
        false
    }
}

fn lexical_absolute(path: &Path) -> Option<PathBuf> {
    use std::path::Component;
    let joined = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir().ok()?.join(path)
    };
    let mut normalized = PathBuf::new();
    for component in joined.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                normalized.pop();
            }
            other => normalized.push(other.as_os_str()),
        }
    }
    if normalized.as_os_str().is_empty() {
        Some(PathBuf::from("."))
    } else {
        Some(normalized)
    }
}

fn user_home() -> Option<PathBuf> {
    let get = |name: &str| std::env::var(name).ok();
    let value = if cfg!(windows) {
        env_trimmed(&get, "USERPROFILE").or_else(|| env_trimmed(&get, "HOME"))
    } else {
        env_trimmed(&get, "HOME").or_else(|| env_trimmed(&get, "USERPROFILE"))
    };
    value.map(PathBuf::from)
}

#[cfg(windows)]
fn path_key(path: &Path) -> Vec<String> {
    path.components()
        .map(|component| component.as_os_str().to_string_lossy().to_lowercase())
        .collect()
}

fn path_is_below(target: &Path, boundary: &Path) -> bool {
    #[cfg(windows)]
    {
        let target_key = path_key(target);
        let boundary_key = path_key(boundary);
        boundary_key.len() <= target_key.len()
            && target_key[..boundary_key.len()] == boundary_key[..]
    }
    #[cfg(not(windows))]
    {
        target.starts_with(boundary)
    }
}

fn same_path(left: &Path, right: &Path) -> bool {
    #[cfg(windows)]
    {
        path_key(left) == path_key(right)
    }
    #[cfg(not(windows))]
    {
        left == right
    }
}

fn walk_link_like_with(
    path: &Path,
    stop: Option<&Path>,
    is_link: &dyn Fn(&Path) -> bool,
) -> Option<PathBuf> {
    let mut current = lexical_absolute(path)?;
    loop {
        if stop.is_some_and(|stop| same_path(&current, stop)) {
            break;
        }
        if is_link(&current) {
            return Some(current);
        }
        let parent = current.parent()?;
        if parent == current {
            break;
        }
        current = parent.to_path_buf();
    }
    None
}

fn walk_link_like(path: &Path, stop: Option<&Path>) -> Option<PathBuf> {
    walk_link_like_with(path, stop, &is_link_like)
}

fn deepest_boundary(target: &Path, candidates: &[PathBuf]) -> Option<PathBuf> {
    let mut stop: Option<PathBuf> = None;
    for candidate in candidates {
        let Some(root) = lexical_absolute(candidate) else {
            continue;
        };
        if path_is_below(target, &root) {
            let deeper = stop
                .as_ref()
                .map(|current| root.components().count() > current.components().count())
                .unwrap_or(true);
            if deeper {
                stop = Some(root);
            }
        }
    }
    stop
}

/// Return the first link-like component strictly below the deepest trusted
/// boundary (cwd, app home, user home or temp dir), mirroring Python
/// ``state.first_link_like_ancestor``.
pub(crate) fn first_link_like_ancestor(path: &Path) -> Option<PathBuf> {
    let target = lexical_absolute(path)?;
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd);
    }
    candidates.push(current_app_home());
    if let Some(home) = user_home() {
        candidates.push(home);
    }
    candidates.push(std::env::temp_dir());
    let stop = deepest_boundary(&target, &candidates);
    walk_link_like(&target, stop.as_deref())
}

/// Check link-like components from *path* up to but excluding *boundary*.
pub(crate) fn first_link_like_below(path: &Path, boundary: &Path) -> Option<PathBuf> {
    let target = lexical_absolute(path)?;
    let Some(boundary) = lexical_absolute(boundary) else {
        return first_link_like_ancestor(path);
    };
    if !path_is_below(&target, &boundary) {
        return first_link_like_ancestor(path);
    }
    walk_link_like(&target, Some(&boundary))
}

/// Return the first link-like component of *path* down to but excluding
/// *boundary*. A path equal to or outside *boundary* is checked only itself.
fn first_link_like_below_boundary_with(
    path: &Path,
    boundary: &Path,
    is_link: &dyn Fn(&Path) -> bool,
) -> Option<PathBuf> {
    let target = lexical_absolute(path)?;
    let boundary = lexical_absolute(boundary)?;
    if !same_path(&target, &boundary) && path_is_below(&target, &boundary) {
        return walk_link_like_with(&target, Some(&boundary), is_link);
    }
    is_link(&target).then_some(target)
}

pub fn current_app_home() -> PathBuf {
    app_home_from(&|name| std::env::var(name).ok(), cfg!(windows))
}

fn powershell_program(get: &dyn Fn(&str) -> Option<String>) -> Result<PathBuf, PrepareError> {
    let root = env_trimmed(get, "SystemRoot").ok_or_else(|| {
        PrepareError::new(
            "powershell_missing",
            "SystemRoot is not set; cannot locate Windows PowerShell",
        )
    })?;
    Ok(PathBuf::from(root)
        .join("System32")
        .join("WindowsPowerShell")
        .join("v1.0")
        .join("powershell.exe"))
}

/// Deepest trusted user directory above *app_home* on Windows.
fn windows_acl_boundary(
    get: &dyn Fn(&str) -> Option<String>,
    app_home: &Path,
) -> Option<PathBuf> {
    let mut candidates = vec![windows_local_app_data(get, true)];
    if let Some(home) = env_trimmed(get, "USERPROFILE") {
        candidates.push(expand_tilde(&home, get, true));
    }
    if let Some(temp) = env_trimmed(get, "TEMP").or_else(|| env_trimmed(get, "TMP")) {
        candidates.push(expand_tilde(&temp, get, true));
    }
    let target = lexical_absolute(app_home)?;
    let mut boundary: Option<PathBuf> = None;
    for candidate in candidates {
        let Some(root) = lexical_absolute(&candidate) else {
            continue;
        };
        if !same_path(&target, &root) && path_is_below(&target, &root) {
            let deeper = boundary
                .as_ref()
                .map(|current| root.components().count() > current.components().count())
                .unwrap_or(true);
            if deeper {
                boundary = Some(root);
            }
        }
    }
    boundary
}

/// Reject a link-like data directory or ancestor strictly below *boundary*.
/// With no trusted boundary, walk every ancestor up to the volume/share root.
#[cfg(windows)]
fn validate_no_link_like_below(app_home: &Path, boundary: Option<&Path>) -> Result<(), PrepareError> {
    let found = match boundary {
        Some(boundary) => first_link_like_below_boundary_with(app_home, boundary, &is_link_like),
        None => walk_link_like(app_home, None),
    };
    match found {
        Some(_) => Err(PrepareError::new(
            "data_dir_link",
            "the data directory path contains a link or junction",
        )),
        None => Ok(()),
    }
}

/// Build the PowerShell invocation that restricts the Windows data directory ACL.
fn restrict_acl_command_from(
    program: &Path,
    script: &Path,
    data_dir: &Path,
) -> std::process::Command {
    let mut command = std::process::Command::new(program);
    command
        .arg("-NoProfile")
        .arg("-NonInteractive")
        .arg("-ExecutionPolicy")
        .arg("Bypass")
        .arg("-File")
        .arg(script)
        .arg("-Path")
        .arg(data_dir);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    command
}

pub fn restrict_acl_command(
    script: &Path,
    data_dir: &Path,
) -> Result<std::process::Command, PrepareError> {
    let program = powershell_program(&|name| std::env::var(name).ok())?;
    Ok(restrict_acl_command_from(&program, script, data_dir))
}

#[cfg(windows)]
const FILE_SHARE_READ: u32 = 0x1;
#[cfg(windows)]
const FILE_SHARE_WRITE: u32 = 0x2;
#[cfg(windows)]
const FILE_SHARE_DELETE: u32 = 0x4;
#[cfg(windows)]
const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;
#[cfg(windows)]
const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
#[cfg(windows)]
const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x10;
#[cfg(windows)]
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;

#[cfg(windows)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct DirIdentity {
    volume_serial_number: u32,
    file_index: u64,
}

/// Handle pinning the application data directory for the process lifetime.
/// On Windows it keeps the directory open without delete sharing, so the ACL
/// helper cannot swap the directory underneath the running application.
#[derive(Debug)]
pub struct AppHomeGuard {
    // Holding the handle pins the directory; the identity records what was verified.
    #[cfg(windows)]
    #[allow(dead_code)]
    handle: fs::File,
    #[cfg(windows)]
    #[allow(dead_code)]
    identity: DirIdentity,
}

#[cfg(windows)]
fn open_directory_handle(path: &Path, share_delete: bool) -> Result<fs::File, PrepareError> {
    use std::os::windows::fs::OpenOptionsExt;
    let share_mode = if share_delete {
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    } else {
        FILE_SHARE_READ | FILE_SHARE_WRITE
    };
    fs::OpenOptions::new()
        .read(true)
        .share_mode(share_mode)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|_| {
            PrepareError::new(
                "data_dir_open_failed",
                "cannot open the application data directory",
            )
        })
}

#[cfg(windows)]
#[repr(C)]
#[derive(Default)]
struct ByHandleFileInformation {
    file_attributes: u32,
    creation_time: [u32; 2],
    last_access_time: [u32; 2],
    last_write_time: [u32; 2],
    volume_serial_number: u32,
    file_size_high: u32,
    file_size_low: u32,
    number_of_links: u32,
    file_index_high: u32,
    file_index_low: u32,
}

#[cfg(windows)]
#[link(name = "kernel32")]
extern "system" {
    fn GetFileInformationByHandle(
        file: *mut std::ffi::c_void,
        information: *mut ByHandleFileInformation,
    ) -> i32;
}

#[cfg(windows)]
fn verify_directory_handle(
    handle: &fs::File,
    expected: Option<DirIdentity>,
) -> Result<DirIdentity, PrepareError> {
    use std::os::windows::fs::MetadataExt;
    use std::os::windows::io::AsRawHandle;
    let metadata = handle.metadata().map_err(|_| {
        PrepareError::new(
            "data_dir_verify_failed",
            "cannot inspect the application data directory",
        )
    })?;
    let attributes = metadata.file_attributes();
    if attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(PrepareError::new(
            "data_dir_link",
            "the application data directory is a link or junction",
        ));
    }
    if attributes & FILE_ATTRIBUTE_DIRECTORY == 0 {
        return Err(PrepareError::new(
            "data_dir_not_directory",
            "the application data directory is not a directory",
        ));
    }
    let mut info = ByHandleFileInformation::default();
    // SAFETY: `info` is a valid, writable BY_HANDLE_FILE_INFORMATION buffer
    // and `handle` stays open for the duration of the call.
    let ok = unsafe { GetFileInformationByHandle(handle.as_raw_handle(), &mut info) };
    if ok == 0 {
        return Err(PrepareError::new(
            "data_dir_verify_failed",
            "cannot read the application data directory identity",
        ));
    }
    let identity = DirIdentity {
        volume_serial_number: info.volume_serial_number,
        file_index: (u64::from(info.file_index_high) << 32) | u64::from(info.file_index_low),
    };
    if expected.is_some_and(|expected| expected != identity) {
        return Err(PrepareError::new(
            "data_dir_changed",
            "the application data directory changed during ACL setup",
        ));
    }
    Ok(identity)
}

/// Pin an already-created test directory without invoking PowerShell.
#[cfg(all(windows, test))]
pub(crate) fn pin_home_for_test(path: &Path) -> AppHomeGuard {
    let handle = open_directory_handle(path, false).expect("open test data directory");
    let identity = verify_directory_handle(&handle, None).expect("verify test data directory");
    AppHomeGuard { handle, identity }
}

/// Create the Windows data directory and lock its ACL before runtime extraction.
#[cfg(windows)]
pub fn prepare_windows_data_dir(
    app_home: &Path,
    acl_script: Option<&Path>,
) -> Result<AppHomeGuard, PrepareError> {
    let boundary = windows_acl_boundary(&|name| std::env::var(name).ok(), app_home);
    prepare_windows_data_dir_with_boundary(app_home, acl_script, boundary.as_deref())
}

#[cfg(windows)]
fn prepare_windows_data_dir_with_boundary(
    app_home: &Path,
    acl_script: Option<&Path>,
    boundary: Option<&Path>,
) -> Result<AppHomeGuard, PrepareError> {
    prepare_windows_data_dir_bounded(app_home, acl_script, boundary, ACL_SCRIPT_TIMEOUT)
}

#[cfg(windows)]
fn prepare_windows_data_dir_bounded(
    app_home: &Path,
    acl_script: Option<&Path>,
    boundary: Option<&Path>,
    timeout: Duration,
) -> Result<AppHomeGuard, PrepareError> {
    use crate::process::{wait_child_bounded, BoundedOutcome, KillMode, MAX_OUTPUT_BYTES};

    let script = acl_script.ok_or_else(|| {
        PrepareError::new("acl_script_missing", "the ACL helper script is missing")
    })?;
    if !script.is_file() {
        return Err(PrepareError::new(
            "acl_script_missing",
            "the ACL helper script is missing",
        ));
    }
    validate_no_link_like_below(app_home, boundary)?;
    fs::create_dir_all(app_home).map_err(|_| {
        PrepareError::new(
            "data_dir_create_failed",
            "cannot create the application data directory",
        )
    })?;
    let handle = open_directory_handle(app_home, false)?;
    let identity = verify_directory_handle(&handle, None)?;
    let mut child = restrict_acl_command(script, app_home)?
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .map_err(|_| {
            PrepareError::new(
                "acl_script_spawn_failed",
                "cannot run the ACL helper script",
            )
        })?;
    match wait_child_bounded(
        &mut child,
        Some(timeout),
        MAX_OUTPUT_BYTES,
        None,
        KillMode::Tree,
    ) {
        BoundedOutcome::Completed(output) if output.success => {}
        BoundedOutcome::Completed(_) | BoundedOutcome::OutputLimitExceeded => {
            return Err(PrepareError::new(
                "acl_script_failed",
                "the ACL helper script failed",
            ));
        }
        BoundedOutcome::TimedOut => {
            return Err(PrepareError::new(
                "acl_script_timeout",
                "the ACL helper script timed out",
            ));
        }
        BoundedOutcome::SpawnFailed => {
            return Err(PrepareError::new(
                "acl_script_spawn_failed",
                "cannot run the ACL helper script",
            ));
        }
        BoundedOutcome::WaitFailed => {
            return Err(PrepareError::new(
                "acl_script_wait_failed",
                "cannot wait for the ACL helper script",
            ));
        }
    }
    let reopened = open_directory_handle(app_home, true)?;
    verify_directory_handle(&reopened, Some(identity))?;
    Ok(AppHomeGuard { handle, identity })
}

/// Parse the loopback gateway origin and port from ``data.gateway.url``.
pub fn parse_gateway_origin(raw: &str) -> Option<GatewayOrigin> {
    let url = Url::parse(raw.trim()).ok()?;
    if !matches!(url.scheme(), "http" | "https") {
        return None;
    }
    let host = url.host_str()?.trim_end_matches('.');
    let host_unbracketed = host.trim_start_matches('[').trim_end_matches(']');
    let loopback = host_unbracketed.eq_ignore_ascii_case("localhost")
        || host_unbracketed
            .parse::<std::net::IpAddr>()
            .map(|address| address.is_loopback())
            .unwrap_or(false);
    if !loopback {
        return None;
    }
    let port = url.port_or_known_default()?;
    let origin = url.origin().ascii_serialization();
    Some(GatewayOrigin { origin, port })
}

pub fn open_ui_url(origin: &str, screen: Option<&str>) -> Result<String, ()> {
    let path = match screen.unwrap_or("home") {
        "home" => "/ui",
        "chat" | "playground" => "/ui/playground",
        "opencode" => "/ui/opencode",
        "settings" => "/ui/settings",
        _ => return Err(()),
    };
    Ok(format!("{origin}{path}"))
}

fn is_local_app_url(url: &Url) -> bool {
    // Matches Tauri's own `protocol::origin(_, use_https_scheme=false)`:
    // Windows serves bundled assets over http://tauri.localhost, POSIX over
    // tauri://localhost. The https variant is not configured for this app.
    if cfg!(windows) {
        url.scheme() == "http"
            && url
                .host_str()
                .map(|host| host.eq_ignore_ascii_case("tauri.localhost"))
                .unwrap_or(false)
    } else {
        url.scheme() == "tauri" && url.host_str() == Some("localhost")
    }
}

/// Allow only the bundled launcher origin and the exact gateway origin's /ui.
pub fn navigation_allowed(url: &Url, gateway: Option<&GatewayOrigin>) -> bool {
    if is_local_app_url(url) {
        return true;
    }
    let Some(gateway) = gateway else {
        return false;
    };
    if url.origin().ascii_serialization() != gateway.origin {
        return false;
    }
    let path = url.path();
    path == "/ui" || path.starts_with("/ui/")
}

/// Return an http(s) URL that should be opened in the system browser.
pub fn external_browser_url(url: &Url) -> Option<String> {
    if !matches!(url.scheme(), "http" | "https") {
        return None;
    }
    let host = url.host_str()?.to_ascii_lowercase();
    if matches!(host.as_str(), "ipc.localhost" | "tauri.localhost" | "asset.localhost") {
        return None;
    }
    Some(url.as_str().to_string())
}

pub fn launcher_url() -> Url {
    let raw = if cfg!(windows) {
        "http://tauri.localhost/index.html"
    } else {
        "tauri://localhost/index.html"
    };
    Url::parse(raw).expect("static launcher URL")
}

/// Classify a bundled app page URL for the CI readiness marker.
pub fn page_marker_value(url: &Url) -> &'static str {
    match url.path() {
        "/" | "/index.html" => "launcher",
        "/data-dir-error.html" => "error",
        "/preparing.html" => "preparing",
        _ => "other",
    }
}

/// Only terminal page markers may overwrite the CI readiness marker file so a
/// late `preparing` or foreign page load cannot replace `launcher`/`error`.
pub fn page_marker_writable(value: &str) -> bool {
    matches!(value, "launcher" | "error")
}

fn optional_bytes(map: &serde_json::Map<String, Value>, key: &str) -> Result<Value, ()> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(Value::Null),
        Some(Value::Number(number)) => match number.as_u64() {
            Some(value) => Ok(json!(value)),
            None => Err(()),
        },
        _ => Err(()),
    }
}

/// Parse ``state/download.json`` bytes; missing or invalid data is idle.
pub fn download_progress_value(raw: Option<&[u8]>) -> Value {
    let idle = json!({
        "kind": null,
        "state": "idle",
        "downloaded_bytes": null,
        "total_bytes": null,
    });
    let Some(raw) = raw else {
        return idle;
    };
    let Ok(Value::Object(map)) = serde_json::from_slice::<Value>(raw) else {
        return idle;
    };
    let kind = match map.get("kind") {
        None | Some(Value::Null) => Value::Null,
        Some(Value::String(value)) => Value::String(value.clone()),
        _ => return idle,
    };
    let state = match map.get("state").and_then(Value::as_str) {
        Some(value) if DOWNLOAD_STATES.contains(&value) => value,
        _ => return idle,
    };
    let Ok(downloaded_bytes) = optional_bytes(&map, "downloaded_bytes") else {
        return idle;
    };
    let Ok(total_bytes) = optional_bytes(&map, "total_bytes") else {
        return idle;
    };
    json!({
        "kind": kind,
        "state": state,
        "downloaded_bytes": downloaded_bytes,
        "total_bytes": total_bytes,
    })
}

pub fn read_download_progress(app_home: &Path) -> Value {
    let path = app_home.join("state").join("download.json");
    let raw = read_regular_limited(&path, DOWNLOAD_STATE_LIMIT);
    download_progress_value(raw.as_deref())
}

fn read_regular_limited(path: &Path, limit: u64) -> Option<Vec<u8>> {
    let metadata = fs::symlink_metadata(path).ok()?;
    if is_link_like(path) || !metadata.file_type().is_file() || metadata.len() > limit {
        return None;
    }
    let mut options = fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW);
    }
    let file = options.open(path).ok()?;
    let opened = file.metadata().ok()?;
    if !opened.is_file() || opened.len() > limit {
        return None;
    }
    let mut data = Vec::new();
    file.take(limit + 1).read_to_end(&mut data).ok()?;
    if data.len() as u64 > limit {
        return None;
    }
    Some(data)
}

/// Strip the Windows verbatim prefix added by ``std::fs::canonicalize``.
pub fn strip_verbatim_prefix(value: &str) -> String {
    if let Some(rest) = value.strip_prefix(r"\\?\UNC\") {
        return format!(r"\\{rest}");
    }
    if let Some(rest) = value.strip_prefix(r"\\?\") {
        return rest.to_string();
    }
    value.to_string()
}

pub fn normalize_canonical_path(path: PathBuf) -> PathBuf {
    let text = path.to_string_lossy();
    PathBuf::from(strip_verbatim_prefix(&text))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env_map(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(key, value)| (key.to_string(), value.to_string()))
            .collect()
    }

    fn home_from(map: &HashMap<String, String>, windows: bool) -> PathBuf {
        app_home_from(&|name| map.get(name).cloned(), windows)
    }

    #[test]
    fn windows_desktop_app_home_uses_data_subdirectory_under_localappdata() {
        let map = env_map(&[("LOCALAPPDATA", r"C:\Users\me\AppData\Local")]);
        assert_eq!(
            home_from(&map, true),
            PathBuf::from(r"C:\Users\me\AppData\Local")
                .join("FreeProxyAPI")
                .join("data")
        );
        let fallback = env_map(&[("USERPROFILE", r"C:\Users\me")]);
        assert_eq!(
            home_from(&fallback, true),
            PathBuf::from(r"C:\Users\me")
                .join("AppData")
                .join("Local")
                .join("FreeProxyAPI")
                .join("data")
        );
        // The fallback uses USERPROFILE like Python Path.home(), never HOME.
        let home_ignored = env_map(&[("USERPROFILE", r"C:\Users\me"), ("HOME", r"C:\other")]);
        assert_eq!(
            home_from(&home_ignored, true),
            PathBuf::from(r"C:\Users\me")
                .join("AppData")
                .join("Local")
                .join("FreeProxyAPI")
                .join("data")
        );
        let explicit_tilde = env_map(&[("FP_HOME", r"~\data"), ("USERPROFILE", r"C:\Users\me")]);
        assert_eq!(home_from(&explicit_tilde, true), PathBuf::from(r"C:\Users\me").join("data"));
    }

    #[test]
    fn powershell_program_requires_system_root() {
        let expected = PathBuf::from("sysroot")
            .join("System32")
            .join("WindowsPowerShell")
            .join("v1.0")
            .join("powershell.exe");
        let map = env_map(&[("SystemRoot", "sysroot")]);
        assert_eq!(
            powershell_program(&|name| map.get(name).cloned()),
            Ok(expected)
        );
        let blank = env_map(&[("SystemRoot", "  ")]);
        let blank_error = powershell_program(&|name| blank.get(name).cloned()).unwrap_err();
        assert_eq!(blank_error.code(), "powershell_missing");
        let missing = env_map(&[]);
        let missing_error = powershell_program(&|name| missing.get(name).cloned()).unwrap_err();
        assert_eq!(missing_error.code(), "powershell_missing");
    }

    #[test]
    fn restrict_acl_command_uses_expected_powershell_argv() {
        let program = Path::new(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe");
        let script = Path::new(r"C:\Apps\FreeProxyAPI\restrict-acl.ps1");
        let data = Path::new(r"C:\Users\me\AppData\Local\FreeProxyAPI\data");
        let command = restrict_acl_command_from(program, script, data);
        assert_eq!(PathBuf::from(command.get_program()), program.to_path_buf());
        let args: Vec<String> = command
            .get_args()
            .map(|arg| arg.to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            args,
            vec![
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                r"C:\Apps\FreeProxyAPI\restrict-acl.ps1",
                "-Path",
                r"C:\Users\me\AppData\Local\FreeProxyAPI\data",
            ]
        );
    }

    #[cfg(windows)]
    #[test]
    fn boundary_containment_is_case_insensitive_on_windows() {
        let boundary = Path::new(r"C:\Users\Me\AppData\Local");
        let target = Path::new(r"c:\users\me\appdata\local\FreeProxyAPI\data");
        assert!(path_is_below(target, boundary));
        assert!(same_path(
            Path::new(r"C:\Users\Me"),
            Path::new(r"c:\users\me")
        ));
        let found = first_link_like_below_boundary_with(target, boundary, &|path| {
            path.to_string_lossy()
                .eq_ignore_ascii_case(r"c:\users\me\appdata\local\FreeProxyAPI")
        });
        assert!(found.is_some());
        let target = lexical_absolute(target).unwrap();
        let candidates = vec![
            PathBuf::from(r"C:\Users\Me\AppData\Local"),
            PathBuf::from(r"C:\Users\Me"),
        ];
        assert_eq!(
            deepest_boundary(&target, &candidates),
            Some(lexical_absolute(Path::new(r"C:\Users\Me\AppData\Local")).unwrap())
        );
    }

    #[test]
    fn link_like_predicate_checks_path_and_ancestors_below_boundary() {
        let boundary = lexical_absolute(Path::new("trusted")).unwrap();
        let parent = boundary.join("FreeProxyAPI");
        let data = parent.join("data");
        let data_abs = lexical_absolute(&data).unwrap();
        let link = lexical_absolute(&parent).unwrap();
        assert_eq!(
            first_link_like_below_boundary_with(&data, &boundary, &|path| path == link.as_path()),
            Some(link)
        );
        assert!(first_link_like_below_boundary_with(&data, &boundary, &|path| {
            path == boundary.as_path()
        })
        .is_none());
        assert_eq!(
            first_link_like_below_boundary_with(&data, &data, &|path| path == data_abs.as_path()),
            Some(data_abs.clone())
        );
        let outside = boundary.parent().unwrap().join("elsewhere").join("data");
        let outside_parent = outside.parent().unwrap();
        assert!(first_link_like_below_boundary_with(&outside, &boundary, &|path| {
            path == outside_parent
        })
        .is_none());
        let outside_abs = lexical_absolute(&outside).unwrap();
        assert_eq!(
            first_link_like_below_boundary_with(&outside, &boundary, &|path| {
                path == outside_abs.as_path()
            }),
            Some(outside_abs)
        );
    }

    #[test]
    fn windows_acl_boundary_picks_deepest_trusted_directory() {
        let base = lexical_absolute(Path::new("home")).unwrap();
        let local = base.join("AppData").join("Local");
        let temp = local.join("Temp");
        let target = local.join("FreeProxyAPI").join("data");
        let local_text = local.to_string_lossy().into_owned();
        let base_text = base.to_string_lossy().into_owned();
        let temp_text = temp.to_string_lossy().into_owned();
        let get = |name: &str| match name {
            "LOCALAPPDATA" => Some(local_text.clone()),
            "USERPROFILE" => Some(base_text.clone()),
            "TEMP" => Some(temp_text.clone()),
            _ => None,
        };
        assert_eq!(windows_acl_boundary(&get, &target), Some(local));
    }

    #[cfg(windows)]
    #[test]
    fn prepare_windows_data_dir_rejects_junction_ancestor() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-junction-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let boundary = dir.join("boundary");
        let outside = dir.join("outside");
        fs::create_dir_all(&boundary).unwrap();
        fs::create_dir_all(&outside).unwrap();
        let parent = boundary.join("FreeProxyAPI");
        let status = std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&parent)
            .arg(&outside)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(status.success(), "create directory junction");
        let home = parent.join("data");
        let script = dir.join("restrict-acl.ps1");
        fs::write(&script, "exit 0\n").unwrap();
        let error = prepare_windows_data_dir_with_boundary(&home, Some(&script), Some(&boundary))
            .expect_err("junction ancestor must fail closed");
        assert_eq!(error.code(), "data_dir_link");
        assert!(
            error.message().contains("link") || error.message().contains("junction"),
            "{error:?}"
        );
        assert!(!home.exists());
        assert!(!outside.join("data").exists());
        let _ = std::process::Command::new("cmd")
            .args(["/C", "rmdir"])
            .arg(&parent)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn prepare_windows_data_dir_rejects_junction_ancestor_without_trusted_boundary() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-junction-untrusted-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let shared = dir.join("shared");
        let outside = dir.join("outside");
        fs::create_dir_all(&shared).unwrap();
        fs::create_dir_all(&outside).unwrap();
        let parent = shared.join("fp");
        let status = std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&parent)
            .arg(&outside)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(status.success(), "create directory junction");
        let home = parent.join("data");
        let script = dir.join("restrict-acl.ps1");
        fs::write(&script, "exit 0\n").unwrap();
        let error = prepare_windows_data_dir_with_boundary(&home, Some(&script), None)
            .expect_err("junction ancestor outside trusted boundary must fail closed");
        assert_eq!(error.code(), "data_dir_link");
        assert!(
            error.message().contains("link") || error.message().contains("junction"),
            "{error:?}"
        );
        assert!(!home.exists());
        assert!(!outside.join("data").exists());
        let _ = std::process::Command::new("cmd")
            .args(["/C", "rmdir"])
            .arg(&parent)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn prepare_windows_data_dir_fails_closed_when_acl_script_missing_or_failing() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let home = dir.join("data");
        let error = prepare_windows_data_dir(&home, None).unwrap_err();
        assert_eq!(error.code(), "acl_script_missing");
        assert!(error.message().contains("ACL"));
        assert!(!home.exists());

        let failing = dir.join("restrict-acl.ps1");
        fs::create_dir_all(&dir).unwrap();
        fs::write(&failing, "exit 7\n").unwrap();
        let error = prepare_windows_data_dir(&home, Some(&failing)).unwrap_err();
        assert_eq!(error.code(), "acl_script_failed");
        assert!(error.message().contains("ACL"));
        assert!(home.is_dir());

        fs::write(&failing, "exit 0\n").unwrap();
        let guard = prepare_windows_data_dir(&home, Some(&failing)).expect("ACL helper succeeds");
        drop(guard);
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn prepare_windows_data_dir_guard_blocks_rename_until_dropped() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-guard-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let boundary = dir.join("boundary");
        let home = boundary.join("data");
        fs::create_dir_all(&boundary).unwrap();
        let script = dir.join("restrict-acl.ps1");
        fs::write(&script, "exit 0\n").unwrap();
        let guard = prepare_windows_data_dir_with_boundary(&home, Some(&script), Some(&boundary))
            .expect("prepare data directory");
        let moved = boundary.join("moved");
        assert!(
            fs::rename(&home, &moved).is_err(),
            "guard must block renaming app_home"
        );
        drop(guard);
        assert!(
            fs::rename(&home, &moved).is_ok(),
            "rename succeeds after guard drop"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn directory_identity_check_rejects_a_different_directory() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-identity-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let first_dir = dir.join("first");
        let second_dir = dir.join("second");
        fs::create_dir_all(&first_dir).unwrap();
        fs::create_dir_all(&second_dir).unwrap();
        let first = open_directory_handle(&first_dir, false).unwrap();
        let identity = verify_directory_handle(&first, None).unwrap();
        let second = open_directory_handle(&second_dir, false).unwrap();
        let error = verify_directory_handle(&second, Some(identity))
            .expect_err("different directory must not match the recorded identity");
        assert_eq!(error.code(), "data_dir_changed");
        assert!(
            error.message().contains("changed during ACL setup"),
            "{error:?}"
        );
        drop(first);
        drop(second);
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn prepare_windows_data_dir_times_out_on_hanging_acl_script() {
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-acl-timeout-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let boundary = dir.join("boundary");
        let home = boundary.join("data");
        fs::create_dir_all(&boundary).unwrap();
        let script = dir.join("restrict-acl.ps1");
        fs::write(&script, "Start-Sleep -Seconds 60\n").unwrap();
        let started = std::time::Instant::now();
        let error =
            prepare_windows_data_dir_bounded(&home, Some(&script), Some(&boundary), Duration::from_secs(2))
                .expect_err("hanging ACL helper must time out");
        assert_eq!(error.code(), "acl_script_timeout");
        assert_eq!(error.message(), "the ACL helper script timed out");
        assert!(
            started.elapsed() < Duration::from_secs(15),
            "bounded ACL wait took {:?}",
            started.elapsed()
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn acl_script_timeout_is_two_minutes() {
        assert_eq!(ACL_SCRIPT_TIMEOUT, Duration::from_secs(120));
    }

    #[test]
    fn page_marker_value_maps_bundled_pages() {
        for (raw, expected) in [
            ("http://tauri.localhost/", "launcher"),
            ("http://tauri.localhost/index.html", "launcher"),
            ("tauri://localhost/", "launcher"),
            ("tauri://localhost/index.html", "launcher"),
            (
                "http://tauri.localhost/data-dir-error.html#data_dir_link",
                "error",
            ),
            ("tauri://localhost/preparing.html", "preparing"),
            ("http://tauri.localhost/other.html", "other"),
            ("http://127.0.0.1:8080/ui", "other"),
        ] {
            let url = Url::parse(raw).unwrap();
            assert_eq!(page_marker_value(&url), expected, "{raw}");
        }
    }

    #[test]
    fn page_marker_only_records_terminal_pages() {
        assert!(page_marker_writable("launcher"));
        assert!(page_marker_writable("error"));
        for value in ["preparing", "other", "", "Launcher"] {
            assert!(!page_marker_writable(value), "{value:?}");
        }
    }

    #[test]
    fn app_home_matches_python_posix_defaults() {
        let xdg = env_map(&[("XDG_DATA_HOME", "/data/xdg")]);
        assert_eq!(home_from(&xdg, false), PathBuf::from("/data/xdg/freeproxy"));
        let home = env_map(&[("HOME", "/home/me")]);
        assert_eq!(
            home_from(&home, false),
            PathBuf::from("/home/me/.local/share/freeproxy")
        );
    }

    #[test]
    fn explicit_fp_home_wins_on_every_platform() {
        let map = env_map(&[
            ("FP_HOME", "/custom/home"),
            ("LOCALAPPDATA", r"C:\Local"),
            ("XDG_DATA_HOME", "/xdg"),
        ]);
        assert_eq!(home_from(&map, true), PathBuf::from("/custom/home"));
        assert_eq!(home_from(&map, false), PathBuf::from("/custom/home"));
    }

    #[test]
    fn parses_loopback_gateway_origin_and_port() {
        let parsed = parse_gateway_origin("http://127.0.0.1:8080/v1").expect("loopback origin");
        assert_eq!(parsed.origin, "http://127.0.0.1:8080");
        assert_eq!(parsed.port, 8080);

        let localhost = parse_gateway_origin("http://localhost:9090/").expect("localhost origin");
        assert_eq!(localhost.origin, "http://localhost:9090");
        assert_eq!(localhost.port, 9090);

        let ipv6 = parse_gateway_origin("http://[::1]:8081").expect("ipv6 loopback origin");
        assert_eq!(ipv6.port, 8081);

        let default_port = parse_gateway_origin("http://127.0.0.1").expect("default port");
        assert_eq!(default_port.port, 80);
        assert_eq!(default_port.origin, "http://127.0.0.1");
    }

    #[test]
    fn rejects_non_loopback_or_invalid_gateway_urls() {
        for raw in [
            "",
            "not a url",
            "ftp://127.0.0.1:8080",
            "http://192.168.1.10:8080",
            "http://example.com:8080",
            "http://127.0.0.1.evil.com:8080",
            "file:///etc/passwd",
        ] {
            assert!(parse_gateway_origin(raw).is_none(), "must reject {raw:?}");
        }
    }

    #[test]
    fn builds_ui_urls_for_known_screens() {
        let origin = "http://127.0.0.1:8080";
        assert_eq!(open_ui_url(origin, None).unwrap(), format!("{origin}/ui"));
        assert_eq!(
            open_ui_url(origin, Some("home")).unwrap(),
            format!("{origin}/ui")
        );
        assert_eq!(
            open_ui_url(origin, Some("chat")).unwrap(),
            format!("{origin}/ui/playground")
        );
        assert_eq!(
            open_ui_url(origin, Some("playground")).unwrap(),
            format!("{origin}/ui/playground")
        );
        assert_eq!(
            open_ui_url(origin, Some("opencode")).unwrap(),
            format!("{origin}/ui/opencode")
        );
        assert_eq!(
            open_ui_url(origin, Some("settings")).unwrap(),
            format!("{origin}/ui/settings")
        );
        assert!(open_ui_url(origin, Some("other")).is_err());
    }

    #[test]
    fn navigation_allows_only_launcher_and_exact_gateway_ui() {
        let gateway = parse_gateway_origin("http://127.0.0.1:8080").unwrap();
        let local_posix = Url::parse("tauri://localhost/index.html").unwrap();
        let local_windows = Url::parse("http://tauri.localhost/index.html").unwrap();
        let ui = Url::parse("http://127.0.0.1:8080/ui/playground").unwrap();
        let ui_root = Url::parse("http://127.0.0.1:8080/ui").unwrap();

        if cfg!(windows) {
            assert!(navigation_allowed(&local_windows, None));
            assert!(!navigation_allowed(&local_posix, None));
        } else {
            assert!(navigation_allowed(&local_posix, None));
            assert!(!navigation_allowed(&local_windows, None));
        }
        assert!(navigation_allowed(&ui, Some(&gateway)));
        assert!(navigation_allowed(&ui_root, Some(&gateway)));
        assert!(!navigation_allowed(&ui, None));
        for raw in [
            "http://127.0.0.1:8080/v1/models",
            "http://127.0.0.1:8080/health",
            "http://127.0.0.1:8080/uix",
            "http://127.0.0.1:8081/ui",
            "http://localhost:8080/ui",
            "http://evil.example/ui",
            "https://127.0.0.1:8080/ui",
            "file:///etc/passwd",
        ] {
            let url = Url::parse(raw).unwrap();
            assert!(!navigation_allowed(&url, Some(&gateway)), "must deny {raw}");
        }
    }

    #[test]
    fn external_browser_links_are_http_only_and_skip_internal_hosts() {
        for raw in [
            "https://example.com/docs",
            "http://example.com/",
            "http://127.0.0.1:9000/v1/models",
        ] {
            let url = Url::parse(raw).unwrap();
            assert_eq!(external_browser_url(&url).as_deref(), Some(raw));
        }
        for raw in [
            "http://ipc.localhost/ipc",
            "http://tauri.localhost/index.html",
            "file:///tmp/x",
            "tauri://localhost/index.html",
            "about:blank",
            "javascript:alert(1)",
        ] {
            let url = Url::parse(raw).unwrap();
            assert_eq!(external_browser_url(&url), None, "must not open {raw}");
        }
    }

    #[test]
    fn launcher_url_uses_platform_local_origin() {
        let url = launcher_url();
        assert!(is_local_app_url(&url));
        assert_eq!(url.path(), "/index.html");
    }

    #[test]
    fn download_progress_missing_or_invalid_is_idle() {
        let idle = json!({
            "kind": null,
            "state": "idle",
            "downloaded_bytes": null,
            "total_bytes": null,
        });
        for raw in [
            None,
            Some(&b""[..]),
            Some(b"not json"),
            Some(br#"{"kind": 5, "state": "downloading"}"#),
            Some(br#"{"kind": "browser", "state": "bogus"}"#),
            Some(br#"{"kind": "browser", "state": "downloading", "downloaded_bytes": -1}"#),
            Some(br#"{"kind": "browser", "state": "downloading", "total_bytes": "12"}"#),
            Some(br#"{"kind": "browser", "state": "downloading", "downloaded_bytes": true}"#),
        ] {
            assert_eq!(download_progress_value(raw), idle, "raw={raw:?}");
        }
    }

    #[test]
    fn download_progress_allows_null_kind_with_valid_state() {
        let value = download_progress_value(Some(br#"{"state":"downloading"}"#));
        assert_eq!(
            value,
            json!({
                "kind": null,
                "state": "downloading",
                "downloaded_bytes": null,
                "total_bytes": null,
            })
        );
    }

    #[test]
    fn download_progress_keeps_kind_and_real_bytes() {
        let value = download_progress_value(Some(
            br#"{"kind":"browser","state":"downloading","downloaded_bytes":1024,"total_bytes":null}"#,
        ));
        assert_eq!(
            value,
            json!({
                "kind": "browser",
                "state": "downloading",
                "downloaded_bytes": 1024,
                "total_bytes": null,
            })
        );
        let opencode = download_progress_value(Some(
            br#"{"kind":"opencode","state":"verifying","downloaded_bytes":10,"total_bytes":20}"#,
        ));
        assert_eq!(opencode["kind"], "opencode");
        assert_eq!(opencode["state"], "verifying");
        assert_eq!(opencode["total_bytes"], 20);
    }

    #[test]
    fn read_download_progress_reads_state_file_under_app_home() {
        let home = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-download-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let state_dir = home.join("state");
        fs::create_dir_all(&state_dir).unwrap();
        fs::write(
            state_dir.join("download.json"),
            r#"{"kind":"browser","state":"done","downloaded_bytes":7,"total_bytes":7}"#,
        )
        .unwrap();
        let value = read_download_progress(&home);
        assert_eq!(value["state"], "done");
        assert_eq!(value["kind"], "browser");
        assert_eq!(value["downloaded_bytes"], 7);

        fs::remove_file(state_dir.join("download.json")).unwrap();
        fs::create_dir(state_dir.join("download.json")).unwrap();
        assert_eq!(read_download_progress(&home)["state"], "idle");
        fs::remove_dir(state_dir.join("download.json")).unwrap();
        fs::write(state_dir.join("download.json"), vec![b' '; 64 * 1024 + 1]).unwrap();
        assert_eq!(read_download_progress(&home)["state"], "idle");
        let _ = fs::remove_dir_all(&home);
    }

    #[test]
    fn strips_windows_verbatim_prefix() {
        assert_eq!(
            strip_verbatim_prefix(r"\\?\C:\Tools\opencode.exe"),
            r"C:\Tools\opencode.exe"
        );
        assert_eq!(
            strip_verbatim_prefix(r"\\?\UNC\server\share\opencode.exe"),
            r"\\server\share\opencode.exe"
        );
        assert_eq!(
            strip_verbatim_prefix(r"C:\Tools\opencode.exe"),
            r"C:\Tools\opencode.exe"
        );
    }
}
