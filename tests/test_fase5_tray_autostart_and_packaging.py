"""Automated tests for Fase 5: system tray, autostart, single-instance lock, and packaging."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from host.autostart import get_startup_command, is_autostart_enabled
from host.config import (
    DEFAULT_CLIENT_DIST_DIR,
    HostSettings,
    get_app_data_dir,
    get_base_dir,
    get_logs_dir,
)
from host.pairing import PairingManager
from host.single_instance import SingleInstanceLock
from host.tray import SystemTrayApp, create_fallback_icon_image, load_tray_icon_image


def test_config_paths_and_directories() -> None:
    base_dir = get_base_dir()
    assert base_dir.is_dir()
    assert (base_dir / "host").is_dir()
    assert (base_dir / "assets").is_dir()

    app_data = get_app_data_dir()
    assert app_data.is_dir()
    assert "PCMediaControl" in str(app_data) or ".pcmediacontrol" in str(app_data)

    logs_dir = get_logs_dir()
    assert logs_dir.is_dir()
    assert logs_dir.parent == app_data

    assert DEFAULT_CLIENT_DIST_DIR.name == "dist"
    assert DEFAULT_CLIENT_DIST_DIR.parent.name == "client"


def test_autostart_command_generation() -> None:
    import shlex

    from host.__main__ import build_arg_parser

    cmd = get_startup_command()
    assert isinstance(cmd, str)
    assert "--lan" in cmd
    assert "--tray" in cmd

    # Ensure every flag written to Windows Registry Run parses cleanly in host.__main__
    tokens = shlex.split(cmd, posix=False)
    cli_args = tokens[1:]
    if cli_args[:2] == ["-m", "host"]:
        cli_args = cli_args[2:]
    parsed = build_arg_parser().parse_args(cli_args)
    assert parsed.lan is True
    assert parsed.no_tray is False

    parsed_no_tray = build_arg_parser().parse_args(["--lan", "--no-tray"])
    assert parsed_no_tray.no_tray is True

    # is_autostart_enabled should query winreg safely without crashing
    enabled = is_autostart_enabled()
    assert isinstance(enabled, bool)


def test_resolve_startup_lan_ip_waits_for_wifi_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure boot-time startup retries briefly while Wi-Fi is still obtaining an IPv4."""
    from host import __main__ as host_main
    from host.network import LanInterface

    wifi = LanInterface(name="Wi-Fi", ip="192.168.15.65", is_virtual=False, is_private=True)
    calls = 0

    def fake_list() -> list[LanInterface]:
        nonlocal calls
        calls += 1
        return [] if calls < 3 else [wifi]

    def fake_resolve(
        interfaces: list[LanInterface] | None = None,
        override_ip: str | None = None,
    ) -> tuple[str, list[LanInterface]]:
        del override_ip
        if not interfaces:
            return "127.0.0.1", []
        return interfaces[0].ip, list(interfaces)

    monkeypatch.setattr(host_main, "list_lan_interfaces", fake_list)
    monkeypatch.setattr(host_main, "resolve_primary_lan_ip", fake_resolve)
    lan_ip, candidates = host_main._resolve_startup_lan_ip(
        override_ip=None,
        max_wait_sec=1.0,
        poll_sec=0.01,
    )
    assert lan_ip == "192.168.15.65"
    assert len(candidates) == 1
    assert calls == 3


def test_single_instance_lock_mutex() -> None:
    test_mutex_name = f"Global\\PCMediaControl_TestMutex_{os.getpid()}"
    lock1 = SingleInstanceLock(mutex_name=test_mutex_name)
    lock2 = SingleInstanceLock(mutex_name=test_mutex_name)

    try:
        # First acquisition should succeed
        assert lock1.acquire() is True
        assert lock1.is_already_running is False

        # Second acquisition on the same mutex must fail
        assert lock2.acquire() is False
        assert lock2.is_already_running is True

        # Releasing the first lock allows subsequent acquisition
        lock1.release()
        lock3 = SingleInstanceLock(mutex_name=test_mutex_name)
        assert lock3.acquire() is True
        lock3.release()
    finally:
        lock1.release()
        lock2.release()


def test_tray_icon_loader_and_fallback() -> None:
    # 1. Fallback in-memory image
    fallback_img = create_fallback_icon_image(size=48)
    assert fallback_img.size == (48, 48)
    assert fallback_img.mode == "RGBA"

    # 2. Disk icon loaded from assets
    disk_img = load_tray_icon_image()
    assert disk_img.size[0] > 0
    assert disk_img.size[1] > 0


