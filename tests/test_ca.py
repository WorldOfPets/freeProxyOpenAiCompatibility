from __future__ import annotations

import io
import json
import os
import ssl
from pathlib import Path

import httpx
import pytest

from freeproxy import ca
from freeproxy.ca import (
    BUNDLE_NAME,
    ROOT_NAME,
    SUB_NAME,
    CAError,
    check_bundle,
    install,
    main,
    remove_ca,
)
from freeproxy.setup import backup as backup_module
from tests.test_doctor import TEST_CA_PEM

from ._platform import assert_mode, assert_symlink_target, requires_posix

ROOT_PEM = TEST_CA_PEM.encode()
# A distinct trailing marker keeps root/sub order observable without a second
# certificate; OpenSSL ignores text outside the PEM block.
SUB_PEM = ("# freeproxy test sub CA\n" + TEST_CA_PEM).encode()


def _factory_for(handler):
    """Build a ``_new_client``-compatible factory backed by MockTransport."""

    def factory(timeout: float, verify: bool = True) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,
        )

    return factory


def _pem_handler(root: bytes = ROOT_PEM, sub: bytes = SUB_PEM):
    def handler(request: httpx.Request) -> httpx.Response:
        if "root" in str(request.url):
            return httpx.Response(200, content=root)
        if "sub" in str(request.url):
            return httpx.Response(200, content=sub)
        return httpx.Response(404)

    return handler


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _ok_client(monkeypatch: pytest.MonkeyPatch, **kwargs: bytes) -> None:
    monkeypatch.setattr(ca, "_new_client", _factory_for(_pem_handler(**kwargs)))


def test_install_writes_three_files_and_prints_bundle_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _ok_client(monkeypatch)

    code = main(["install"])
    captured = capsys.readouterr()

    assert code == 0
    target = tmp_path / "secrets" / "certs"
    for name in (ROOT_NAME, SUB_NAME, BUNDLE_NAME):
        path = target / name
        assert path.is_file()
        assert_mode(path, 0o600)
    bundle = target / BUNDLE_NAME
    ssl.create_default_context(cafile=str(bundle))
    assert bundle.read_bytes() == ROOT_PEM.strip() + b"\n" + SUB_PEM.strip() + b"\n"
    assert f"GIGA_CA_BUNDLE={bundle.resolve()}" in captured.out
    assert "BEGIN CERTIFICATE" not in captured.out
    assert str(bundle.resolve()) in captured.out


def test_install_refuses_existing_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "certs"
    target.mkdir()
    existing = target / BUNDLE_NAME
    existing.write_text("old-bundle", encoding="utf-8")
    _ok_client(monkeypatch)

    code = main(["install", "--dir", str(target)])
    captured = capsys.readouterr()

    assert code == 1
    assert str(existing) in captured.err
    assert "--force" in captured.err
    assert existing.read_text(encoding="utf-8") == "old-bundle"
    assert not (target / ROOT_NAME).exists()
    assert not (target / SUB_NAME).exists()


