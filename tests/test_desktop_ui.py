"""Wiring guards for the desktop shell, bundled launcher and desktop-only /ui modules."""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC_UI = ROOT / "src" / "freeproxy" / "static" / "ui"
TEMPLATES_UI = ROOT / "src" / "freeproxy" / "templates" / "ui"
DESKTOP_UI = ROOT / "desktop-ui"
TAURI_DIR = ROOT / "src-tauri"
TAURI_SRC = TAURI_DIR / "src"

REMOTE_COMMANDS = {
    "app_info",
    "auth_login_start",
    "browser_deps_cancel",
    "browser_deps_check",
    "browser_deps_install_start",
    "browser_download_start",
    "browser_status",
    "download_cancel",
    "download_progress",
    "gateway_restart",
    "gateway_start",
    "gateway_status",
    "gateway_stop",
    "job_state",
    "opencode_clear_path",
    "opencode_configure",
    "opencode_install_start",
    "opencode_launch",
    "opencode_release_info",
    "opencode_set_path",
    "opencode_status",
    "pick_executable",
    "settings_get",
    "show_launcher",
    "wizard_state",
}

DATA_DIR_ERROR_CODES = (
    "acl_script_missing",
    "powershell_missing",
    "data_dir_link",
    "data_dir_create_failed",
    "data_dir_open_failed",
    "data_dir_not_directory",
    "data_dir_changed",
    "data_dir_verify_failed",
    "acl_script_spawn_failed",
    "acl_script_wait_failed",
    "acl_script_timeout",
    "acl_script_failed",
)

DESKTOP_STATIC_FILES = (
    "runtime.js",
    "desktop-ipc.js",
    "desktop-gateway.js",
    "desktop-opencode.js",
    "desktop-progress.js",
    "desktop-providers.js",
    "desktop-settings.js",
)

CALL_RE = re.compile(r"""\b(?:invoke|call|fireAndForget)\(\s*["']([a-z0-9_]+)["']""")
IMPORT_RE = re.compile(r"""\bfrom\s+["'](\.{1,2}/[^"']+)["']""")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _rust_names(const_name: str) -> list[str]:
    text = _read(TAURI_SRC / "command_names.rs")
    match = re.search(rf"{const_name}\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];", text, re.S)
    assert match is not None, f"{const_name} array not found"
    names = re.findall(r'"([a-z0-9_]+)"', match.group(1))
    assert names, f"{const_name} is empty"
    assert len(names) == len(set(names)), f"duplicate name in {const_name}"
    return names


def _rust_command_names() -> list[str]:
    return _rust_names("COMMAND_NAMES")


def _rust_source_without_tests(path: Path) -> str:
    text = _read(path)
    marker = "#[cfg(test)]"
    return text.split(marker, 1)[0]


def test_base_template_loads_theme_then_runtime_before_app_module() -> None:
    base = _read(TEMPLATES_UI / "base.html")
    theme = base.index("/ui/static/theme-init.js")
    runtime = base.index("/ui/static/runtime.js")
    stylesheet = base.index("/ui/static/app.css")
    app = base.index("/ui/static/app.js")
    assert theme < stylesheet, "theme-init.js must run before the stylesheet"
    assert theme < runtime < app, "runtime.js must run after theme-init and before app modules"


def test_no_template_hardcodes_desktop_runtime_attribute() -> None:
    templates = sorted(TEMPLATES_UI.glob("*.html")) + [DESKTOP_UI / "index.html"]
    assert templates
    for path in templates:
        text = _read(path)
        assert not re.search(r"data-runtime\s*=", text, re.I), f"hardcoded data-runtime in {path}"


def test_new_static_files_exist_and_have_local_imports() -> None:
    for name in DESKTOP_STATIC_FILES:
        path = STATIC_UI / name
        assert path.is_file(), name
        assert path.stat().st_size > 0, name
        _read(path)  # valid UTF-8
    for name in ("index.html", "app.js", "styles.css"):
        path = DESKTOP_UI / name
        assert path.is_file(), name
        assert path.stat().st_size > 0, name
        _read(path)
    for path in [STATIC_UI / name for name in DESKTOP_STATIC_FILES] + [DESKTOP_UI / "app.js"]:
        for relative in IMPORT_RE.findall(_read(path)):
            assert (path.parent / relative).resolve().is_file(), f"{path.name} imports {relative}"


