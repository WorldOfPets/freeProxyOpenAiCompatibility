use std::collections::hash_map::DefaultHasher;
use std::collections::HashSet;
use std::fs::{self, File};
use std::hash::{Hash, Hasher};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::Value;
use zip::ZipArchive;

use crate::platform;

const MANIFEST_NAME: &str = "runtime_manifest.json";
const MAX_MANIFEST_BYTES: u64 = 64 * 1024;
const MAX_RUNTIME_ENTRIES: usize = 50_000;
const MAX_RUNTIME_UNCOMPRESSED_BYTES: u64 = 2 * 1024 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuntimeInfo {
    pub version: String,
    pub root: PathBuf,
    pub entrypoint: PathBuf,
}

pub fn expected_entrypoint() -> &'static str {
    if cfg!(windows) {
        "python/python.exe"
    } else {
        "python/bin/python3"
    }
}

pub fn expected_platform() -> &'static str {
    if cfg!(windows) {
        "windows-x64"
    } else {
        "linux-x64"
    }
}

fn clean_version_part(value: &str) -> Option<String> {
    let trimmed = value.trim();
    if trimmed.is_empty() || trimmed.len() > 48 {
        return None;
    }
    if trimmed
        .chars()
        .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-' | '+'))
    {
        Some(trimmed.to_string())
    } else {
        None
    }
}

/// Build the base version part from the runtime manifest versions.
pub fn base_version_from_manifest(manifest: &Value) -> Result<String, String> {
    let freeproxy = manifest
        .get("freeproxy_version")
        .and_then(Value::as_str)
        .and_then(clean_version_part)
        .unwrap_or_else(|| "runtime".to_string());
    let python = manifest
        .get("python_version")
        .and_then(Value::as_str)
        .and_then(clean_version_part);
    let version = match python {
        Some(python) => format!("{freeproxy}-py{python}"),
        None => freeproxy,
    };
    if version.len() > 96 || version.contains("..") {
        return Err("runtime manifest has an invalid version".to_string());
    }
    Ok(version)
}

/// Stable build identity added to the extracted runtime directory name.
pub fn build_id_from_manifest(manifest: &Value) -> String {
    if let Some(built_at) = manifest.get("built_at").and_then(Value::as_str) {
        let sanitized: String = built_at
            .chars()
            .filter(|ch| ch.is_ascii_alphanumeric())
            .take(32)
            .collect();
        if !sanitized.is_empty() {
            return sanitized;
        }
    }
    let bytes = serde_json::to_vec(manifest).unwrap_or_default();
    let mut hasher = DefaultHasher::new();
    bytes.hash(&mut hasher);
    format!("{:016x}", hasher.finish())
}

/// Full version directory name: base versions plus build identity.
pub fn runtime_version_from_manifest(manifest: &Value) -> Result<String, String> {
    let base = base_version_from_manifest(manifest)?;
    let build = build_id_from_manifest(manifest);
    let version = format!("{base}-{build}");
    if version.len() > 128 || version.contains("..") {
        return Err("runtime manifest has an invalid version".to_string());
    }
    Ok(version)
}

fn validate_manifest(manifest: &Value) -> Result<(), String> {
    let object = manifest
        .as_object()
        .ok_or_else(|| "runtime manifest is not a JSON object".to_string())?;
    if object.get("schema_version").and_then(Value::as_i64) != Some(1) {
        return Err("runtime manifest has an invalid schema_version".to_string());
    }
    let platform = object
        .get("platform")
        .and_then(Value::as_str)
        .ok_or_else(|| "runtime manifest is missing the platform".to_string())?;
    if platform != expected_platform() {
        return Err("runtime manifest platform does not match this host".to_string());
    }
    let entrypoint = object
        .get("entrypoint")
        .and_then(Value::as_str)
        .ok_or_else(|| "runtime manifest is missing the entrypoint".to_string())?;
    if entrypoint != expected_entrypoint() {
        return Err("runtime manifest entrypoint does not match this platform".to_string());
    }
    for key in ["python_version", "freeproxy_version", "built_at"] {
        if let Some(value) = object.get(key) {
            if !value.is_string() {
                return Err(format!("runtime manifest has an invalid {key}"));
            }
        }
    }
    Ok(())
}

