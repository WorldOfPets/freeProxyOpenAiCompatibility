"""Wiring guards for the desktop shell, bundled launcher and desktop-only /ui modules."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC_UI = ROOT / "src" / "freeproxy" / "static" / "ui"
TEMPLATES_UI = ROOT / "src" / "freeproxy" / "templates" / "ui"
DESKTOP_UI = ROOT / "desktop-ui"
TAURI_DIR = ROOT / "src-tauri"
TAURI_SRC = TAURI_DIR / "src"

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


def _rust_command_names() -> list[str]:
    text = _read(TAURI_SRC / "command_names.rs")
    match = re.search(r"COMMAND_NAMES\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];", text, re.S)
    assert match is not None, "COMMAND_NAMES array not found"
    names = re.findall(r'"([a-z0-9_]+)"', match.group(1))
    assert names, "COMMAND_NAMES is empty"
    assert len(names) == len(set(names)), "duplicate command name"
    return names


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
    assert capability["windows"] == ["main"]
    assert "remote" not in capability
    expected_permissions = {f"allow-{name.replace('_', '-')}" for name in names}
    assert set(capability["permissions"]) == expected_permissions
    assert all(":" not in permission for permission in capability["permissions"])


def test_rust_handler_and_remote_capability_cover_all_command_names() -> None:
    names = _rust_command_names()
    expected_permissions = {f"allow-{name.replace('_', '-')}" for name in names}
    rs_files = sorted(TAURI_SRC.glob("*.rs"))
    all_rs = "\n".join(_read(path) for path in rs_files)

    handler_match = re.search(r"generate_handler!\s*\[(.*?)\]", all_rs, re.S)
    assert handler_match is not None
    handlers = set(re.findall(r"commands::([a-z0-9_]+)", handler_match.group(1)))
    assert handlers == set(names)

    builder_files = [
        (path, re.sub(r"\s+", " ", _read(path)))
        for path in rs_files
        if "CapabilityBuilder::new" in _read(path)
    ]
    assert builder_files, "dynamic remote capability builder not found"
    for _path, compact in builder_files:
        assert "COMMAND_NAMES" in compact
        assert ".remote(" in compact and ".local(false)" in compact
        uses_loop = "allow-{}" in compact and "replace('_', \"-\")" in compact
        lists_all = all(permission in compact for permission in expected_permissions)
        assert uses_loop or lists_all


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
    assert "appimage" in bundle["targets"]
    assert bundle["resources"] == {"runtime/runtime.zip": "runtime.zip"}

    lib = re.sub(r"\s+", " ", _read(TAURI_SRC / "lib.rs"))
    assert ".inner_size(1180.0, 780.0)" in lib
    assert ".min_inner_size(960.0, 640.0)" in lib
    assert ".center()" in lib
    assert '.title("FreeProxyAPI")' in lib
    assert ".on_navigation(" in lib
    assert ".on_new_window(" in lib
    assert "NewWindowResponse::Deny" in lib
    assert 'WebviewUrl::App("index.html".into())' in lib
    assert "tauri_plugin_single_instance::init" in lib