def test_templates_and_desktop_ui_have_no_inline_scripts() -> None:
    paths = sorted(TEMPLATES_UI.glob("*.html")) + [DESKTOP_UI / "index.html"]
    for path in paths:
        text = _read(path)
        for attributes in re.findall(r"<script\b([^>]*)>", text, re.I):
            assert re.search(r"\bsrc\s*=", attributes, re.I), f"inline script in {path.name}"


def test_desktop_ui_references_local_assets_and_fonts_exist() -> None:
    index = _read(DESKTOP_UI / "index.html")
    for asset in ("styles.css", "app.js"):
        assert asset in index
    assert re.search(r'<link[^>]+rel="stylesheet"[^>]+href="styles\.css"', index)
    assert re.search(r'<script[^>]+type="module"[^>]+src="app\.js"', index)

    for reference in re.findall(r"""(?:src|href)=["']([^"'{}]+)["']""", index):
        if reference.startswith(("http://", "https://", "#")):
            continue
        assert (DESKTOP_UI / reference).is_file(), f"missing desktop-ui asset {reference}"

    css = _read(DESKTOP_UI / "styles.css")
    font_urls = [
        value.strip().strip("\"'")
        for value in re.findall(r"url\(([^)]+)\)", css)
        if not value.strip().strip("\"'").startswith("data:")
    ]
    assert font_urls, "desktop-ui styles.css should reference local fonts"
    for value in font_urls:
        assert (DESKTOP_UI / value).is_file(), f"missing desktop-ui font {value}"

    base = _read(TEMPLATES_UI / "base.html")
    static_refs = re.findall(r"""(?:src|href)=["'](/ui/static/[^"'{}]+)["']""", base)
    assert "/ui/static/runtime.js" in static_refs
    for reference in static_refs:
        assert (STATIC_UI / reference.removeprefix("/ui/static/")).is_file()
    for template in TEMPLATES_UI.glob("*.html"):
        for reference in re.findall(
            r"""(?:src|href)=["'](/ui/static/[^"'{}]+)["']""", _read(template)
        ):
            target = STATIC_UI / reference.removeprefix("/ui/static/")
            assert target.is_file(), f"{template.name} references missing {reference}"


def test_desktop_runtime_script_marks_desktop_only_with_tauri() -> None:
    runtime = _read(STATIC_UI / "runtime.js")
    assert "window.isTauri !== true" in runtime
    assert "tauri.core.invoke" in runtime
    assert 'document.documentElement.dataset.runtime = "desktop"' in runtime
    assert "window.freeProxy" in runtime

    for name in (
        "desktop-gateway.js",
        "desktop-opencode.js",
        "desktop-providers.js",
        "desktop-settings.js",
    ):
        assert "isDesktopRuntime()" in _read(STATIC_UI / name), name
    shell = _read(STATIC_UI / "shell.js")
    assert 'document.documentElement.dataset.runtime === "desktop"' in shell
    assert 'html[data-runtime="desktop"]' in _read(STATIC_UI / "app.css")