fn parse_manifest_bytes(data: &[u8]) -> Result<Value, String> {
    if data.len() as u64 > MAX_MANIFEST_BYTES {
        return Err("runtime manifest is too large".to_string());
    }
    let value: Value =
        serde_json::from_slice(data).map_err(|_| "runtime manifest is not valid JSON".to_string())?;
    validate_manifest(&value)?;
    Ok(value)
}

fn read_manifest_from_zip(archive_path: &Path) -> Result<Value, String> {
    let file =
        File::open(archive_path).map_err(|_| "cannot open the bundled runtime archive".to_string())?;
    let mut archive =
        ZipArchive::new(file).map_err(|_| "bundled runtime archive is not a valid zip".to_string())?;
    let entry = archive
        .by_name(MANIFEST_NAME)
        .map_err(|_| "bundled runtime archive has no manifest".to_string())?;
    if entry.size() > MAX_MANIFEST_BYTES {
        return Err("runtime manifest is too large".to_string());
    }
    let mut data = Vec::new();
    entry
        .take(MAX_MANIFEST_BYTES + 1)
        .read_to_end(&mut data)
        .map_err(|_| "cannot read runtime manifest".to_string())?;
    parse_manifest_bytes(&data)
}

fn read_manifest_file(path: &Path) -> Result<Value, String> {
    let metadata = fs::symlink_metadata(path)
        .map_err(|_| "installed runtime manifest is missing".to_string())?;
    if platform::is_link_like(path) || !metadata.file_type().is_file() {
        return Err("installed runtime manifest is not a regular file".to_string());
    }
    if metadata.len() > MAX_MANIFEST_BYTES {
        return Err("installed runtime manifest is too large".to_string());
    }
    let file =
        File::open(path).map_err(|_| "cannot open the installed runtime manifest".to_string())?;
    let mut data = Vec::new();
    file.take(MAX_MANIFEST_BYTES + 1)
        .read_to_end(&mut data)
        .map_err(|_| "cannot read the installed runtime manifest".to_string())?;
    parse_manifest_bytes(&data)
}

fn is_valid_install(
    root: &Path,
    entrypoint: &Path,
    expected_manifest: &Value,
    expected_version: &str,
) -> bool {
    let Ok(root_meta) = fs::symlink_metadata(root) else {
        return false;
    };
    if platform::is_link_like(root) || !root_meta.file_type().is_dir() {
        return false;
    }
    let Ok(entry_meta) = fs::symlink_metadata(entrypoint) else {
        return false;
    };
    if platform::is_link_like(entrypoint) || !entry_meta.file_type().is_file() {
        return false;
    }
    let Ok(installed_manifest) = read_manifest_file(&root.join(MANIFEST_NAME)) else {
        return false;
    };
    if &installed_manifest != expected_manifest {
        return false;
    }
    matches!(
        runtime_version_from_manifest(&installed_manifest),
        Ok(version) if version == expected_version
    )
}

#[cfg(unix)]
fn ensure_executable(path: &Path) {
    use std::os::unix::fs::PermissionsExt;
    if let Ok(meta) = fs::metadata(path) {
        let mode = meta.permissions().mode();
        if mode & 0o111 == 0 {
            let _ = fs::set_permissions(path, fs::Permissions::from_mode(mode | 0o755));
        }
    }
}

#[cfg(not(unix))]
fn ensure_executable(_path: &Path) {}

fn safe_entry_path(raw: &str) -> bool {
    !raw.is_empty()
        && !raw.starts_with('/')
        && !raw.contains('\\')
        && !raw.contains(':')
        && !raw.contains('\0')
}

fn rejected_entry_mode(mode: Option<u32>) -> bool {
    let Some(mode) = mode else {
        return false;
    };
    let kind = mode & 0o170000;
    kind != 0 && kind != 0o100000 && kind != 0o040000
}

