"""Build the portable FreeProxyAPI archives for the current platform.

The portable artefacts use the ``uv``-bootstrap strategy: a wheel plus a tiny
launcher that creates a private virtual environment under ``FP_HOME`` on first
run.  This keeps the archive small, works without administrator/sudo rights and
avoids shipping a frozen interpreter per platform.

Usage (from the repository root)::

    uv run python packaging/build_portable.py
    uv run python packaging/build_portable.py --browser
    uv run python packaging/build_portable.py --wheel dist/freeproxyapi-0.1.0-py3-none-any.whl

``--browser`` produces the larger archive with Chromium pre-installed for Qwen.
The regular archive installs Chromium on demand with ``install-browser`` (see
the portable README).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGING_DIR = REPO_ROOT / "packaging" / "portable"
UV_VERSION = "0.13.6"

# Launcher name -> module executed with ``python -m``.
LAUNCHERS: dict[str, str] = {
    "freeproxy": "freeproxy",
    "freeproxy-up": "freeproxy.up",
    "freeproxy-down": "freeproxy.down",
    "freeproxy-logs": "freeproxy.logs",
    "freeproxy-doctor": "freeproxy.doctor",
    "freeproxy-status": "freeproxy.status",
    "freeproxy-check": "freeproxy.check",
    "freeproxy-models": "freeproxy.models",
    "freeproxy-opencode": "freeproxy.opencode",
    "freeproxy-ca": "freeproxy.ca",
    "freeproxy-auth": "freeproxy.auth.cli",
    "freeproxy-verify": "freeproxy.verification.cli",
    "freeproxy-setup": "freeproxy.setup.cli",
    "freeproxy-demo": "freeproxy.demo",
    "freeproxy-init": "freeproxy.initializer.cli",
    "freeproxy-help": "freeproxy.help",
    "freeproxy-ctl": "freeproxy.contract.cli",
}

VERIFY_TEMPLATE = """\
FreeProxyAPI {version} ({flavour}, {platform})
====================================================

Verify the download before running it.  SHA256SUMS is published next to the
archives in the same GitHub release:

    Linux:   sha256sum -c SHA256SUMS
    Windows: Get-FileHash -Algorithm SHA256 .\\freeproxyapi-*.zip

Compare the printed hash with the matching line in SHA256SUMS.

Windows
-------
1. Extract the ZIP anywhere you can write to.
2. Run freeproxy-up.cmd. The first run creates a private Python
   environment in %LOCALAPPDATA%\\FreeProxyAPI and needs no administrator
   rights.
3. Follow the printed instructions, then run freeproxy-auth.cmd login all.

Linux
-----
1. Extract the tarball anywhere you can write to.
2. Run ./freeproxy-up. The first run creates a private Python environment in
   $XDG_DATA_HOME/freeproxy (usually ~/.local/share/freeproxy); no sudo.
3. Follow the printed instructions, then run ./freeproxy-auth login all.

Optional systemd --user service (Linux):
    ./install-systemd.sh
    systemctl --user status freeproxy.service

The archive contains no API keys or provider tokens.  secrets/ is created on
first run below the user data directory, never inside the archive.
"""

README_TEMPLATE = """\
FreeProxyAPI portable build ({flavour}, {platform})
====================================================

This archive runs the OpenAI-compatible gateway without a system-wide Python
install and without administrator/sudo rights.

Layout
------
  freeproxy*.cmd / freeproxy*       command launchers
  _bootstrap.cmd / _bootstrap.sh    first-run environment setup
  uv.exe / uv                       pinned uv bootstrap executable
  uv-version.txt                    version of the bundled uv executable
  restrict-acl.ps1                  protects existing Windows FP_HOME contents
  install-browser.cmd / install-browser
                                    install Chromium for Qwen (core archive)
  freeproxyapi-*.whl                the gateway wheel
  requirements.txt                 locked runtime dependencies with SHA-256 hashes
  .env.example                      configuration template
  config/providers.json             provider catalogue
  examples/                         sample OpenCode configs (incl. demo)
  ms-playwright/                    Chromium for Qwen (browser archive only)
  VERIFY.txt                        checksum and install notes

What happens on first run
-------------------------
The launcher uses the pinned ``uv`` binary included in this archive, creates a
virtual environment below the user data directory and installs the wheel and
dependencies from a hash-locked requirements file. Python downloads, the uv
cache and application data stay under ``FP_HOME``. It then seeds
``.env.example``, ``config/`` and ``examples/`` there. Nothing is written next
to the archive, so it can live on a read-only share.