def test_install_force_backs_up_and_overwrites(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "certs"
    target.mkdir()
    for name in (ROOT_NAME, SUB_NAME, BUNDLE_NAME):
        (target / name).write_text(f"old-{name}", encoding="utf-8")
    _ok_client(monkeypatch)

    code = main(["install", "--dir", str(target), "--force"])
    captured = capsys.readouterr()

    assert code == 0
    backups = sorted(target.glob(f"{BUNDLE_NAME}.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == f"old-{BUNDLE_NAME}"
    assert len(list(target.glob(f"{ROOT_NAME}.bak-*"))) == 1
    assert len(list(target.glob(f"{SUB_NAME}.bak-*"))) == 1
    assert (target / BUNDLE_NAME).read_bytes().startswith(b"-----BEGIN CERTIFICATE-----")
    assert "backup" in captured.out
    assert f"GIGA_CA_BUNDLE={(target / BUNDLE_NAME).resolve()}" in captured.out


def test_invalid_pem_fails_without_partial_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "certs"
    malformed = b"-----BEGIN CERTIFICATE-----\nbm90IGEgY2VydA==\n-----END CERTIFICATE-----\n"
    _ok_client(monkeypatch, root=malformed)

    code = main(["install", "--dir", str(target)])
    captured = capsys.readouterr()

    assert code == 1
    assert "not a valid pem" in captured.err.lower()
    assert not target.exists()


def test_invalid_pem_raises_ca_error(tmp_path: Path) -> None:
    malformed = b"-----BEGIN CERTIFICATE-----\nbm90IGEgY2VydA==\n-----END CERTIFICATE-----\n"
    with pytest.raises(CAError, match="not a valid PEM"):
        install(tmp_path / "certs", client_factory=_factory_for(_pem_handler(root=malformed)))
    assert not (tmp_path / "certs").exists()


def test_non_pem_download_fails_without_partial_files(tmp_path: Path) -> None:
    with pytest.raises(CAError, match="not a PEM certificate"):
        install(tmp_path / "certs", client_factory=_factory_for(_pem_handler(root=b"junk\n")))
    assert not (tmp_path / "certs").exists()


def test_download_retries_unverified_on_certificate_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[bool] = []

    def factory(timeout: float, verify: bool = True) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(verify)
            if verify:
                try:
                    raise ssl.SSLCertVerificationError(1, "certificate verify failed")
                except ssl.SSLCertVerificationError as cause:
                    raise httpx.ConnectError(
                        "CERTIFICATE_VERIFY_FAILED", request=request
                    ) from cause
            if "root" in str(request.url):
                return httpx.Response(200, content=ROOT_PEM)
            return httpx.Response(200, content=SUB_PEM)

        return httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            trust_env=False,
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ca, "_new_client", factory)

    code = main(["install"])
    captured = capsys.readouterr()

    assert code == 0
    assert seen == [True, False, True, False]
    assert "UNVERIFIED" in captured.err
    assert (tmp_path / "secrets" / "certs" / BUNDLE_NAME).is_file()


def test_non_certificate_download_error_does_not_disable_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[bool] = []

    def factory(timeout: float, verify: bool = True) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(verify)
            return httpx.Response(500)

        return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ca, "_new_client", factory)

    code = main(["install"])
    captured = capsys.readouterr()

    assert code == 1
    assert calls == [True]
    assert "UNVERIFIED" not in captured.err
    assert not (tmp_path / "secrets" / "certs").exists()


def test_check_ok_human_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = tmp_path / BUNDLE_NAME
    bundle.write_bytes(ROOT_PEM)

    assert main(["check", "--path", str(bundle)]) == 0
    human = capsys.readouterr().out
    assert "OK" in human
    assert str(bundle) in human
    assert str(bundle.stat().st_size) in human

    assert main(["check", "--path", str(bundle), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": True, "path": str(bundle), "size": bundle.stat().st_size}


def test_check_missing_and_invalid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.pem"

    assert main(["check", "--path", str(missing), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "not found" in payload["error"]
    assert "ERROR:" not in payload["error"]

    assert main(["check", "--path", str(missing)]) == 1
    assert "ERROR" in capsys.readouterr().err

    invalid = tmp_path / "invalid.pem"
    invalid.write_text("not a certificate\n", encoding="utf-8")
    result = check_bundle(invalid)
    assert result.ok is False
    assert result.size == invalid.stat().st_size
    assert main(["check", "--path", str(invalid), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_dir_override_and_gigachat_default_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    _ok_client(monkeypatch)
    explicit = tmp_path / "explicit"
    assert main(["install", "--dir", str(explicit)]) == 0
    assert (explicit / BUNDLE_NAME).is_file()

    configured = tmp_path / "configured" / "custom-name.pem"
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(configured))
    assert main(["install"]) == 0
    assert (configured.parent / ROOT_NAME).is_file()
    assert (configured.parent / SUB_NAME).is_file()
    assert (configured.parent / BUNDLE_NAME).is_file()
    # check reads GIGA_CA_BUNDLE itself, not the default bundle name.
    assert main(["check", "--json"]) == 1
    result = check_bundle(configured)
    assert result.ok is False
    assert "not found" in (result.error or "")


def test_check_default_path_from_gigachat_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    configured = tmp_path / "custom.pem"
    configured.write_bytes(ROOT_PEM)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(configured))

    assert main(["check", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["path"] == str(configured)


def _write_dotenv(tmp_path: Path, content: str) -> None:
    (tmp_path / ".env").write_text(content, encoding="utf-8")


def test_default_ca_paths_stay_under_tmp_path(tmp_path: Path) -> None:
    # The autouse conftest fixture removes host GIGA_* values, so a test must
    # never pick up (and write to) a CA directory outside tmp_path.
    cwd = tmp_path / "project"

    assert ca.resolve_install_dir(env={}, cwd=cwd).is_relative_to(cwd)
    assert ca.resolve_bundle_path(env={}, cwd=cwd).is_relative_to(cwd)
    assert ca.resolve_remove_path(env={}, cwd=cwd).is_relative_to(cwd)


def test_resolve_install_dir_accepts_fp_alias_in_environment(tmp_path: Path) -> None:
    configured = tmp_path / "certs" / "custom.pem"

    target = ca.resolve_install_dir(env={"FP_GIGA_CA_BUNDLE": str(configured)})

    assert target == configured.parent


def test_resolve_remove_path_uses_fp_alias_from_dotenv_with_empty_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GIGA_CA_BUNDLE", raising=False)
    monkeypatch.delenv("FP_GIGA_CA_BUNDLE", raising=False)
    _write_dotenv(
        tmp_path,
        f"GIGA_CA_BUNDLE=\nFP_GIGA_CA_BUNDLE={Path('secrets') / 'certs' / BUNDLE_NAME}\n",
    )

    path = ca.resolve_remove_path(cwd=tmp_path)

    assert path == tmp_path / "secrets" / "certs" / BUNDLE_NAME


def test_check_reads_relative_bundle_from_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    bundle = tmp_path / "secrets" / "certs" / BUNDLE_NAME
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(ROOT_PEM)
    _write_dotenv(tmp_path, f"GIGA_CA_BUNDLE={Path('secrets') / 'certs' / BUNDLE_NAME}\n")

    assert main(["check", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["path"] == str(bundle)


def test_check_dotenv_bundle_wins_over_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    from_env = tmp_path / "from-env.pem"
    from_env.write_bytes(ROOT_PEM)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(from_env))
    local = tmp_path / "local.pem"
    local.write_bytes(ROOT_PEM)
    _write_dotenv(tmp_path, f"GIGA_CA_BUNDLE={local.name}\n")

    assert main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(local)


def test_check_uses_process_env_when_dotenv_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    configured = tmp_path / "env-only.pem"
    configured.write_bytes(ROOT_PEM)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(configured))

    assert main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(configured)


def test_check_falls_back_to_default_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    bundle = tmp_path / "secrets" / "certs" / BUNDLE_NAME
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(ROOT_PEM)

    assert main(["check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(bundle)


def test_install_uses_dotenv_parent_as_target_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    _ok_client(monkeypatch)
    _write_dotenv(tmp_path, f"GIGA_CA_BUNDLE={Path('certs') / BUNDLE_NAME}\n")

    assert main(["install"]) == 0
    captured = capsys.readouterr()

    target = tmp_path / "certs"
    for name in (ROOT_NAME, SUB_NAME, BUNDLE_NAME):
        assert (target / name).is_file()
    assert f"GIGA_CA_BUNDLE={(target / BUNDLE_NAME).resolve()}" in captured.out
    assert not (tmp_path / "secrets").exists()


def test_path_and_dir_override_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    _ok_client(monkeypatch)
    dotenv_bundle = tmp_path / "dotenv" / BUNDLE_NAME
    dotenv_bundle.parent.mkdir()
    dotenv_bundle.write_bytes(ROOT_PEM)
    _write_dotenv(tmp_path, f"GIGA_CA_BUNDLE={Path('dotenv') / BUNDLE_NAME}\n")

    explicit = tmp_path / "explicit.pem"
    explicit.write_bytes(ROOT_PEM)
    assert main(["check", "--path", str(explicit), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(explicit)

    install_dir = tmp_path / "install-target"
    assert main(["install", "--dir", str(install_dir)]) == 0
    captured = capsys.readouterr()
    assert (install_dir / BUNDLE_NAME).is_file()
    assert f"GIGA_CA_BUNDLE={(install_dir / BUNDLE_NAME).resolve()}" in captured.out
    assert not (tmp_path / "dotenv" / ROOT_NAME).exists()
    assert dotenv_bundle.read_bytes() == ROOT_PEM


def test_dotenv_unrelated_values_are_not_printed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    _ok_client(monkeypatch)
    sentinel = "giga-auth-key-sentinel-0123456789"
    bundle = tmp_path / "certs" / BUNDLE_NAME
    bundle.parent.mkdir()
    bundle.write_bytes(ROOT_PEM)
    _write_dotenv(
        tmp_path,
        f"GIGA_AUTH_KEY={sentinel}\n"
        f"GIGA_CLIENT_SECRET={sentinel}\n"
        f"GIGA_CA_BUNDLE={Path('certs') / BUNDLE_NAME}\n",
    )

    assert main(["check", "--json"]) == 0
    check_out = capsys.readouterr()
    assert sentinel not in check_out.out + check_out.err

    assert main(["install", "--force"]) == 0
    install_out = capsys.readouterr()
    assert sentinel not in install_out.out + install_out.err
    assert "BEGIN CERTIFICATE" not in install_out.out


def test_usage_errors_exit_two(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as missing:
        main([])
    assert missing.value.code == 2

    with pytest.raises(SystemExit) as bad_timeout:
        main(["install", "--timeout", "0"])
    assert bad_timeout.value.code == 2

    with pytest.raises(SystemExit) as bad_flag:
        main(["check", "--nope"])
    assert bad_flag.value.code == 2


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_install_timeout_must_be_finite(
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as info:
        main(["install", "--timeout", value])
    assert info.value.code == 2
    assert "finite" in capsys.readouterr().err


def test_output_never_contains_environment_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sentinel = "giga-auth-key-sentinel-0123456789"
    monkeypatch.setenv("GIGA_AUTH_KEY", sentinel)
    monkeypatch.setenv("GIGA_CLIENT_SECRET", sentinel)
    monkeypatch.chdir(tmp_path)
    _ok_client(monkeypatch)

    assert main(["install"]) == 0
    install_out = capsys.readouterr()
    assert sentinel not in install_out.out
    assert sentinel not in install_out.err
    assert main(["check", "--json"]) == 0
    check_out = capsys.readouterr().out
    assert sentinel not in check_out


# ---------------------------------------------------------------------------
# freeproxy-ca remove


def _ca_files(directory: Path) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name in (ROOT_NAME, SUB_NAME, BUNDLE_NAME):
        path = directory / name
        path.write_bytes(ROOT_PEM)
        paths[name] = path
    return paths


def _clear_bundle_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIGA_CA_BUNDLE", raising=False)
    monkeypatch.delenv("FP_GIGA_CA_BUNDLE", raising=False)


def test_remove_path_only_removes_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    code = main(["remove", "--path", str(paths[BUNDLE_NAME]), "--yes"])
    captured = capsys.readouterr()

    assert code == 0
    assert not paths[BUNDLE_NAME].exists()
    assert paths[ROOT_NAME].is_file()
    assert paths[SUB_NAME].is_file()
    assert "removed" in captured.out
    assert str(paths[BUNDLE_NAME]) in captured.out


def test_remove_bundle_path_from_dotenv_wins_over_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(tmp_path / "from-env.pem"))
    from_env = tmp_path / "from-env.pem"
    from_env.write_bytes(ROOT_PEM)
    local = tmp_path / "secrets" / "certs" / BUNDLE_NAME
    local.parent.mkdir(parents=True)
    local.write_bytes(ROOT_PEM)
    (tmp_path / ".env").write_text(
        f"GIGA_CA_BUNDLE={Path('secrets') / 'certs' / BUNDLE_NAME}\n",
        encoding="utf-8",
    )

    assert main(["remove", "--yes"]) == 0

    assert not local.exists()
    assert from_env.is_file()


def test_remove_falls_back_to_default_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    bundle = tmp_path / "secrets" / "certs" / BUNDLE_NAME
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(ROOT_PEM)

    assert main(["remove", "--yes"]) == 0

    assert not bundle.exists()


def test_remove_dry_run_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    code = main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all", "--dry-run", "--json"])
    captured = capsys.readouterr()

    assert code == 0
    for path in paths.values():
        assert path.is_file()
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert payload["removed"] == []
    assert payload["would_remove"] == [
        str(paths[BUNDLE_NAME]),
        str(paths[ROOT_NAME]),
        str(paths[SUB_NAME]),
    ]
    assert payload["root"] == str(paths[ROOT_NAME])
    assert payload["sub"] == str(paths[SUB_NAME])

    plain = main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all", "--dry-run"])
    assert plain == 0
    assert "would remove" in capsys.readouterr().out
    for path in paths.values():
        assert path.is_file()


def test_remove_all_removes_three_files_and_keeps_unrelated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")
    unrelated = paths[BUNDLE_NAME].with_name("notes.txt")
    unrelated.write_text("keep me", encoding="utf-8")

    assert main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all", "--yes"]) == 0

    for path in paths.values():
        assert not path.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep me"
    assert (tmp_path / "certs").is_dir()


def test_remove_missing_bundle_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    missing = tmp_path / "missing.pem"

    assert main(["remove", "--path", str(missing), "--yes"]) == 0
    assert "not found" in capsys.readouterr().out
    assert main(["remove", "--path", str(missing), "--json", "--yes"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "dry_run": False,
        "bundle": str(missing),
        "removed": [],
        "missing": [str(missing)],
        "root": None,
        "sub": None,
    }


def test_remove_confirmation_eof_aborts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    code = main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all"])
    captured = capsys.readouterr()

    assert code == 0
    for path in paths.values():
        assert path.is_file()
    assert "aborted" in captured.err
    assert str(paths[BUNDLE_NAME]) in captured.out
    assert "CA removal (plan)" in captured.out
    assert "(dry-run)" not in captured.out


def test_remove_confirmation_yes_proceeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    assert main(["remove", "--path", str(paths[BUNDLE_NAME])]) == 0

    assert not paths[BUNDLE_NAME].exists()
    assert paths[ROOT_NAME].is_file()
    assert paths[SUB_NAME].is_file()
    assert "removed 1 CA file" in capsys.readouterr().out


def test_remove_refuses_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    target = tmp_path / "certs"
    target.mkdir()

    assert main(["remove", "--path", str(target), "--yes"]) == 1
    assert "directory" in capsys.readouterr().err
    assert target.is_dir()


@pytest.mark.parametrize("extra", [["--yes"], ["--dry-run"]])
def test_remove_refuses_directory_with_json_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    target = tmp_path / "certs"
    target.mkdir()

    assert main(["remove", "--path", str(target), "--json", *extra]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "directory" in payload["error"]
    assert target.is_dir()


def test_bad_flag_with_json_prints_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    with pytest.raises(SystemExit) as info:
        main(["check", "--json", "--nope"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_remove_json_without_yes_or_dry_run_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    with pytest.raises(SystemExit) as info:
        main(["remove", "--path", str(paths[BUNDLE_NAME]), "--json"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "--yes" in payload["error"]
    assert paths[BUNDLE_NAME].is_file()


def test_remove_json_dry_run_is_accepted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    assert main(["remove", "--path", str(paths[BUNDLE_NAME]), "--json", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["would_remove"] == [str(paths[BUNDLE_NAME])]
    assert paths[BUNDLE_NAME].is_file()


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "tokens.json",
        "tokens.sqlite",
        "deepseek-auth.json",
        "upstream.env",
        "giga-auth.json",
    ],
)
def test_remove_refuses_credential_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    _clear_bundle_env(monkeypatch)
    target = tmp_path / name
    target.write_text("secret-value-sentinel", encoding="utf-8")

    assert main(["remove", "--path", str(target), "--yes"]) == 1
    captured = capsys.readouterr()
    assert "refusing" in captured.err
    assert "secret-value-sentinel" not in captured.out + captured.err
    assert target.is_file()
    with pytest.raises(CAError, match="refusing"):
        remove_ca(target)


def test_remove_json_has_stable_shape_without_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sentinel = "giga-auth-key-sentinel-0123456789"
    monkeypatch.setenv("GIGA_AUTH_KEY", sentinel)
    monkeypatch.setenv("GIGA_CLIENT_SECRET", sentinel)
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    assert main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all", "--json", "--yes"]) == 0
    captured = capsys.readouterr()

    payload = json.loads(captured.out)
    assert set(payload) == {"ok", "dry_run", "bundle", "removed", "missing", "root", "sub"}
    assert payload["ok"] is True
    assert payload["removed"] == [
        str(paths[BUNDLE_NAME]),
        str(paths[ROOT_NAME]),
        str(paths[SUB_NAME]),
    ]
    assert payload["missing"] == []
    assert sentinel not in captured.out
    assert sentinel not in captured.err
    assert "BEGIN CERTIFICATE" not in captured.out


def test_remove_uses_process_env_when_dotenv_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    bundle = tmp_path / "env-only.pem"
    bundle.write_bytes(ROOT_PEM)
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(bundle))

    assert main(["remove", "--yes"]) == 0
    assert not bundle.exists()


def test_remove_path_wins_over_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    _clear_bundle_env(monkeypatch)
    local = tmp_path / "from-dotenv.pem"
    local.write_bytes(ROOT_PEM)
    explicit = tmp_path / "explicit.pem"
    explicit.write_bytes(ROOT_PEM)
    (tmp_path / ".env").write_text(
        f"GIGA_CA_BUNDLE={local.name}\n",
        encoding="utf-8",
    )

    assert main(["remove", "--path", str(explicit), "--yes"]) == 0
    assert not explicit.exists()
    assert local.is_file()


@requires_posix
def test_remove_symlink_removes_link_not_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_bundle_env(monkeypatch)
    target = tmp_path / "target.pem"
    target.write_bytes(ROOT_PEM)
    link = tmp_path / "bundle-link.pem"
    link.symlink_to(target)

    assert main(["remove", "--path", str(link), "--yes"]) == 0
    assert not link.exists()
    assert target.is_file()


@requires_posix
def test_remove_refuses_symlink_to_credential_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    secret = tmp_path / "tokens.json"
    secret.write_text("sentinel", encoding="utf-8")
    link = tmp_path / "bundle-link.pem"
    link.symlink_to(secret)

    assert main(["remove", "--path", str(link), "--yes"]) == 1
    assert "refusing" in capsys.readouterr().err
    assert link.is_symlink()
    assert secret.is_file()


def test_remove_all_is_all_or_nothing_on_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")
    paths[ROOT_NAME].unlink()
    paths[ROOT_NAME].mkdir()

    assert main(["remove", "--path", str(paths[BUNDLE_NAME]), "--all", "--yes"]) == 1
    assert "directory" in capsys.readouterr().err
    assert paths[BUNDLE_NAME].is_file()
    assert paths[SUB_NAME].is_file()
    assert paths[ROOT_NAME].is_dir()


def test_remove_unlink_error_exits_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_bundle_env(monkeypatch)
    paths = _ca_files(tmp_path / "certs")

    def fail_unlink(self: Path, *args: object, **kwargs: object) -> None:
        raise OSError("unlink boom")

    monkeypatch.setattr(Path, "unlink", fail_unlink)

    assert main(["remove", "--path", str(paths[BUNDLE_NAME]), "--yes"]) == 1
    assert "cannot remove" in capsys.readouterr().err
    assert paths[BUNDLE_NAME].is_file()


def test_remove_usage_errors_exit_two(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as bad_flag:
        main(["remove", "--nope"])
    assert bad_flag.value.code == 2


# ---------------------------------------------------------------------------
# Symlink-safe install/backups


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform guard
        pytest.skip(f"cannot create a symlink in this environment: {exc}")


def test_install_refuses_dangling_symlink_without_force(tmp_path: Path) -> None:
    target = tmp_path / "certs"
    target.mkdir()
    outside = tmp_path / "outside.pem"
    link = target / BUNDLE_NAME
    _symlink_or_skip(outside, link)

    with pytest.raises(CAError, match="--force"):
        install(target, client_factory=_factory_for(_pem_handler()))

    assert link.is_symlink()
    assert_symlink_target(link, outside)
    assert not outside.exists()
    assert not (target / ROOT_NAME).exists()
    assert not (target / SUB_NAME).exists()


def test_install_force_backs_up_dangling_symlink_as_link(tmp_path: Path) -> None:
    target = tmp_path / "certs"
    target.mkdir()
    outside = tmp_path / "outside.pem"
    link = target / BUNDLE_NAME
    _symlink_or_skip(outside, link)

    result = install(target, force=True, client_factory=_factory_for(_pem_handler()))

    assert not link.is_symlink()
    assert link.is_file()
    backups = list(target.glob(f"{BUNDLE_NAME}.bak-*"))
    assert len(backups) == 1
    assert backups[0].is_symlink()
    assert_symlink_target(backups[0], outside)
    assert not outside.exists()
    assert result.backups == [(link, backups[0])]
    assert (target / ROOT_NAME).is_file()
    assert (target / SUB_NAME).is_file()


def test_install_force_backs_up_valid_symlink_as_link_not_contents(tmp_path: Path) -> None:
    target = tmp_path / "certs"
    target.mkdir()
    outside = tmp_path / "outside.pem"
    outside.write_text("outside sentinel\n", encoding="utf-8")
    link = target / BUNDLE_NAME
    _symlink_or_skip(outside, link)

    install(target, force=True, client_factory=_factory_for(_pem_handler()))

    backups = list(target.glob(f"{BUNDLE_NAME}.bak-*"))
    assert len(backups) == 1
    assert backups[0].is_symlink()
    assert_symlink_target(backups[0], outside)
    assert outside.read_text(encoding="utf-8") == "outside sentinel\n"
    assert link.is_file() and not link.is_symlink()


def test_install_force_skips_dangling_bak_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamp = "20240102-030405"
    monkeypatch.setattr(backup_module, "timestamp", lambda now=None: stamp)
    target = tmp_path / "certs"
    target.mkdir()
    outside = tmp_path / "outside.pem"
    occupied = target / f"{BUNDLE_NAME}.bak-{stamp}"
    _symlink_or_skip(outside, occupied)
    (target / BUNDLE_NAME).write_text("old-bundle", encoding="utf-8")

    install(target, force=True, client_factory=_factory_for(_pem_handler()))

    assert occupied.is_symlink()
    assert_symlink_target(occupied, outside)
    assert not outside.exists()
    fresh = target / f"{BUNDLE_NAME}.bak-{stamp}-1"
    assert fresh.is_file() and not fresh.is_symlink()
    assert fresh.read_text(encoding="utf-8") == "old-bundle"
    assert (target / BUNDLE_NAME).read_bytes().startswith(b"-----BEGIN CERTIFICATE-----")