fn extract_zip_safe(archive_path: &Path, destination: &Path) -> Result<(), String> {
    let file =
        File::open(archive_path).map_err(|_| "cannot open the bundled runtime archive".to_string())?;
    let mut archive =
        ZipArchive::new(file).map_err(|_| "bundled runtime archive is not a valid zip".to_string())?;
    if archive.len() > MAX_RUNTIME_ENTRIES {
        return Err("bundled runtime archive has too many entries".to_string());
    }
    fs::create_dir_all(destination)
        .map_err(|_| "cannot create the runtime staging directory".to_string())?;
    let mut total: u64 = 0;
    let mut seen_paths: HashSet<String> = HashSet::new();
    for index in 0..archive.len() {
        let mut entry = archive
            .by_index(index)
            .map_err(|_| "cannot read a bundled runtime entry".to_string())?;
        if entry.encrypted() {
            return Err("bundled runtime archive is encrypted".to_string());
        }
        let raw_name = entry.name().to_string();
        if !safe_entry_path(&raw_name) {
            return Err("bundled runtime archive contains an unsafe path".to_string());
        }
        let relative = entry
            .enclosed_name()
            .ok_or_else(|| "bundled runtime archive contains an unsafe path".to_string())?;
        let mut path_key = Vec::new();
        for component in relative.components() {
            match component {
                std::path::Component::Normal(part) => {
                    path_key.push(part.to_string_lossy().to_lowercase());
                }
                std::path::Component::CurDir => {}
                _ => {
                    return Err("bundled runtime archive contains an unsafe path".to_string());
                }
            }
        }
        let path_key = path_key.join("/");
        if !seen_paths.insert(path_key) {
            return Err("bundled runtime archive contains duplicate paths".to_string());
        }
        if rejected_entry_mode(entry.unix_mode()) {
            return Err("bundled runtime archive contains a link or special file".to_string());
        }
        let size = entry.size();
        total = total
            .checked_add(size)
            .ok_or_else(|| "bundled runtime archive is too large".to_string())?;
        if total > MAX_RUNTIME_UNCOMPRESSED_BYTES {
            return Err("bundled runtime archive is too large".to_string());
        }
        let target = destination.join(&relative);
        if entry.is_dir() || raw_name.ends_with('/') {
            fs::create_dir_all(&target)
                .map_err(|_| "cannot create a runtime directory".to_string())?;
            continue;
        }
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent)
                .map_err(|_| "cannot create a runtime directory".to_string())?;
        }
        let mut output =
            File::create(&target).map_err(|_| "cannot write a bundled runtime file".to_string())?;
        let mut written: u64 = 0;
        let mut buffer = [0u8; 64 * 1024];
        loop {
            let read = entry
                .read(&mut buffer)
                .map_err(|_| "cannot read a bundled runtime entry".to_string())?;
            if read == 0 {
                break;
            }
            written += read as u64;
            if written > size || written + total.saturating_sub(size) > MAX_RUNTIME_UNCOMPRESSED_BYTES
            {
                return Err("bundled runtime archive is too large".to_string());
            }
            output
                .write_all(&buffer[..read])
                .map_err(|_| "cannot write a bundled runtime file".to_string())?;
        }
        #[cfg(unix)]
        if let Some(mode) = entry.unix_mode() {
            use std::os::unix::fs::PermissionsExt;
            let permissions = mode & 0o777;
            if permissions != 0 {
                let _ = fs::set_permissions(&target, fs::Permissions::from_mode(permissions));
            }
        }
    }
    Ok(())
}

fn staging_dir(runtime_parent: &Path) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    runtime_parent.join(format!(".staging-{}-{nanos}", std::process::id()))
}

fn cleanup_quiet(path: &Path) {
    if let Ok(meta) = fs::symlink_metadata(path) {
        if meta.file_type().is_dir() && !platform::is_link_like(path) {
            let _ = fs::remove_dir_all(path);
        } else if !meta.file_type().is_dir() {
            let _ = fs::remove_file(path);
        }
    }
}

fn cleanup_orphan_staging(runtime_parent: &Path) {
    let Ok(entries) = fs::read_dir(runtime_parent) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !name.starts_with(".staging-") {
            continue;
        }
        let path = entry.path();
        if let Ok(meta) = fs::symlink_metadata(&path) {
            if meta.file_type().is_dir() && !platform::is_link_like(&path) {
                let _ = fs::remove_dir_all(path);
            }
        }
    }
}