def test_desktop_ipc_calls_match_rust_commands_and_capabilities() -> None:
    names = _rust_command_names()
    name_set = set(names)
    assert {"gateway_status", "gateway_start", "gateway_stop", "gateway_restart"} <= name_set
    assert {"open_ui", "show_launcher", "pick_executable", "app_info"} <= name_set

    files = (
        sorted(DESKTOP_UI.rglob("*.js"))
        + [STATIC_UI / "runtime.js"]
        + sorted(STATIC_UI.glob("desktop-*.js"))
    )
    called: dict[str, set[str]] = {}
    for path in files:
        for command in CALL_RE.findall(_read(path)):
            called.setdefault(command, set()).add(path.name)
    assert called, "no IPC calls found in desktop JS"
    unknown = sorted(set(called) - name_set)
    assert not unknown, f"JS invokes commands missing from Rust: {unknown}"
    assert {
        "gateway_status",
        "gateway_start",
        "gateway_stop",
        "gateway_restart",
        "open_ui",
        "show_launcher",
        "wizard_state",
        "settings_get",
        "settings_set",
        "auth_login_start",
        "job_state",
        "download_progress",
        "download_cancel",
        "browser_status",
        "browser_deps_check",
        "browser_download_start",
        "browser_deps_install_start",
        "browser_deps_cancel",
        "opencode_status",
        "opencode_release_info",
        "opencode_install_start",
        "opencode_configure",
        "opencode_launch",
        "opencode_set_path",
        "opencode_clear_path",
        "pick_executable",
        "app_info",
    } <= set(called)

    capability = json.loads(_read(TAURI_DIR / "capabilities" / "launcher.json"))
    assert capability["local"] is True
    assert "remote" not in capability
    windows = capability["windows"]
    assert windows and "*" not in windows
    for label in ("main", "main-1", "main-2"):
        assert any(fnmatch.fnmatchcase(label, pattern) for pattern in windows), label
    expected_permissions = {f"allow-{name.replace('_', '-')}" for name in names}
    assert set(capability["permissions"]) == expected_permissions
    assert all(":" not in permission for permission in capability["permissions"])

    remote = set(_rust_names("REMOTE_COMMAND_NAMES"))
    assert remote == REMOTE_COMMANDS
    assert remote < name_set
    assert {"settings_set", "open_ui", "auth_login_state"}.isdisjoint(remote)


def test_rust_handler_and_remote_capability_cover_only_remote_commands() -> None:
    names = _rust_command_names()
    remote = _rust_names("REMOTE_COMMAND_NAMES")
    expected_remote_permissions = {f"allow-{name.replace('_', '-')}" for name in remote}
    rs_files = sorted(TAURI_SRC.glob("*.rs"))
    all_rs = "\n".join(_read(path) for path in rs_files)

    handler_match = re.search(r"generate_handler!\s*\[(.*?)\]", all_rs, re.S)
    assert handler_match is not None
    handlers = set(re.findall(r"commands::([a-z0-9_]+)", handler_match.group(1)))
    assert handlers == set(names)

    builder_files = [
        (path, re.sub(r"\s+", " ", _rust_source_without_tests(path)))
        for path in rs_files
        if "CapabilityBuilder::new" in _rust_source_without_tests(path)
    ]
    assert builder_files, "dynamic remote capability builder not found"
    for _path, compact in builder_files:
        assert "REMOTE_COMMAND_NAMES" in compact
        assert not re.search(r"\bCOMMAND_NAMES\b", compact)
        assert ".remote(" in compact and ".local(false)" in compact
        assert ".window(label)" in compact or ".window(&label)" in compact
        uses_loop = "allow-{}" in compact and "replace('_', \"-\")" in compact
        lists_all = all(permission in compact for permission in expected_remote_permissions)
        assert uses_loop or lists_all

    commands_src = _rust_source_without_tests(TAURI_SRC / "commands.rs")
    assert "ensure_initialized_with" in commands_src
    assert "init_args" in commands_src
    assert "next_label" in commands_src
    assert "build_window" in commands_src
    assert "WindowKind::Remote" in commands_src
    assert "WindowKind::Launcher" in commands_src
    assert "WebviewUrl::External" in commands_src
    assert ".navigate(" not in commands_src
    assert "REMOTE_COMMAND_NAMES" in commands_src
    assert not re.search(r"\bCOMMAND_NAMES\b", commands_src)


