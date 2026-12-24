use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::Value;
use zip::ZipArchive;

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

/// Build a safe directory name from the runtime manifest versions.
pub fn runtime_version_from_manifest(manifest: &Value) -> Result<String, String> {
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

fn manifest_entrypoint(manifest: &Value, expected: &str) -> Result<String, String> {
    let entrypoint = manifest
        .get("entrypoint")
        .and_then(Value::as_str)
        .ok_or_else(|| "runtime manifest is missing the entrypoint".to_string())?;
    if entrypoint != expected {
        return Err("runtime manifest entrypoint does not match this platform".to_string());
    }
    Ok(entrypoint.to_string())
}

fn read_manifest_from_zip(archive_path: &Path) -> Result<Value, String> {
    let file = File::open(archive_path).map_err(|_| "cannot open the bundled runtime archive".to_string())?;
    let mut archive = ZipArchive::new(file).map_err(|_| "bundled runtime archive is not a valid zip".to_string())?;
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
    if data.len() as u64 > MAX_MANIFEST_BYTES {
        return Err("runtime manifest is too large".to_string());
    }
    serde_json::from_slice(&data).map_err(|_| "runtime manifest is not valid JSON".to_string())
}

fn is_valid_install(root: &Path, entrypoint: &Path) -> bool {
    let Ok(root_meta) = fs::symlink_metadata(root) else {
        return false;
    };
    if !root_meta.file_type().is_dir() || root_meta.file_type().is_symlink() {
        return false;
    }
    let Ok(entry_meta) = fs::symlink_metadata(entrypoint) else {
        return false;
    };
    entry_meta.file_type().is_file() && !entry_meta.file_type().is_symlink()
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
    let file = File::open(archive_path).map_err(|_| "cannot open the bundled runtime archive".to_string())?;
    let mut archive = ZipArchive::new(file).map_err(|_| "bundled runtime archive is not a valid zip".to_string())?;
    if archive.len() > MAX_RUNTIME_ENTRIES {
        return Err("bundled runtime archive has too many entries".to_string());
    }
    fs::create_dir_all(destination).map_err(|_| "cannot create the runtime staging directory".to_string())?;
    let mut total: u64 = 0;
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
            fs::create_dir_all(&target).map_err(|_| "cannot create a runtime directory".to_string())?;
            continue;
        }
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent).map_err(|_| "cannot create a runtime directory".to_string())?;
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
            if written > size || written + total.saturating_sub(size) > MAX_RUNTIME_UNCOMPRESSED_BYTES {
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
    if path.exists() {
        let _ = fs::remove_dir_all(path);
    }
}