Data locations
--------------
Windows: %LOCALAPPDATA%\\FreeProxyAPI
Linux:   $XDG_DATA_HOME/freeproxy (default ~/.local/share/freeproxy)
Override either with the FP_HOME environment variable.

Next steps
----------
Windows:  freeproxy-up.cmd
Linux:    ./freeproxy-up

Both launchers create .env with a client key (values are not printed),
run the doctor, optionally install the GigaChat CA bundle and start the
gateway in the background.  Use freeproxy-auth to log in to the web providers.
The core archive needs Chromium for Qwen: run install-browser.cmd (Windows) or
./install-browser (Linux) once, or use the browser archive instead.
"""


def _read_version() -> str:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _platform_tag() -> str:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine, machine or "unknown"
    )
    if sys.platform == "win32":
        return f"windows-{arch}"
    if sys.platform.startswith("linux"):
        return f"linux-{arch}"
    raise SystemExit(f"unsupported build platform: {sys.platform}")


def _find_wheel(explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise SystemExit(f"wheel not found: {explicit}")
        return explicit
    out_dir = REPO_ROOT / "build" / "portable-wheel"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=REPO_ROOT,
        check=True,
    )
    wheels = sorted(out_dir.glob("freeproxyapi-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected exactly one wheel, found: {wheels}")
    return wheels[0]


def _write_launchers(dest: Path, platform_tag: str) -> None:
    windows = platform_tag.startswith("windows")
    for name, module in LAUNCHERS.items():
        if windows:
            body = (
                f'@echo off\r\nset "FREEPROXY_MODULE={module}"\r\ncall "%~dp0_bootstrap.cmd" %*\r\n'
            )
            (dest / f"{name}.cmd").write_text(body, encoding="utf-8", newline="")
        else:
            body = (
                "#!/bin/sh\n"
                f"FREEPROXY_MODULE={module}\n"
                "export FREEPROXY_MODULE\n"
                'exec "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/_bootstrap.sh" "$@"\n'
            )
            target = dest / name
            target.write_text(body, encoding="utf-8", newline="\n")
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Chromium is optional; expose the installer used by the core archive.
    if windows:
        body = '@echo off\r\nset "FREEPROXY_BROWSER=1"\r\ncall "%~dp0_bootstrap.cmd" %*\r\n'
        (dest / "install-browser.cmd").write_text(body, encoding="utf-8", newline="")
    else:
        body = (
            "#!/bin/sh\n"
            "FREEPROXY_BROWSER=1\n"
            "export FREEPROXY_BROWSER\n"
            'exec "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/_bootstrap.sh" "$@"\n'
        )
        target = dest / "install-browser"
        target.write_text(body, encoding="utf-8", newline="\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _copy_common(stage: Path, wheel: Path, platform_tag: str) -> None:
    shutil.copy2(wheel, stage / wheel.name)
    uv_executable = shutil.which("uv")
    if uv_executable is None:
        raise SystemExit("uv is required to build the portable archive")
    version = subprocess.run(
        [uv_executable, "--version"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    if len(version) < 2 or version[0] != "uv" or version[1] != UV_VERSION:
        raise SystemExit(f"portable archives require uv {UV_VERSION}; found: {' '.join(version)}")
    uv_name = "uv.exe" if platform_tag.startswith("windows") else "uv"
    shutil.copy2(uv_executable, stage / uv_name)
    if not platform_tag.startswith("windows"):
        (stage / uv_name).chmod(0o755)
    (stage / "uv-version.txt").write_text(f"{UV_VERSION}\n", encoding="utf-8")

    requirements = stage / "requirements.txt"
    subprocess.run(
        [
            uv_executable,
            "export",
            "--locked",
            "--format",
            "requirements.txt",
            "--no-dev",
            "--no-emit-project",
            "--no-annotate",
            "--no-header",
            "--output-file",
            str(requirements),
        ],
        cwd=REPO_ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    wheel_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
    with requirements.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"\n./{wheel.name} \\\n    --hash=sha256:{wheel_hash}\n")

    shutil.copy2(REPO_ROOT / ".env.example", stage / ".env.example")
    shutil.copy2(REPO_ROOT / "LICENSE", stage / "LICENSE")
    (stage / "config").mkdir()
    shutil.copy2(REPO_ROOT / "config" / "providers.json", stage / "config" / "providers.json")
    shutil.copytree(REPO_ROOT / "examples", stage / "examples")
    scripts = stage / "scripts"
    scripts.mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "smoke.py", scripts / "smoke.py")
    # cmd.exe is unreliable with LF-only batch files (notably goto/labels), so
    # normalise the template to CRLF even when the checkout used LF.
    bootstrap = (PACKAGING_DIR / "_bootstrap.cmd").read_text(encoding="utf-8")
    (stage / "_bootstrap.cmd").write_text(
        bootstrap.replace("\r\n", "\n").replace("\n", "\r\n"),
        encoding="utf-8",
        newline="",
    )
    shutil.copy2(PACKAGING_DIR / "_bootstrap.sh", stage / "_bootstrap.sh")
    (stage / "_bootstrap.sh").chmod(0o755)


def _install_chromium(stage: Path) -> None:
    target = stage / "ms-playwright"
    target.mkdir()
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(target)
    print(f"Installing Chromium into {target} ...", flush=True)
    subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )


def _stage(platform_tag: str, flavour: str, wheel: Path) -> Path:
    stage = Path(tempfile.mkdtemp(prefix=f"freeproxy-{flavour}-"))
    _copy_common(stage, wheel, platform_tag)
    _write_launchers(stage, platform_tag)
    version = _read_version()
    (stage / "VERIFY.txt").write_text(
        VERIFY_TEMPLATE.format(version=version, flavour=flavour, platform=platform_tag),
        encoding="utf-8",
    )
    (stage / "README-PORTABLE.txt").write_text(
        README_TEMPLATE.format(flavour=flavour, platform=platform_tag),
        encoding="utf-8",
    )
    if platform_tag.startswith("windows"):
        shutil.copy2(PACKAGING_DIR / "install.ps1", stage / "install.ps1")
        shutil.copy2(PACKAGING_DIR / "restrict-acl.ps1", stage / "restrict-acl.ps1")
    else:
        systemd = stage / "systemd"
        systemd.mkdir()
        shutil.copy2(PACKAGING_DIR / "freeproxy.service", systemd / "freeproxy.service")
        shutil.copy2(PACKAGING_DIR / "install-systemd.sh", stage / "install-systemd.sh")
        (stage / "install-systemd.sh").chmod(0o755)
    if flavour == "browser":
        _install_chromium(stage)
    return stage


def _zip(stage: Path, target: Path) -> None:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(stage))


def _tarball(stage: Path, target: Path) -> None:
    with tarfile.open(target, "w:gz") as archive:
        for path in sorted(stage.rglob("*")):
            archive.add(path, arcname=path.relative_to(stage), recursive=False)


def build(*, browser_only: bool, core_only: bool, wheel: Path | None, out_dir: Path) -> list[Path]:
    platform_tag = _platform_tag()
    version = _read_version()
    wheel_path = _find_wheel(wheel)
    out_dir.mkdir(parents=True, exist_ok=True)

    if browser_only:
        flavours = ["browser"]
    elif core_only:
        flavours = ["core"]
    else:
        flavours = ["core", "browser"]
    produced: list[Path] = []
    for flavour in flavours:
        stage = _stage(platform_tag, flavour, wheel_path)
        try:
            suffix = "zip" if platform_tag.startswith("windows") else "tar.gz"
            name = f"freeproxyapi-{version}-{platform_tag}-{flavour}.{suffix}"
            target = out_dir / name
            if suffix == "zip":
                _zip(stage, target)
            else:
                _tarball(stage, target)
            produced.append(target)
            print(f"built {target} ({target.stat().st_size / 1024 / 1024:.1f} MiB)")
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return produced


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true", help="build only the browser archive")
    parser.add_argument("--core", action="store_true", help="build only the core archive")
    parser.add_argument("--wheel", type=Path, help="use an existing wheel instead of building one")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=REPO_ROOT / "dist" / "portable",
        help="directory for the archives (default: dist/portable)",
    )
    args = parser.parse_args()
    if args.browser and args.core:
        parser.error("--browser and --core are mutually exclusive")
    build(
        browser_only=args.browser,
        core_only=args.core,
        wheel=args.wheel,
        out_dir=args.out_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