def test_system_tray_menu_structure() -> None:
    settings = HostSettings(
        port=8765,
        lan_mode=True,
        lan_ip="192.168.1.50",
    )
    pairing_mgr = PairingManager()
    exit_called = False

    def on_exit() -> None:
        nonlocal exit_called
        exit_called = True

    tray = SystemTrayApp(
        settings=settings,
        pairing_manager=pairing_mgr,
        on_exit=on_exit,
    )

    menu = tray._build_menu()
    menu_items = list(menu.items)
    item_texts = [str(item.text) for item in menu_items if hasattr(item, "text")]

    # Verify key menu items are present
    assert any("Status: Ativo na LAN" in t for t in item_texts)
    assert any("Parear Celular (QR Code)" in t for t in item_texts)
    assert any("Abrir Central de Mídia" in t for t in item_texts)
    assert any("Dispositivos Pareados" in t for t in item_texts)
    assert any("Iniciar com o Windows" in t for t in item_texts)
    assert any("Abrir pasta da extensão" in t for t in item_texts)
    assert any("Abrir pasta de logs" in t for t in item_texts)
    assert any("Sair" in t for t in item_texts)

    # Test exit callback
    tray._on_exit_clicked(None, None)
    assert exit_called is True


def test_pyinstaller_spec_file_exists_and_bundles_all_assets() -> None:
    spec_path = Path.cwd() / "pc_media_control.spec"
    assert spec_path.is_file()

    content = spec_path.read_text(encoding="utf-8")
    assert "client/dist" in content
    assert "extension" in content
    assert "assets" in content
    assert "pystray" in content
    assert "icon.ico" in content


def test_gui_mode_without_console_stdout_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure host can configure logging and uvicorn without crashing when sys.stdout is None."""
    import uvicorn

    from host.__main__ import setup_logging
    from host.app import create_app
    from host.config import HostSettings

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    # 1. setup_logging must not throw AttributeError
    log_file = setup_logging(console=True)
    assert log_file.is_file()

    # 2. uvicorn.Config with log_config=None must initialize without crashing
    settings = HostSettings(port=8765, host="127.0.0.1", lan_mode=False)
    app = create_app(settings=settings)
    cfg = uvicorn.Config(
        app=app,
        host=settings.host,
        port=settings.port,
        log_config=None,
    )
    server = uvicorn.Server(cfg)
    assert server is not None


def test_extension_sync_to_appdata() -> None:
    """Ensure Chrome extension files are synced to stable %LOCALAPPDATA% directory with LEIA-ME."""
    from host.config import get_installed_extension_dir, sync_installed_extension

    ext_dir = sync_installed_extension()
    assert ext_dir == get_installed_extension_dir()
    assert ext_dir.is_dir()

    manifest_file = ext_dir / "manifest.json"
    assert manifest_file.is_file()

    readme_file = ext_dir / "LEIA-ME.txt"
    assert readme_file.is_file()
    readme_content = readme_file.read_text(encoding="utf-8")
    assert "chrome://extensions" in readme_content
    assert "Modo do desenvolvedor" in readme_content


def test_extension_sync_detects_file_hash_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure sync_installed_extension re-syncs when a file changes even without version bump."""
    from host import config as host_config

    src_root = tmp_path / "src"
    ext_src = src_root / "extension"
    ext_src.mkdir(parents=True)
    (ext_src / "manifest.json").write_text('{"version": "0.2.0"}', encoding="utf-8")
    (ext_src / "content.js").write_text("// updated content", encoding="utf-8")

    tgt_ext = tmp_path / "appdata" / "extension"
    tgt_ext.mkdir(parents=True)
    (tgt_ext / "manifest.json").write_text('{"version": "0.2.0"}', encoding="utf-8")
    (tgt_ext / "content.js").write_text("// stale content", encoding="utf-8")

    monkeypatch.setattr(host_config, "get_base_dir", lambda: src_root)
    monkeypatch.setattr(host_config, "get_installed_extension_dir", lambda: tgt_ext)

    host_config.sync_installed_extension()
    assert (tgt_ext / "content.js").read_text(encoding="utf-8") == "// updated content"
    assert (tgt_ext / "LEIA-ME.txt").is_file()