fn remove_stale_siblings(runtime_parent: &Path, base_version: &str, keep: &str) {
    let prefix = format!("{base_version}-");
    let Ok(entries) = fs::read_dir(runtime_parent) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if name == keep || (name != base_version && !name.starts_with(&prefix)) {
            continue;
        }
        let path = entry.path();
        if let Ok(meta) = fs::symlink_metadata(&path) {
            if meta.file_type().is_dir() && !platform::is_link_like(&path) {
                let _ = fs::remove_dir_all(path);
            }
        }
    }
}

/// Remove sibling runtime directories for the same base version as the
/// installed manifest at ``keep_root``. Call only when the gateway is
/// confirmed not running, because a live gateway may use an older build.
pub fn cleanup_stale_versions(app_home: &Path, keep_root: &Path) -> Result<(), String> {
    let runtime_parent = app_home.join("runtime");
    if let Some(link) = platform::first_link_like_below(&runtime_parent, app_home) {
        return Err(format!(
            "the runtime directory or a component below it is a link or junction: {}",
            link.display()
        ));
    }
    let parent_meta = fs::symlink_metadata(&runtime_parent)
        .map_err(|_| "cannot inspect the runtime directory".to_string())?;
    if platform::is_link_like(&runtime_parent) || !parent_meta.file_type().is_dir() {
        return Err("the runtime directory is not a regular directory".to_string());
    }
    if keep_root.parent() != Some(runtime_parent.as_path()) {
        return Err("runtime directory is outside the runtime directory".to_string());
    }
    let keep_meta = fs::symlink_metadata(keep_root)
        .map_err(|_| "cannot inspect the runtime directory".to_string())?;
    if platform::is_link_like(keep_root) || !keep_meta.file_type().is_dir() {
        return Err("runtime directory is not a regular directory".to_string());
    }
    let Some(keep_name) = keep_root.file_name().and_then(|name| name.to_str()) else {
        return Err("runtime directory name is invalid".to_string());
    };
    let manifest = read_manifest_file(&keep_root.join(MANIFEST_NAME))?;
    let base_version = base_version_from_manifest(&manifest)?;
    remove_stale_siblings(&runtime_parent, &base_version, keep_name);
    Ok(())
}

fn ensure_runtime_parent(app_home: &Path) -> Result<PathBuf, String> {
    let runtime_parent = app_home.join("runtime");
    if let Some(link) = platform::first_link_like_below(&runtime_parent, app_home) {
        return Err(format!(
            "the runtime directory or a component below it is a link or junction: {}",
            link.display()
        ));
    }
    #[cfg(windows)]
    {
        let meta = fs::symlink_metadata(app_home).map_err(|_| {
            "the application data directory is missing or inaccessible".to_string()
        })?;
        if platform::is_link_like(app_home) || !meta.file_type().is_dir() {
            return Err("the application data directory is not a regular directory".to_string());
        }
    }
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    #[cfg(not(windows))]
    builder
        .create(app_home)
        .map_err(|_| "cannot create the application data directory".to_string())?;
    if let Some(link) = platform::first_link_like_below(&runtime_parent, app_home) {
        return Err(format!(
            "the runtime directory or a component below it is a link or junction: {}",
            link.display()
        ));
    }
    builder
        .create(&runtime_parent)
        .map_err(|_| "cannot create the runtime directory".to_string())?;
    #[cfg(windows)]
    {
        let meta = fs::symlink_metadata(app_home)
            .map_err(|_| "cannot inspect the application data directory".to_string())?;
        if platform::is_link_like(app_home) || !meta.file_type().is_dir() {
            return Err("the application data directory is not a regular directory".to_string());
        }
    }
    if let Some(link) = platform::first_link_like_below(&runtime_parent, app_home) {
        return Err(format!(
            "the runtime directory or a component below it is a link or junction: {}",
            link.display()
        ));
    }
    let meta = fs::symlink_metadata(&runtime_parent)
        .map_err(|_| "cannot inspect the runtime directory".to_string())?;
    if platform::is_link_like(&runtime_parent) || !meta.file_type().is_dir() {
        return Err("the runtime directory is not a regular directory".to_string());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&runtime_parent, fs::Permissions::from_mode(0o700))
            .map_err(|_| "cannot secure the runtime directory".to_string())?;
    }
    cleanup_orphan_staging(&runtime_parent);
    Ok(runtime_parent)
}