def test_tauri_config_and_window_contract() -> None:
    config = json.loads(_read(TAURI_DIR / "tauri.conf.json"))
    assert config["productName"] == "FreeProxyAPI"
    assert config["identifier"] == "dev.freeproxy.desktop"
    assert config["version"] == "0.1.0"

    frontend = (TAURI_DIR / config["build"]["frontendDist"]).resolve()
    assert frontend == DESKTOP_UI.resolve()
    assert (frontend / "index.html").is_file()

    app = config["app"]
    assert app["withGlobalTauri"] is True
    assert app["windows"] == []
    csp = app["security"]["csp"]
    assert "connect-src 'self' ipc: http://ipc.localhost" in csp
    for directive in (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
    ):
        assert directive in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp

    bundle = config["bundle"]
    assert bundle["active"] is True
    assert bundle["targets"] == ["appimage"]
    assert bundle["resources"] == {"runtime/runtime.zip": "runtime.zip"}

    lib = re.sub(r"\s+", " ", _rust_source_without_tests(TAURI_SRC / "lib.rs"))
    assert re.search(r"\.inner_size\(\s*1180(?:\.0)?\s*,\s*780(?:\.0)?\s*\)", lib)
    assert re.search(r"\.min_inner_size\(\s*960(?:\.0)?\s*,\s*640(?:\.0)?\s*\)", lib)
    assert re.search(r"\.title\(\s*\"FreeProxyAPI\"\s*\)", lib)
    assert ".center()" in lib
    assert ".on_navigation(" in lib
    assert ".on_new_window(" in lib
    assert ".on_window_event(" in lib
    assert "WindowEvent::CloseRequested" in lib
    assert "api.prevent_close()" in lib
    assert "prepare_in_progress()" in lib
    assert "NewWindowResponse::Deny" in lib
    assert re.search(r'WebviewUrl::App\(\s*"index\.html"', lib)
    assert "tauri_plugin_single_instance::init" in lib
    assert 'format!("main-{id}")' in lib
    assert "get_webview_window(&label)" in lib
    assert ".navigate(" not in lib


def test_windows_tauri_config_targets_nsis_current_user_and_acl_resource() -> None:
    config = json.loads(_read(TAURI_DIR / "tauri.windows.conf.json"))
    assert config["mainBinaryName"] == "FreeProxyAPI"
    bundle = config["bundle"]
    assert bundle["targets"] == ["nsis"]
    windows = bundle["windows"]
    assert windows["nsis"]["installMode"] == "currentUser"
    hooks = windows["nsis"]["installerHooks"]
    assert hooks == "windows/installer-hooks.nsh"
    hooks_path = (TAURI_DIR / hooks).resolve()
    assert hooks_path == (TAURI_DIR / "windows" / "installer-hooks.nsh").resolve()
    assert hooks_path.is_file()
    hooks_text = _read(hooks_path)
    assert "!macro NSIS_HOOK_PREUNINSTALL" in hooks_text
    assert "NSIS_HOOK_POSTUNINSTALL" not in hooks_text
    assert "$DeleteAppDataCheckboxState = 1" in hooks_text
    assert "$UpdateMode <> 1" in hooks_text
    assert r"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" in hooks_text
    assert r'"$INSTDIR\delete-app-data.ps1"' in hooks_text
    assert r'-DataDir "$LOCALAPPDATA\FreeProxyAPI\data"' in hooks_text
    check_index = hooks_text.index("CheckIfAppIsRunning")
    delete_index = hooks_text.index("delete-app-data.ps1")
    assert check_index < delete_index
    assert (
        '!insertmacro CheckIfAppIsRunning "$INSTDIR\\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"'
        in hooks_text
    )
    assert "nsExec::ExecToStack" in hooks_text
    assert "SetErrorLevel 2" in hooks_text
    assert "${Silent}" in hooks_text
    assert (
        '!insertmacro WriteErrorToConsole "Could not delete application data: $1$\\r$\\n"'
        in hooks_text
    )
    assert "$PassiveMode <> 1" in hooks_text
    assert "Abort" in hooks_text
    assert "RmDir /r" not in hooks_text
    webview = windows["webviewInstallMode"]
    assert webview == {"type": "embedBootstrapper", "silent": True}
    resources = bundle["resources"]
    assert resources["runtime/runtime.zip"] == "runtime.zip"
    acl_source = "../packaging/portable/restrict-acl.ps1"
    assert resources[acl_source] == "restrict-acl.ps1"
    acl_path = (TAURI_DIR / acl_source).resolve()
    assert acl_path == (ROOT / "packaging" / "portable" / "restrict-acl.ps1").resolve()
    assert acl_path.is_file()
    delete_source = "../packaging/portable/delete-app-data.ps1"
    assert resources[delete_source] == "delete-app-data.ps1"
    delete_path = (TAURI_DIR / delete_source).resolve()
    assert delete_path == (ROOT / "packaging" / "portable" / "delete-app-data.ps1").resolve()
    assert delete_path.is_file()
    delete_text = _read(delete_path)
    for needle in (
        "Win32_Process",
        "Get-CimInstance",
        "taskkill",
        "Assert-NoReparseAncestors",
        "Assert-NoReparseTree",
        "LOCALAPPDATA",
        r"FreeProxyAPI\data",
        "DataDir",
        "AddSeconds(15)",
    ):
        assert needle in delete_text, needle
    platform_src = _read(TAURI_SRC / "platform.rs")
    match = re.search(r'ACL_SCRIPT_RESOURCE:\s*&str\s*=\s*"([^"]+)"', platform_src)
    assert match is not None and match.group(1) == resources[acl_source]

    error_page = DESKTOP_UI / "data-dir-error.html"
    assert error_page.is_file()
    text = _read(error_page)
    assert "styles.css" in text
    assert not re.search(r"<script\b", text, re.I)
    assert not re.search(r"\bstyle\s*=", text, re.I)
    lib = _rust_source_without_tests(TAURI_SRC / "lib.rs")
    assert '"data-dir-error.html"' in lib