def test_autostart_helpers_and_status() -> None:
    """Ensure parse_executable_from_command and autostart status behave deterministically."""
    from host.autostart import (
        install_executable_to_app_data,
        parse_executable_from_command,
    )

    # 1. Quoted command parsing
    p1 = parse_executable_from_command(r'"C:\PCMedia\PCMediaControl.exe" --lan')
    assert p1 == Path(r"C:\PCMedia\PCMediaControl.exe")

    # 2. Unquoted command parsing
    p2 = parse_executable_from_command(r"C:\PCMedia\app.exe --tray")
    assert p2 == Path(r"C:\PCMedia\app.exe")

    # 3. Empty command
    assert parse_executable_from_command("") is None

    # 4. install_executable_to_app_data should resolve to a valid path inside app_data_dir
    target_exe = install_executable_to_app_data()
    assert target_exe.name == "PCMediaControl.exe"
    assert "PCMediaControl" in str(target_exe.parent)


def test_open_extension_folder_for_install_selects_in_explorer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure open_extension_folder_for_install copies path and selects it in Explorer."""
    from host import config as host_config

    ext_dir = tmp_path / "PCMediaControl" / "extension"
    ext_dir.mkdir(parents=True)

    copied: list[str] = []
    popen_calls: list[list[str]] = []

    monkeypatch.setattr(
        host_config,
        "copy_text_to_clipboard",
        lambda txt: copied.append(txt) or True,
    )
    monkeypatch.setattr(
        host_config.subprocess,
        "Popen",
        lambda args, **_kw: popen_calls.append(list(args)),
    )

    result = host_config.open_extension_folder_for_install(ext_dir)
    assert result == ext_dir
    assert copied == [str(ext_dir)]
    assert popen_calls == [["explorer.exe", f"/select,{ext_dir}"]]


def test_pair_extension_setup_wizard_and_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure /pair includes the Chrome extension setup card and loopback-only endpoints work."""
    from fastapi.testclient import TestClient

    from host import app as host_app
    from host.app import create_app
    from host.config import DEFAULT_EXTENSION_ID, HostSettings
    from host.pairing import PairingManager

    fake_ext_dir = tmp_path / "PCMediaControl" / "extension"
    fake_ext_dir.mkdir(parents=True)
    monkeypatch.setattr(host_app, "get_installed_extension_dir", lambda: fake_ext_dir)

    opened_calls: list[str] = []

    def _fake_open_ext() -> Path:
        opened_calls.append(str(fake_ext_dir))
        return fake_ext_dir

    monkeypatch.setattr(host_app, "open_extension_folder_for_install", _fake_open_ext)

    app = create_app(
        settings=HostSettings(port=8765, host="127.0.0.1", lan_mode=False),
        pairing_manager=PairingManager(storage_path=tmp_path / "devices.json"),
    )

    loopback_client = TestClient(app)
    non_loop_client = TestClient(app, client=("192.168.1.99", 54321))

    # 1. GET /pair includes the interactive extension section and badge
    r_pair = loopback_client.get("/pair")
    assert r_pair.status_code == 200
    assert 'id="extensao"' in r_pair.text
    assert "chrome://extensions" in r_pair.text
    assert "ext-status-badge" in r_pair.text

    # 2. GET /api/extension/status allowed on loopback, blocked on LAN
    r_status = loopback_client.get("/api/extension/status")
    assert r_status.status_code == 200
    assert r_status.json() == {
        "connected": False,
        "extensionId": DEFAULT_EXTENSION_ID,
        "extensionDir": str(fake_ext_dir),
    }
    assert non_loop_client.get("/api/extension/status").status_code == 403

    # 3. POST /pair/open-extension-dir supports fetch JSON, 303 redirect, and rejects LAN
    r_open_fetch = loopback_client.post(
        "/pair/open-extension-dir",
        headers={"X-Requested-With": "fetch"},
    )
    assert r_open_fetch.status_code == 200
    assert r_open_fetch.json() == {"ok": True, "extensionDir": str(fake_ext_dir)}

    r_open_form = loopback_client.post("/pair/open-extension-dir", follow_redirects=False)
    assert r_open_form.status_code == 303
    assert r_open_form.headers.get("location") == "/pair#extensao"
    assert len(opened_calls) == 2

    assert non_loop_client.post("/pair/open-extension-dir").status_code == 403