/// Extract (or reuse) ``runtime.zip`` under ``FP_HOME/runtime/<version>``.
pub fn ensure_runtime(app_home: &Path, resource_zip: &Path) -> Result<RuntimeInfo, String> {
    if !resource_zip.is_file() {
        return Err("bundled runtime archive is missing".to_string());
    }
    let manifest = read_manifest_from_zip(resource_zip)?;
    let version = runtime_version_from_manifest(&manifest)?;
    let entry = expected_entrypoint().to_string();
    let runtime_parent = ensure_runtime_parent(app_home)?;
    let root = runtime_parent.join(&version);
    let entrypoint = root.join(&entry);

    if is_valid_install(&root, &entrypoint, &manifest, &version) {
        ensure_executable(&entrypoint);
        return Ok(RuntimeInfo {
            version,
            root,
            entrypoint,
        });
    }
    if platform::is_link_like(&root) {
        return Err("runtime directory is a link or junction".to_string());
    }
    if let Ok(meta) = fs::symlink_metadata(&root) {
        if meta.file_type().is_dir() {
            fs::remove_dir_all(&root)
                .map_err(|_| "cannot replace the damaged runtime directory".to_string())?;
        } else {
            return Err("runtime directory is not a regular directory".to_string());
        }
    }
    let staging = staging_dir(&runtime_parent);
    cleanup_quiet(&staging);
    if let Err(error) = extract_zip_safe(resource_zip, &staging) {
        cleanup_quiet(&staging);
        return Err(error);
    }
    let staged_entry = staging.join(&entry);
    if !is_valid_install(&staging, &staged_entry, &manifest, &version) {
        cleanup_quiet(&staging);
        return Err("bundled runtime entrypoint or manifest is invalid after extraction".to_string());
    }
    ensure_executable(&staged_entry);
    if fs::rename(&staging, &root).is_err() {
        cleanup_quiet(&staging);
        if is_valid_install(&root, &entrypoint, &manifest, &version) {
            ensure_executable(&entrypoint);
            return Ok(RuntimeInfo {
                version,
                root,
                entrypoint,
            });
        }
        return Err("cannot install the extracted runtime".to_string());
    }
    let entrypoint = root.join(&entry);
    Ok(RuntimeInfo {
        version,
        root,
        entrypoint,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use zip::write::SimpleFileOptions;
    use zip::ZipWriter;

    const BUILT_AT: &str = "2026-12-24T21:38:57Z";
    const BUILD_ID: &str = "20261224T213857Z";

    fn temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "freeproxy-rust-test-{label}-{}-{nanos}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn manifest_json_with(entrypoint: &str, platform: &str, built_at: &str) -> String {
        format!(
            r#"{{"schema_version":1,"platform":"{platform}","entrypoint":"{entrypoint}","freeproxy_version":"0.1.0","python_version":"3.12.16","built_at":"{built_at}"}}"#
        )
    }

    fn manifest_json(entrypoint: &str) -> String {
        manifest_json_with(entrypoint, expected_platform(), BUILT_AT)
    }

    fn write_zip(path: &Path, entries: &[(&str, &[u8])]) {
        let mut writer = ZipWriter::new(Cursor::new(Vec::new()));
        let options = SimpleFileOptions::default();
        for (name, data) in entries {
            writer.start_file(*name, options).unwrap();
            writer.write_all(data).unwrap();
        }
        let bytes = writer.finish().unwrap().into_inner();
        fs::write(path, bytes).unwrap();
    }

    fn valid_entries<'a>(entrypoint: &'a str, manifest: &'a str) -> Vec<(&'a str, &'a [u8])> {
        vec![
            (MANIFEST_NAME, manifest.as_bytes()),
            (entrypoint, b"#!/bin/sh\n"),
            ("python/lib/marker.txt", b"marker"),
        ]
    }

    #[test]
    fn runtime_version_is_safe_and_includes_build_identity() {
        let manifest: Value = serde_json::from_str(&manifest_json(expected_entrypoint())).unwrap();
        assert_eq!(
            runtime_version_from_manifest(&manifest).unwrap(),
            format!("0.1.0-py3.12.16-{BUILD_ID}")
        );
        let minimal: Value = serde_json::json!({"schema_version": 1});
        let version = runtime_version_from_manifest(&minimal).unwrap();
        assert!(version.starts_with("runtime-"));
        let unsafe_version: Value =
            serde_json::json!({"freeproxy_version": "../../etc", "python_version": "3.12"});
        let version = runtime_version_from_manifest(&unsafe_version).unwrap();
        assert!(version.starts_with("runtime-py3.12-"));
    }

    #[test]
    fn ensure_runtime_extracts_reuses_and_replaces_damaged_manifest() {
        let dir = temp_dir("runtime-ok");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest));
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();

        let first = ensure_runtime(&home, &zip_path).expect("extract");
        assert_eq!(first.version, format!("0.1.0-py3.12.16-{BUILD_ID}"));
        assert_eq!(
            first.root,
            home.join("runtime")
                .join(format!("0.1.0-py3.12.16-{BUILD_ID}"))
        );
        assert_eq!(first.entrypoint, first.root.join(entry));
        assert!(first.entrypoint.is_file());
        assert_eq!(
            fs::read(first.root.join("python/lib/marker.txt")).unwrap(),
            b"marker"
        );

        let marker = first.root.join("reused.marker");
        fs::write(&marker, b"kept").unwrap();
        let second = ensure_runtime(&home, &zip_path).expect("reuse");
        assert_eq!(second, first);
        assert!(marker.is_file(), "intact runtime must be reused without re-extraction");

        // A different installed manifest must not be reused.
        fs::write(
            first.root.join(MANIFEST_NAME),
            r#"{"schema_version":1,"platform":"linux-x64","entrypoint":"python/bin/python3","built_at":"old"}"#,
        )
        .unwrap();
        let repaired = ensure_runtime(&home, &zip_path).expect("re-extract on manifest mismatch");
        assert!(repaired.entrypoint.is_file());
        assert!(!marker.exists(), "stale install must be replaced");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn rebuilt_runtime_with_same_versions_replaces_old_build() {
        let dir = temp_dir("runtime-rebuild");
        let entry = expected_entrypoint();
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();
        let zip_a = dir.join("runtime-a.zip");
        let zip_b = dir.join("runtime-b.zip");
        write_zip(
            &zip_a,
            &valid_entries(
                entry,
                &manifest_json_with(entry, expected_platform(), "2026-01-01T00:00:00Z"),
            ),
        );
        write_zip(
            &zip_b,
            &valid_entries(
                entry,
                &manifest_json_with(entry, expected_platform(), "2026-02-02T00:00:00Z"),
            ),
        );
        let first = ensure_runtime(&home, &zip_a).expect("first build");
        let second = ensure_runtime(&home, &zip_b).expect("second build");
        assert_ne!(first.root, second.root);
        assert!(
            first.root.is_dir(),
            "ensure_runtime must keep the previous same-version build"
        );
        cleanup_stale_versions(&home, &second.root).expect("cleanup stale builds");
        assert!(
            !first.root.exists(),
            "old same-version build is removed only by explicit cleanup"
        );
        assert!(second.root.is_dir());
        assert!(second.entrypoint.is_file());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn extraction_rejects_duplicate_and_case_colliding_paths_and_cleans_staging() {
        let dir = temp_dir("runtime-duplicates");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();

        let duplicate = dir.join("duplicate.zip");
        write_zip(
            &duplicate,
            &[
                (MANIFEST_NAME, manifest.as_bytes()),
                (entry, b"x"),
                ("python/lib/marker.txt", b"one"),
                ("python/lib/./marker.txt", b"two"),
            ],
        );
        assert!(ensure_runtime(&home, &duplicate).is_err());
        assert!(!home
            .join("runtime")
            .join(format!("0.1.0-py3.12.16-{BUILD_ID}"))
            .exists());

        let case_collision = dir.join("case-collision.zip");
        write_zip(
            &case_collision,
            &[
                (MANIFEST_NAME, manifest.as_bytes()),
                (entry, b"x"),
                ("python/lib/Marker.txt", b"one"),
                ("python/lib/marker.txt", b"two"),
            ],
        );
        assert!(ensure_runtime(&home, &case_collision).is_err());

        let leftovers: Vec<_> = fs::read_dir(home.join("runtime"))
            .map(|iter| iter.flatten().map(|entry| entry.file_name()).collect())
            .unwrap_or_default();
        assert!(
            leftovers.is_empty(),
            "staging must be cleaned: {leftovers:?}"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn extraction_rejects_parent_dir_entries_and_cleans_staging() {
        let dir = temp_dir("runtime-parent-dir");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();

        for (label, bad_path) in [
            ("manifest", "x/../runtime_manifest.json"),
            ("marker", "x/../python/lib/marker.txt"),
        ] {
            let archive = dir.join(format!("{label}.zip"));
            write_zip(
                &archive,
                &[
                    (MANIFEST_NAME, manifest.as_bytes()),
                    (entry, b"x"),
                    ("python/lib/marker.txt", b"ok"),
                    (bad_path, b"evil"),
                ],
            );
            assert!(
                ensure_runtime(&home, &archive).is_err(),
                "parent traversal entry must be rejected: {bad_path}"
            );
            assert!(!home
                .join("runtime")
                .join(format!("0.1.0-py3.12.16-{BUILD_ID}"))
                .exists());
            let leftovers: Vec<_> = fs::read_dir(home.join("runtime"))
                .map(|iter| iter.flatten().map(|entry| entry.file_name()).collect())
                .unwrap_or_default();
            assert!(
                leftovers.is_empty(),
                "staging must be cleaned for {bad_path}: {leftovers:?}"
            );
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn ensure_runtime_rejects_missing_or_invalid_archives() {
        let dir = temp_dir("runtime-bad");
        let home = dir.join("home");
        let missing = dir.join("missing.zip");
        assert!(ensure_runtime(&home, &missing).is_err());

        let not_zip = dir.join("not-zip.zip");
        fs::write(&not_zip, b"not a zip").unwrap();
        assert!(ensure_runtime(&home, &not_zip).is_err());

        let entry = expected_entrypoint();
        let no_manifest = dir.join("no-manifest.zip");
        write_zip(&no_manifest, &[(entry, b"x")]);
        assert!(ensure_runtime(&home, &no_manifest).is_err());

        let wrong_platform = if cfg!(windows) { "linux-x64" } else { "windows-x64" };
        let wrong_entry = if cfg!(windows) {
            "python/bin/python3"
        } else {
            "python/python.exe"
        };
        let wrong_manifest = manifest_json_with(wrong_entry, wrong_platform, BUILT_AT);
        let wrong_platform_zip = dir.join("wrong-entrypoint-manifest.zip");
        write_zip(&wrong_platform_zip, &valid_entries(entry, &wrong_manifest));
        assert!(ensure_runtime(&home, &wrong_platform_zip).is_err());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn extraction_rejects_traversal_and_dangerous_entry_modes() {
        assert!(rejected_entry_mode(Some(0o120777)), "symlink mode");
        assert!(rejected_entry_mode(Some(0o020600)), "character device");
        assert!(rejected_entry_mode(Some(0o010600)), "fifo");
        assert!(!rejected_entry_mode(Some(0o100644)), "regular file");
        assert!(!rejected_entry_mode(Some(0o040755)), "directory");
        assert!(!rejected_entry_mode(Some(0o644)), "permission-only mode");
        assert!(!rejected_entry_mode(None));

        let dir = temp_dir("runtime-safety");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let home = dir.join("home");
        fs::create_dir_all(&home).unwrap();

        let traversal = dir.join("traversal.zip");
        let mut writer = ZipWriter::new(Cursor::new(Vec::new()));
        let options = SimpleFileOptions::default();
        writer.start_file(MANIFEST_NAME, options).unwrap();
        writer.write_all(manifest.as_bytes()).unwrap();
        writer.start_file(entry, options).unwrap();
        writer.write_all(b"x").unwrap();
        writer.start_file("../escaped.txt", options).unwrap();
        writer.write_all(b"evil").unwrap();
        fs::write(&traversal, writer.finish().unwrap().into_inner()).unwrap();
        assert!(ensure_runtime(&home, &traversal).is_err());
        assert!(!dir.join("escaped.txt").exists());
        assert!(!home
            .join("runtime")
            .join(format!("0.1.0-py3.12.16-{BUILD_ID}"))
            .exists());

        let leftovers: Vec<_> = fs::read_dir(home.join("runtime"))
            .map(|iter| iter.flatten().map(|entry| entry.file_name()).collect())
            .unwrap_or_default();
        assert!(leftovers.is_empty(), "staging must be cleaned: {leftovers:?}");
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn ensure_runtime_rejects_missing_app_home_on_windows() {
        let dir = temp_dir("runtime-missing-home");
        let entry = expected_entrypoint();
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest_json(entry)));
        let home = dir.join("home");
        let error = ensure_runtime(&home, &zip_path).expect_err("missing app_home must fail");
        assert!(error.contains("application data directory"), "{error}");
        assert!(
            !home.exists(),
            "Windows must not create the missing application data directory"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn ensure_runtime_rejects_junction_app_home_on_windows() {
        let dir = temp_dir("runtime-junction-home");
        let entry = expected_entrypoint();
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest_json(entry)));
        let outside = dir.join("outside");
        fs::create_dir_all(&outside).unwrap();
        let home = dir.join("home");
        let status = std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&home)
            .arg(&outside)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .unwrap();
        assert!(status.success(), "create directory junction");
        let error = ensure_runtime(&home, &zip_path).expect_err("junction app_home must fail");
        assert!(
            error.contains("link") || error.contains("junction") || error.contains("directory"),
            "{error}"
        );
        assert!(!outside.join("runtime").exists());
        let _ = std::process::Command::new("cmd")
            .args(["/C", "rmdir"])
            .arg(&home)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn allows_symlinked_trusted_ancestor_and_rejects_runtime_links() {
        let dir = temp_dir("runtime-parent-link");
        let entry = expected_entrypoint();
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest_json(entry)));

        // A link above the trusted FP_HOME boundary (like /home -> /var/home)
        // is allowed.
        let real_parent = dir.join("real-parent");
        fs::create_dir_all(&real_parent).unwrap();
        let link_parent = dir.join("link-parent");
        std::os::unix::fs::symlink(&real_parent, &link_parent).unwrap();
        let linked_home = link_parent.join("home");
        let info = ensure_runtime(&linked_home, &zip_path).expect("trusted ancestor link");
        assert!(info.entrypoint.is_file());

        // A link at runtime/ below FP_HOME is rejected.
        let home = dir.join("home");
        let runtime_parent = home.join("runtime");
        fs::create_dir_all(&home).unwrap();
        let outside = dir.join("outside");
        fs::create_dir_all(&outside).unwrap();
        std::os::unix::fs::symlink(&outside, &runtime_parent).unwrap();
        assert!(ensure_runtime(&home, &zip_path).is_err());
        assert!(fs::read_dir(&outside).unwrap().next().is_none());

        // A link at the version root below runtime/ is rejected.
        let target = dir.join("outside-root");
        fs::create_dir_all(&target).unwrap();
        let plain_home = dir.join("plain-home");
        let runtime_parent = plain_home.join("runtime");
        fs::create_dir_all(&runtime_parent).unwrap();
        let version = format!("0.1.0-py3.12.16-{BUILD_ID}");
        let link = runtime_parent.join(&version);
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(ensure_runtime(&plain_home, &zip_path).is_err());
        assert!(fs::read_dir(&target).unwrap().next().is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn runtime_directory_is_private_and_orphan_staging_is_cleaned() {
        use std::os::unix::fs::PermissionsExt;
        let dir = temp_dir("runtime-mode");
        let entry = expected_entrypoint();
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest_json(entry)));
        let home = dir.join("home");
        let runtime_parent = home.join("runtime");
        fs::create_dir_all(runtime_parent.join(".staging-orphan")).unwrap();
        let info = ensure_runtime(&home, &zip_path).expect("extract");
        let mode = fs::metadata(home.join("runtime"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(mode, 0o700);
        assert!(!home.join("runtime/.staging-orphan").exists());
        assert!(info.entrypoint.is_file());
        let _ = fs::remove_dir_all(&dir);
    }
}
