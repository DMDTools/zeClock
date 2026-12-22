"""Tests for ZeDMD remote / periodic restart and its config option."""

import time
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from zeclock.backend_config import load_config
from zeclock.backends.zedmd import ZeDMDBackend


def _make_backend() -> ZeDMDBackend:
    """Build a ZeDMDBackend with a fake libzedmd, already 'connected'."""
    backend = ZeDMDBackend.__new__(ZeDMDBackend)
    backend._wifi_addr = None
    backend._device = None
    backend._width = 128
    backend._height = 32
    backend._connected = True
    backend._instance = 1234
    backend._error_logged = False
    backend._stream_error_flag = False
    import threading

    backend._error_lock = threading.Lock()
    backend._last_health_check = time.monotonic()
    backend._health_check_interval = 10.0
    backend._restart_interval_s = 0.0
    backend._last_restart = time.monotonic()
    backend._reset_requested = False
    backend._brightness = 10
    backend._full_refresh_interval_s = 0.0
    backend._last_full_refresh = time.monotonic()
    backend._force_refresh = False
    backend._lib = MagicMock()
    backend._log_callback_ref = object()
    return backend


def _frame() -> Image.Image:
    return Image.new("RGB", (128, 32))


def test_reset_device_sends_reset_and_disconnects(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    backend = _make_backend()

    assert backend.reset_device() is True
    backend._lib.ZeDMD_Reset.assert_called_once_with(1234)
    backend._lib.ZeDMD_Close.assert_called_once_with(1234)
    assert backend.connected is False
    # The callback must survive close: libzedmd threads may still call it
    assert backend._log_callback_ref is not None


def test_request_reset_runs_on_next_frame(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    backend = _make_backend()

    assert backend.send_frame(_frame()) is True
    backend.request_reset()
    assert backend.send_frame(_frame()) is False
    backend._lib.ZeDMD_Reset.assert_called_once()
    assert backend._reset_requested is False


def test_periodic_restart_fires_after_interval(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    backend = _make_backend()
    backend.set_restart_interval(1.0)

    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_Reset.assert_not_called()

    backend._last_restart -= 3601
    assert backend.send_frame(_frame()) is False
    backend._lib.ZeDMD_Reset.assert_called_once()


def test_periodic_restart_disabled_by_default():
    backend = _make_backend()
    backend._last_restart -= 10 * 24 * 3600
    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_Reset.assert_not_called()


def test_config_restart_interval(tmp_path: Path):
    ini = tmp_path / "zeclock.ini"
    ini.write_text("[zedmd]\nrestart_interval_hours = 12\n")
    assert load_config(config_path=ini).restart_interval_hours == 12.0


def test_config_restart_interval_invalid(tmp_path: Path):
    ini = tmp_path / "zeclock.ini"
    ini.write_text("[zedmd]\nrestart_interval_hours = abc\n")
    assert load_config(config_path=ini).restart_interval_hours == 0.0


def test_full_refresh_resends_brightness_after_interval():
    backend = _make_backend()
    backend._brightness = 7
    backend._full_refresh_interval_s = 2.0
    backend._last_full_refresh = time.monotonic()

    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_SetBrightness.assert_not_called()

    backend._last_full_refresh -= 3
    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_SetBrightness.assert_called_once_with(1234, 7)


def test_full_refresh_disabled():
    backend = _make_backend()
    backend._brightness = 7
    backend._full_refresh_interval_s = 0.0
    backend._last_full_refresh = 0.0
    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_SetBrightness.assert_not_called()


def test_set_brightness_is_remembered():
    backend = _make_backend()
    backend.set_brightness(20)
    assert backend._brightness == 15
    backend._lib.ZeDMD_SetBrightness.assert_called_once_with(1234, 15)


def test_config_full_refresh_seconds(tmp_path: Path):
    ini = tmp_path / "zeclock.ini"
    ini.write_text("[zedmd]\nfull_refresh_seconds = 5\n")
    assert load_config(config_path=ini).full_refresh_seconds == 5.0
    assert load_config(config_path=tmp_path / "none.ini").full_refresh_seconds == 2.0


def test_force_full_refresh_on_next_frame_even_when_timer_off():
    backend = _make_backend()
    backend._brightness = 7
    backend._full_refresh_interval_s = 0.0
    backend.force_full_refresh()
    assert backend.send_frame(_frame()) is True
    backend._lib.ZeDMD_SetBrightness.assert_called_once_with(1234, 7)
    assert backend.send_frame(_frame()) is True
    assert backend._lib.ZeDMD_SetBrightness.call_count == 1