def test_data_dir_error_page_has_hint_for_every_code() -> None:
    text = _read(DESKTOP_UI / "data-dir-error.html")
    assert "styles.css" in text
    assert not re.search(r"<script\b", text, re.I)
    assert not re.search(r"\bstyle\s*=", text, re.I)
    for code in DATA_DIR_ERROR_CODES:
        assert f'id="{code}"' in text, code
    platform_src = _read(TAURI_SRC / "platform.rs")
    for code in DATA_DIR_ERROR_CODES:
        assert f'"{code}"' in platform_src, code
    styles = _read(DESKTOP_UI / "styles.css")
    assert ".data-dir-hint" in styles
    assert ".data-dir-hint:target" in styles


def test_preparing_page_is_script_free_and_uses_desktop_stylesheet() -> None:
    page = DESKTOP_UI / "preparing.html"
    assert page.is_file()
    text = _read(page)
    assert "styles.css" in text
    assert not re.search(r"<script\b", text, re.I)
    assert not re.search(r"\bstyle\s*=", text, re.I)
    assert "preparing.html" in _rust_source_without_tests(TAURI_SRC / "lib.rs")


def test_browser_deps_manual_storage_constants_match() -> None:
    names = (
        "DEPS_MANUAL_STORAGE_KEY",
        "DEPS_MANUAL_TTL_MS",
        "MAX_DEPS_MANUAL_CHARS",
    )

    def constants(path: Path) -> dict[str, str]:
        text = _read(path)
        values: dict[str, str] = {}
        for name in names:
            match = re.search(rf"const {name} = ([^;]+);", text)
            assert match is not None, f"{name} missing from {path}"
            values[name] = match.group(1).strip()
        return values

    app = constants(DESKTOP_UI / "app.js")
    settings = constants(STATIC_UI / "desktop-settings.js")
    assert app == settings
    assert app["DEPS_MANUAL_STORAGE_KEY"] == '"freeproxy.desktop.browserDepsManual"'
    assert app["DEPS_MANUAL_TTL_MS"] == "10 * 60 * 1000"
    assert app["MAX_DEPS_MANUAL_CHARS"] == "32768"