/// Extract (or reuse) ``runtime.zip`` under ``FP_HOME/runtime/<version>``.
pub fn ensure_runtime(app_home: &Path, resource_zip: &Path) -> Result<RuntimeInfo, String> {
    if !resource_zip.is_file() {
        return Err("bundled runtime archive is missing".to_string());
    }
    let manifest = read_manifest_from_zip(resource_zip)?;
    let version = runtime_version_from_manifest(&manifest)?;
    let entry = manifest_entrypoint(&manifest, expected_entrypoint())?;
    let runtime_parent = app_home.join("runtime");
    let root = runtime_parent.join(&version);
    let entrypoint = root.join(&entry);

    if is_valid_install(&root, &entrypoint) {
        ensure_executable(&entrypoint);
        return Ok(RuntimeInfo {
            version,
            root,
            entrypoint,
        });
    }
    if let Ok(meta) = fs::symlink_metadata(&root) {
        if meta.file_type().is_dir() && !meta.file_type().is_symlink() {
            fs::remove_dir_all(&root)
                .map_err(|_| "cannot replace the damaged runtime directory".to_string())?;
        } else {
            return Err("runtime directory is not a regular directory".to_string());
        }
    }
    fs::create_dir_all(&runtime_parent).map_err(|_| "cannot create the runtime directory".to_string())?;
    let staging = staging_dir(&runtime_parent);
    if staging.exists() {
        cleanup_quiet(&staging);
    }
    if let Err(error) = extract_zip_safe(resource_zip, &staging) {
        cleanup_quiet(&staging);
        return Err(error);
    }
    let staged_entry = staging.join(&entry);
    if !is_valid_install(&staging, &staged_entry) {
        cleanup_quiet(&staging);
        return Err("bundled runtime entrypoint is missing after extraction".to_string());
    }
    ensure_executable(&staged_entry);
    if let Err(_error) = fs::rename(&staging, &root) {
        cleanup_quiet(&staging);
        if is_valid_install(&root, &entrypoint) {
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

    fn manifest_json(entrypoint: &str) -> String {
        format!(
            r#"{{"schema_version":1,"entrypoint":"{entrypoint}","freeproxy_version":"0.1.0","python_version":"3.12.16"}}"#
        )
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
    fn runtime_version_is_safe_and_includes_python() {
        let manifest: Value = serde_json::from_str(&manifest_json("python/python.exe")).unwrap();
        assert_eq!(runtime_version_from_manifest(&manifest).unwrap(), "0.1.0-py3.12.16");
        let minimal: Value = serde_json::json!({"schema_version": 1});
        assert_eq!(runtime_version_from_manifest(&minimal).unwrap(), "runtime");
        let unsafe_version: Value =
            serde_json::json!({"freeproxy_version": "../../etc", "python_version": "3.12"});
        assert_eq!(runtime_version_from_manifest(&unsafe_version).unwrap(), "runtime-py3.12");
    }

    #[test]
    fn ensure_runtime_extracts_reuses_and_validates_entrypoint() {
        let dir = temp_dir("runtime-ok");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest));
        let home = dir.join("home");

        let first = ensure_runtime(&home, &zip_path).expect("extract");
        assert_eq!(first.version, "0.1.0-py3.12.16");
        assert_eq!(first.root, home.join("runtime").join("0.1.0-py3.12.16"));
        assert_eq!(first.entrypoint, first.root.join(entry));
        assert!(first.entrypoint.is_file());
        assert_eq!(fs::read(first.root.join("python/lib/marker.txt")).unwrap(), b"marker");

        let marker = first.root.join("reused.marker");
        fs::write(&marker, b"kept").unwrap();
        let second = ensure_runtime(&home, &zip_path).expect("reuse");
        assert_eq!(second, first);
        assert!(marker.is_file(), "intact runtime must be reused without re-extraction");

        fs::remove_dir_all(&second.root).unwrap();
        fs::create_dir_all(&second.root).unwrap();
        fs::write(second.root.join("broken"), b"partial").unwrap();
        let repaired = ensure_runtime(&home, &zip_path).expect("repair damaged runtime");
        assert!(repaired.entrypoint.is_file());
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

        // A mismatched manifest entrypoint must fail before extraction.
        let wrong_platform = if cfg!(windows) {
            "python/bin/python3"
        } else {
            "python/python.exe"
        };
        let wrong_manifest = manifest_json(wrong_platform);
        let wrong_entrypoint = dir.join("wrong-entrypoint-manifest.zip");
        write_zip(&wrong_entrypoint, &valid_entries(entry, &wrong_manifest));
        assert!(ensure_runtime(&home, &wrong_entrypoint).is_err());
        assert!(!home.join("runtime").exists());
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
        assert!(!home.join("runtime").join("0.1.0-py3.12.16").exists());

        let leftovers: Vec<_> = fs::read_dir(home.join("runtime"))
            .map(|iter| iter.flatten().map(|entry| entry.file_name()).collect())
            .unwrap_or_default();
        assert!(leftovers.is_empty(), "staging must be cleaned: {leftovers:?}");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn extraction_does_not_follow_an_existing_symlink_runtime_root() {
        let dir = temp_dir("runtime-link");
        let entry = expected_entrypoint();
        let manifest = manifest_json(entry);
        let zip_path = dir.join("runtime.zip");
        write_zip(&zip_path, &valid_entries(entry, &manifest));
        let home = dir.join("home");
        let runtime_parent = home.join("runtime");
        fs::create_dir_all(&runtime_parent).unwrap();
        let target = dir.join("outside");
        fs::create_dir_all(&target).unwrap();
        let link = runtime_parent.join("0.1.0-py3.12.16");
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(&target, &link).unwrap();
            assert!(ensure_runtime(&home, &zip_path).is_err());
            assert!(fs::read_dir(&target).unwrap().next().is_none());
        }
        #[cfg(windows)]
        {
            let _ = (&link, &target);
        }
        let _ = fs::remove_dir_all(&dir);
    }
}
