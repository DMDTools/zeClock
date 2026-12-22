"""ZeDMD backend using libzedmd via ctypes.

Simple reconnection strategy:
- On stream error from libzedmd → immediately mark as disconnected
- Stop sending frames, close the instance
- Wait with exponential backoff, then reconnect fresh
"""

import ctypes
import logging
import platform
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image

from ..overlay import colorize_grayscale
from .base import DMDBackend

logger = logging.getLogger(__name__)

# Library search path
from ..paths import get_lib_dir  # noqa: E402

LIB_DIR = get_lib_dir()


def _find_library() -> Path:
    """Find the libzedmd shared library on the current platform.

    Searches in ~/.zeclock/lib/ for the platform-appropriate filename.

    Returns:
        Path to the shared library file.

    Raises:
        ImportError: If the library cannot be found or the platform is unsupported.
    """
    system = platform.system()
    names = {
        "Linux": "libzedmd.so",
        "Darwin": "libzedmd.dylib",
        "Windows": "zedmd.dll",
    }
    lib_name = names.get(system)
    if not lib_name:
        raise ImportError(f"Unsupported platform: {system}")

    lib_path = LIB_DIR / lib_name
    if lib_path.exists():
        return lib_path

    raise ImportError(
        f"Cannot find {lib_name}. Searched: {lib_path}. "
        f"Run 'zeclock --bootstrap' to install."
    )


# ctypes callback type matching: void (*)(const char* format, va_list args, const void* userData)
ZEDMD_LOG_CALLBACK = ctypes.CFUNCTYPE(
    None, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p
)


class ZeDMDBackend(DMDBackend):
    """Direct ZeDMD communication via libzedmd ctypes.

    Simple error handling: on any stream error detected via the libzedmd
    log callback, the connection is immediately marked as lost. The main
    loop (clock.py) handles the retry by calling send_frame which returns
    False, triggering the reconnection flow.

    Args:
        wifi_addr: WiFi IP address of the ZeDMD device.
        device: USB serial device path (e.g. /dev/ttyUSB0).
        brightness: Display brightness level (0-15, default 10).
        width: Display width in pixels (default 128).
        height: Display height in pixels (default 32).

    Raises:
        ImportError: If libzedmd shared library cannot be found.
    """

    def __init__(
        self,
        wifi_addr: Optional[str] = None,
        device: Optional[str] = None,
        brightness: int = 10,
        width: int = 128,
        height: int = 32,
    ):
        self._wifi_addr = wifi_addr
        self._device = device
        self._brightness = max(0, min(15, brightness))
        self._width = width
        self._height = height
        self._connected = False
        self._instance: Optional[int] = None

        # Reconnection state
        self._error_logged = False  # avoid spamming the same disconnect message

        # Thread-safe flag: set by log callback on error
        self._stream_error_flag = False
        self._error_lock = threading.Lock()

        # WiFi health check state (periodic HTTP probe)
        import time as _time

        self._last_health_check = _time.monotonic()
        self._health_check_interval = 10.0  # seconds between probes

        # Periodic remote restart of the device (0 = disabled)
        self._restart_interval_s = 0.0
        self._last_restart = _time.monotonic()
        self._reset_requested = False

        # Periodic full-frame refresh (0 = disabled). Over UDP, libzedmd only
        # sends the zones that changed, and a lost packet is never resent:
        # the panel keeps stale pixels (ghost trails). Any command makes
        # libzedmd send the next frame in full, so we re-send the current
        # brightness on a timer.
        self._full_refresh_interval_s = 2.0
        self._last_full_refresh = _time.monotonic()
        self._force_refresh = False

        # Load library — raises ImportError if not found
        lib_path = _find_library()
        try:
            self._lib = ctypes.CDLL(str(lib_path))
        except OSError as e:
            raise ImportError(f"Failed to load libzedmd from {lib_path}: {e}") from e
        self._setup_ctypes()

        # One callback for the backend's whole life. libzedmd threads may
        # still call it after ZeDMD_Close; freeing it there segfaults.
        self._log_callback_ref = ZEDMD_LOG_CALLBACK(self._log_callback)

    def _setup_ctypes(self) -> None:
        """Declare ctypes function signatures for the libzedmd C API."""
        lib = self._lib

        lib.ZeDMD_GetInstance.restype = ctypes.c_void_p
        lib.ZeDMD_GetInstance.argtypes = []

        lib.ZeDMD_Open.restype = ctypes.c_bool
        lib.ZeDMD_Open.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_OpenWiFi.restype = ctypes.c_bool
        lib.ZeDMD_OpenWiFi.argtypes = [ctypes.c_void_p, ctypes.c_char_p]

        lib.ZeDMD_Close.restype = None
        lib.ZeDMD_Close.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_SetFrameSize.restype = None
        lib.ZeDMD_SetFrameSize.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_uint16,
        ]

        lib.ZeDMD_SetBrightness.restype = None
        lib.ZeDMD_SetBrightness.argtypes = [ctypes.c_void_p, ctypes.c_uint8]

        lib.ZeDMD_SetDevice.restype = None
        lib.ZeDMD_SetDevice.argtypes = [ctypes.c_void_p, ctypes.c_char_p]

        lib.ZeDMD_RenderRgb888.restype = None
        lib.ZeDMD_RenderRgb888.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint8),
        ]

        lib.ZeDMD_GetWidth.restype = ctypes.c_uint16
        lib.ZeDMD_GetWidth.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_GetHeight.restype = ctypes.c_uint16
        lib.ZeDMD_GetHeight.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_GetPanelWidth.restype = ctypes.c_uint16
        lib.ZeDMD_GetPanelWidth.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_GetPanelHeight.restype = ctypes.c_uint16
        lib.ZeDMD_GetPanelHeight.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_EnableUpscaling.restype = None
        lib.ZeDMD_EnableUpscaling.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_DisableUpscaling.restype = None
        lib.ZeDMD_DisableUpscaling.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_ClearScreen.restype = None
        lib.ZeDMD_ClearScreen.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_Reset.restype = None
        lib.ZeDMD_Reset.argtypes = [ctypes.c_void_p]

        lib.ZeDMD_SetLogCallback.restype = None
        lib.ZeDMD_SetLogCallback.argtypes = [
            ctypes.c_void_p,
            ZEDMD_LOG_CALLBACK,
            ctypes.c_void_p,
        ]

        lib.ZeDMD_FormatLogMessage.restype = ctypes.c_char_p
        lib.ZeDMD_FormatLogMessage.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]

    def _log_callback(
        self,
        fmt: Optional[bytes],
        args: Optional[ctypes.c_void_p],
        user_data: Optional[ctypes.c_void_p],
    ) -> None:
        """Callback invoked by libzedmd on its internal thread.

        On stream error: immediately set the error flag so send_frame
        stops sending. All other log messages are forwarded to Python logging.

        Note: This runs on a C thread — logging may fail if colorama's
        StreamWrapper is active. All operations are wrapped in try/except.
        """
        try:
            # Decode message
            msg: Optional[str] = None
            try:
                formatted = self._lib.ZeDMD_FormatLogMessage(fmt, args, user_data)
                if formatted:
                    msg = formatted.decode("utf-8", errors="replace")
            except Exception:
                pass
            if not msg and fmt:
                try:
                    msg = fmt.decode("utf-8", errors="replace")
                except Exception:
                    return
            if not msg:
                return

            # Check for stream errors — immediately flag disconnect
            stream_error_patterns = (
                "StreamBytes failed",
                "libserialport error",
                "TCP stream error",
                "UDP stream error",
            )
            if any(pattern in msg for pattern in stream_error_patterns):
                with self._error_lock:
                    self._stream_error_flag = True
                # Only log the first error, not the flood
                if not self._error_logged:
                    logger.warning("🔧 libzedmd: %s", msg)
                return

            # Non-error messages
            logger.debug("🔧 libzedmd: %s", msg)
        except Exception:
            # Swallow all exceptions — this runs on a C thread and must not crash
            pass

    def set_restart_interval(self, hours: float) -> None:
        """Enable a periodic remote restart of the ZeDMD.

        Args:
            hours: Hours between restarts. 0 (or negative) disables it.
        """
        self._restart_interval_s = max(0.0, hours) * 3600.0
        self._last_restart = time.monotonic()

    def set_brightness(self, level: int) -> None:
        """Set the hardware brightness and remember it.

        The value is reused on reconnect and by the periodic full refresh.

        Args:
            level: Brightness 0-15.
        """
        self._brightness = max(0, min(15, int(level)))
        if self._instance:
            self._lib.ZeDMD_SetBrightness(self._instance, self._brightness)

    def set_full_refresh_interval(self, seconds: float) -> None:
        """Set how often the whole frame is re-sent (0 disables it).

        Args:
            seconds: Seconds between full-frame refreshes.
        """
        self._full_refresh_interval_s = max(0.0, seconds)

    def force_full_refresh(self) -> None:
        """Re-send the whole next frame (e.g. when the displayed plugin changes)."""
        self._force_refresh = True

    def request_reset(self) -> None:
        """Ask for a ZeDMD reboot on the next frame (thread-safe, non-blocking)."""
        self._reset_requested = True

    def reset_device(self) -> bool:
        """Ask the ZeDMD firmware to reboot, then drop the connection.

        Sends the libzedmd reset command (works over USB and WiFi). The
        backend is marked disconnected so the main loop reconnects once
        the device has booted again.

        Returns:
            True if the reset command was sent.
        """
        if not self._instance:
            return False
        try:
            self._lib.ZeDMD_Reset(self._instance)
            time.sleep(0.5)  # let the command leave the send queue
        except (OSError, ctypes.ArgumentError) as e:
            logger.warning("ZeDMD reset failed: %s", e)
            return False
        finally:
            self._last_restart = time.monotonic()
            self._connected = False
            self._close_instance()
        logger.info("ZeDMD reset command sent -- device is rebooting")
        return True

    @property
    def connected(self) -> bool:
        """Whether the backend is currently connected to a display."""
        return self._connected

    @property
    def width(self) -> int:
        """Display width in pixels (may be updated after connect via auto-detection)."""
        return self._width

    @property
    def height(self) -> int:
        """Display height in pixels (may be updated after connect via auto-detection)."""
        return self._height

    @property
    def is_hd(self) -> bool:
        """Whether the connected display is HD (256x64) resolution."""
        return self._width >= 256 and self._height >= 64

    def connect(self) -> bool:
        """Establish connection to the ZeDMD display.

        Creates a fresh instance, registers the log callback, connects
        via WiFi or USB, configures frame size and brightness.

        Returns:
            True if connection was established successfully, False otherwise.
        """
        # Clean slate
        with self._error_lock:
            self._stream_error_flag = False
        self._error_logged = False

        self._instance = self._lib.ZeDMD_GetInstance()
        if not self._instance:
            logger.error("Failed to create ZeDMD instance")
            return False

        # Register log callback for error detection
        self._lib.ZeDMD_SetLogCallback(self._instance, self._log_callback_ref, None)

        # Connect via WiFi or USB
        if self._wifi_addr:
            logger.info("Connecting to ZeDMD via WiFi (host=%s)...", self._wifi_addr)
            ok = self._lib.ZeDMD_OpenWiFi(self._instance, self._wifi_addr.encode())
        elif self._device:
            logger.info("Connecting to ZeDMD via USB (device=%s)...", self._device)
            self._lib.ZeDMD_SetDevice(self._instance, self._device.encode())
            ok = self._lib.ZeDMD_Open(self._instance)
        else:
            logger.info("Connecting to ZeDMD via USB (auto-detect)...")
            ok = self._lib.ZeDMD_Open(self._instance)

        if not ok:
            if self._wifi_addr:
                logger.warning("Failed to connect to ZeDMD at %s", self._wifi_addr)
            else:
                logger.warning("Failed to connect to ZeDMD via USB")
            self._instance = None
            return False

        # Auto-detect display resolution from hardware panel dimensions
        panel_width = self._lib.ZeDMD_GetPanelWidth(self._instance)
        panel_height = self._lib.ZeDMD_GetPanelHeight(self._instance)
        if panel_width > 0 and panel_height > 0:
            if panel_width != self._width or panel_height != self._height:
                logger.info(
                    "ZeDMD panel is %dx%d (configured: %dx%d) — adapting",
                    panel_width,
                    panel_height,
                    self._width,
                    self._height,
                )
                self._width = panel_width
                self._height = panel_height

        # Configure display
        self._lib.ZeDMD_SetFrameSize(self._instance, self._width, self._height)
        self._lib.ZeDMD_EnableUpscaling(self._instance)
        self._lib.ZeDMD_SetBrightness(self._instance, self._brightness)
        logger.info("💡 Brightness: initial %d/15", self._brightness)

        self._connected = True
        logger.info("ZeDMD connected successfully (%dx%d)", self._width, self._height)
        return True

    def send_frame(
        self,
        image: Image.Image,
        buffered: bool = True,
        color: Tuple[int, int, int] = (255, 128, 0),
    ) -> bool:
        """Send a frame to the ZeDMD display.

        If a stream error was detected (via log callback), immediately
        marks as disconnected, closes the instance, and returns False.
        The caller (clock.py main loop) handles the wait and retry.

        For WiFi connections, periodically probes the device via HTTP
        to detect silent disconnections (UDP sends won't fail on their own).

        Args:
            image: PIL Image to send (any mode, will be converted to RGB).
            buffered: Unused, kept for interface compatibility.
            color: RGB color tuple for grayscale colorization.

        Returns:
            True if the frame was sent successfully, False if disconnected.
        """
        if not self._connected or not self._instance:
            return False

        # Check if log callback flagged a stream error
        with self._error_lock:
            has_error = self._stream_error_flag

        if has_error:
            if not self._error_logged:
                logger.warning("ZeDMD connection lost — closing instance")
                self._error_logged = True
            self._connected = False
            # Close the dead instance (best effort, may fail)
            self._close_instance()
            return False

        # Remote-requested or periodic preventive restart
        # (the device gets slow after a long uptime)
        if self._reset_requested:
            self._reset_requested = False
            logger.info("ZeDMD restart requested remotely")
            self.reset_device()
            return False
        if (
            self._restart_interval_s > 0
            and time.monotonic() - self._last_restart >= self._restart_interval_s
        ):
            logger.info(
                "Periodic ZeDMD restart (every %.1fh)", self._restart_interval_s / 3600
            )
            self.reset_device()
            return False

        # WiFi health check: probe device every ~10s to detect silent loss
        if self._wifi_addr:
            now = time.monotonic()
            if now - self._last_health_check >= self._health_check_interval:
                self._last_health_check = now
                if not self._probe_device():
                    logger.warning(
                        "ZeDMD health check failed (host=%s) — marking disconnected",
                        self._wifi_addr,
                    )
                    self._connected = False
                    self._close_instance()
                    return False

        # Periodic full-frame refresh to wipe stale zones (ghost pixels)
        now = time.monotonic()
        timer_due = (
            self._full_refresh_interval_s > 0
            and now - self._last_full_refresh >= self._full_refresh_interval_s
        )
        if self._force_refresh or timer_due:
            self._force_refresh = False
            self._last_full_refresh = now
            try:
                self._lib.ZeDMD_SetBrightness(self._instance, self._brightness)
            except (OSError, ctypes.ArgumentError):
                pass

        # Colorize grayscale if needed
        if image.mode != "RGB":
            image = colorize_grayscale(image, color)

        # Resize frame if it doesn't match display resolution
        if image.size != (self._width, self._height):
            image = image.resize((self._width, self._height), Image.Resampling.NEAREST)

        # Send RGB888 directly
        try:
            rgb_data = image.tobytes()
            frame_array = (ctypes.c_uint8 * len(rgb_data)).from_buffer_copy(rgb_data)
            self._lib.ZeDMD_RenderRgb888(self._instance, frame_array)
        except (OSError, ctypes.ArgumentError) as e:
            logger.warning("ZeDMD render error: %s — closing instance", e)
            self._connected = False
            self._close_instance()
            return False

        return True

    def _probe_device(self) -> bool:
        """Quick HTTP probe to check if the ZeDMD is still reachable.

        Returns True if the device responds, False otherwise.
        Uses a very short timeout (2s) to avoid blocking the render loop.
        """
        import urllib.request

        try:
            req = urllib.request.Request(
                f"http://{self._wifi_addr}/get_version",
                headers={"User-Agent": "zeClock"},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                resp.read()
            return True
        except Exception:
            return False

    def _close_instance(self) -> None:
        """Close the current ZeDMD instance (best effort).

        After a connection loss, ZeDMD_Close may hang or crash because
        the internal thread is stuck. We attempt it with a short timeout
        mindset but accept that it may not fully clean up.
        """
        if self._instance:
            try:
                self._lib.ZeDMD_Close(self._instance)
            except (OSError, ctypes.ArgumentError):
                pass
        self._instance = None

    def disconnect(self) -> None:
        """Close the connection to the ZeDMD display.

        Calls ClearScreen before closing so the display goes dark
        instead of showing the ZeDMD idle animation.
        """
        if self._connected and self._instance:
            try:
                self._lib.ZeDMD_ClearScreen(self._instance)
            except (OSError, ctypes.ArgumentError):
                pass  # Best effort
        self._connected = False
        self._close_instance()
