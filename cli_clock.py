#!/usr/bin/env python3
"""
CLI Digital Clock — Terminal clock with Pomodoro, stopwatch, and countdown timer.

Architecture overview
---------------------
ClockConfig   – Frozen dataclass; single source of truth for display settings.
Colors        – ANSI SGR constants (not a class you ever instantiate).
SEGMENTS*     – Pure data; glyph tables are module-level constants, not re-created per call.
TimerState    – Encapsulates ALL pause/resume/elapsed logic in one place.
ResizeWatcher – Owns the SIGWINCH signal and exposes a clean polling API.
Terminal      – Stateless static helpers for low-level I/O (no subprocess).
HyprlandWindow – Resolves and focuses the hosting Hyprland window (including scratchpads).
InputHandler  – Context manager for raw-mode keyboard input.
Renderer      – Composable rendering primitives; queries terminal size once per frame.
Mode functions– Thin orchestrators; contain no timer math and no rendering primitives.
main()        – Parses args, validates eagerly, dispatches to a mode.
"""

import os
import sys
import signal
import select
import termios
import tty
import time
import argparse
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, Tuple

import json
import shutil
import subprocess
import socket

# ---------------------------------------------------------------------------
# Platform guard — checked in main(), NOT at import time.
# Importing this module for unit-testing on any platform is therefore safe.
# ---------------------------------------------------------------------------
_UNIX_SYSTEM: bool = (os.name == "posix")


# ---------------------------------------------------------------------------
# ANSI color constants
# ---------------------------------------------------------------------------
class Colors:
    """ANSI SGR color escape codes.

    Kept as a plain class of string constants rather than StrEnum so that
    the strings can be concatenated directly into f-strings without an
    explicit .value access.  The class is intentionally never instantiated.
    """
    RESET   = "\033[0m"
    DIM     = "\033[2m"
    RED     = "\033[91m"
    GREEN   = "\033[92m"
    YELLOW  = "\033[93m"
    BLUE    = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN    = "\033[96m"
    GRAY    = "\033[90m"
    #WHITE   = "\033[97m"
    WHITE   = "\033[37m"
    BLACK   = "\033[30m"


# ---------------------------------------------------------------------------
# ASCII-art glyph tables — module-level constants, allocated once.
# ---------------------------------------------------------------------------
_GLYPH_ROWS = 4  # Every character is exactly 4 rows tall.

SEGMENTS: dict = {
    "0": ["┌───┐", "│   │", "│   │", "└───┘"],
    "1": ["    ┐", "    │", "    │", "    ┴"],
    "2": ["┌───┐", "    │", "┌───┘", "└───┘"],
    "3": ["┌───┐", "    │", "  ──┤", "└───┘"],
    "4": ["┐   ┐", "└───┤", "    │", "    ┘"],
    "5": ["┌───┐", "└───┐", "┌   │", "└───┘"],
    "6": ["┌───┐", "├───┐", "│   │", "└───┘"],
    "7": ["┌───┐", "    │", "    │", "    ┘"],
    "8": ["┌───┐", "├───┤", "│   │", "└───┘"],
    "9": ["┌───┐", "└───┤", "    │", "    ┘"],
    ":": [" ", "●", "●", " "],
    " ": ["     ", "     ", "     ", "     "],
}

SEGMENTS_BOLD: dict = {
    "0": ["╔═════╗", "║     ║", "║     ║", "╚═════╝"],
    "1": ["      ║", "      ║", "      ║", "      ║"],
    "2": ["╔═════╗", "      ║", "╔═════╝", "╚═════╝"],
    "3": ["╔═════╗", "      ║", " ═════╣", "╚═════╝"],
    "4": ["╗     ║", "║     ║", "╚═════╣", "      ║"],
    "5": ["╔═════╗", "║      ", "╚═════╗", "╚═════╝"],
    "6": ["╔═════╗", "║      ", "╠═════╗", "╚═════╝"],
    "7": ["╔═════╗", "      ║", "      ║", "      ║"],
    "8": ["╔═════╗", "║     ║", "╠═════╣", "╚═════╝"],
    "9": ["╔═════╗", "║     ║", "╚═════╣", "╚═════╝"],
    ":": [" ", "●", "●", " "],
    " ": ["       ", "       ", "       ", "       "],
}

# Progress-bar sizing limits (characters)
_MIN_BAR_LEN = 20
_MAX_BAR_LEN = 100
_BAR_SUFFIX   = 9   # len(" 100.0%]") + len("[") exactly

# Render tick interval (seconds)
_TICK = 0.1


# ---------------------------------------------------------------------------
# Configuration — frozen so it can be passed around without defensive copies.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ClockConfig:
    """Immutable display configuration.

    Frozen prevents accidental mutation after construction and makes the
    object hashable, enabling use as a dict key or set element if needed.
    """
    focus:        bool = False
    bold:         bool = False
    white:        bool = False
    black:        bool = False
    bell_enabled: bool = False

    def resolve_color(self, default: str) -> str:
        """Return the effective ANSI code, honouring any global override."""
        if self.white:
            return Colors.WHITE
        if self.black:
            return Colors.BLACK
        return default


# ---------------------------------------------------------------------------
# Timer state — the ONLY place that owns pause/resume/elapsed arithmetic.
#
# Previously, the pause/resume pattern (paused flag, pause_start, start_time
# adjustment) was copy-pasted verbatim into stopwatch_mode, countdown_timer,
# and pomodoro_mode — three independent implementations of the same FSM.
# Any bug or change needed to be applied three times.  This class fixes that.
# ---------------------------------------------------------------------------
class TimerState:
    """Thread-unsafe but re-entrant timer with pause/resume support.

    Uses time.monotonic() to avoid drift from wall-clock adjustments (NTP,
    DST, etc.).  elapsed_seconds is always a non-negative integer.
    """

    def __init__(self) -> None:
        self._start:       float = time.monotonic()
        self._elapsed:     float = 0.0
        self._paused:      bool  = False
        self._pause_start: float = 0.0

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def elapsed_seconds(self) -> int:
        return int(self._elapsed)

    @property
    def paused(self) -> bool:
        return self._paused

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------

    def update(self) -> None:
        """Advance elapsed time. Call once per render tick."""
        if not self._paused:
            self._elapsed = time.monotonic() - self._start

    def toggle_pause(self) -> None:
        """Pause if running; resume if paused."""
        if self._paused:
            self._start += time.monotonic() - self._pause_start
            self._paused = False
        else:
            self._pause_start = time.monotonic()
            self._paused = True

    def reset(self) -> None:
        """Restart elapsed time from zero (used by stopwatch reset key)."""
        self._start   = time.monotonic()
        self._elapsed = 0.0
        self._paused  = False


# ---------------------------------------------------------------------------
# Terminal — low-level I/O, zero instance state, no subprocess spawning.
# ---------------------------------------------------------------------------
class Terminal:
    """Static helpers for terminal control sequences.

    All methods write raw ANSI/VT100 escape sequences directly to stdout.
    Using os.system('clear') (original code) spawns a child process just to
    write two bytes — this is ~100× slower and unnecessary.
    """

    @staticmethod
    def size() -> Tuple[int, int]:
        """Return (columns, rows). Falls back to (80, 24) on any error."""
        try:
            s = os.get_terminal_size()
            return s.columns, s.lines
        except OSError:
            return 80, 24

    @staticmethod
    def clear() -> None:
        """Erase the entire screen and move cursor to the home position."""
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()

    @staticmethod
    def cursor_home() -> None:
        """Move cursor to (1,1) without erasing — used for in-place redraws."""
        sys.stdout.write("\033[H")

    @staticmethod
    def hide_cursor() -> None:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()

    @staticmethod
    def show_cursor() -> None:
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    @staticmethod
    def ring_bell(times: int = 3, interval: float = 0.15) -> None:
        """Emit BEL characters spaced apart to defeat terminal rate-limiting.

        Most modern terminal emulators ship with the audible bell disabled;
        they display a visual flash instead.  The spacing avoids coalescing.
        """
        for _ in range(times):
            sys.stdout.write("\a")
            sys.stdout.flush()
            time.sleep(interval)


# ---------------------------------------------------------------------------
# HyprlandWindow — resolves and focuses the terminal window under Hyprland.
# ---------------------------------------------------------------------------
class HyprlandWindow:
    """Static helpers to detect and focus the hosting Hyprland window."""

    @staticmethod
    def _hypr_env() -> Optional[dict]:
        """Return an env dict with a verified live HYPRLAND_INSTANCE_SIGNATURE."""
        if not shutil.which("hyprctl"):
            return None

        env = os.environ.copy()
        runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        hypr_dir = os.path.join(runtime_dir, "hypr")

        sig = env.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        if sig and os.path.exists(os.path.join(hypr_dir, sig, ".socket.sock")):
            return env

        # Auto-discover newest live Hyprland socket (fixes foot --server / systemd)
        try:
            candidates = []
            for entry in os.scandir(hypr_dir):
                sock = os.path.join(entry.path, ".socket.sock")
                if entry.is_dir() and os.path.exists(sock):
                    candidates.append((os.path.getmtime(sock), entry.name))
            if candidates:
                candidates.sort(reverse=True)
                env["HYPRLAND_INSTANCE_SIGNATURE"] = candidates[0][1]
                return env
        except OSError:
            pass

        return env if sig else None

    @staticmethod
    def _hyprctl_json(*args: str, env: Optional[dict] = None) -> object:
        env = env or HyprlandWindow._hypr_env()
        if not env:
            return None
        try:
            out = subprocess.check_output(
                ["hyprctl", *args, "-j"],
                env=env,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            return json.loads(out)
        except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
            return None

    @staticmethod
    def _send_socket(cmd: str, env: dict) -> Optional[str]:
        runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        sig = env.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        sock_path = os.path.join(runtime_dir, "hypr", sig, ".socket.sock")
        if not sig or not os.path.exists(sock_path):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                sock.connect(sock_path)
                sock.sendall(cmd.encode("utf-8"))
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
            return b"".join(chunks).decode("utf-8", errors="replace").strip()
        except OSError:
            return None

    @staticmethod
    def _eval_lua_dispatch(expr: str, env: dict) -> Tuple[bool, str]:
        """Send a raw `dispatch <lua_expr>` command over Hyprland's socket (or hyprctl)."""
        msg = HyprlandWindow._send_socket(f"dispatch {expr}", env)
        if msg is None:
            try:
                res = subprocess.run(
                    ["hyprctl", "dispatch", expr],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                msg = (res.stdout or res.stderr).strip()
            except OSError as exc:
                return False, str(exc)

        lower = msg.lower()
        ok = (
            not lower.startswith("error")
            and "invalid dispatcher" not in lower
            and "expected a dispatcher" not in lower
        )
        return ok, msg or "ok"

    @staticmethod
    def focus(address: Optional[str]) -> Tuple[bool, str]:
        """Switch to and focus the Hyprland window at `address`."""
        if not address:
            return False, "no window address captured"

        env = HyprlandWindow._hypr_env()
        if not env:
            return False, "Hyprland socket unavailable"

        clients = HyprlandWindow._hyprctl_json("clients", env=env)
        if not isinstance(clients, list):
            return False, "failed to query hyprctl clients"

        target = next(
            (
                c for c in clients
                if isinstance(c, dict) and str(c.get("address", "")).strip() == address
            ),
            None,
        )
        if not target:
            return False, f"window {address} no longer exists"

        # Reveal special workspace (scratchpad) only if not already visible
        ws_name = target.get("workspace", {}).get("name", "")
        if isinstance(ws_name, str) and ws_name.startswith("special:"):
            monitors = HyprlandWindow._hyprctl_json("monitors", env=env)
            already_visible = isinstance(monitors, list) and any(
                isinstance(m, dict)
                and m.get("specialWorkspace", {}).get("name") == ws_name
                for m in monitors
            )
            if not already_visible:
                special_short = json.dumps(ws_name.split(":", 1)[1])
                ws_expr = (
                    "(function() "
                    "local w = hl.dsp.workspace "
                    "if type(w) == 'table' then "
                    "  for _, k in ipairs({'toggle_special', 'special', 'toggle_special_workspace'}) do "
                    "    if w[k] ~= nil then "
                    f"      local ok, r = pcall(w[k], {special_short}) "
                    "      if ok then return r or hl.dsp.no_op() end "
                    f"      local ok2, r2 = pcall(w[k], {{name = {special_short}}}) "
                    "      if ok2 then return r2 or hl.dsp.no_op() end "
                    "    end "
                    "  end "
                    "end "
                    "return hl.dsp.no_op() "
                    "end)()"
                )
                HyprlandWindow._eval_lua_dispatch(ws_expr, env)

        addr_sel = json.dumps(f"address:{address}")
        focus_expr = (
            "(function() "
            f"local res = hl.dsp.focus({{window = {addr_sel}}}) "
            "if res ~= nil then return res end "
            "return hl.dsp.no_op() "
            "end)()"
        )

        ok, msg = HyprlandWindow._eval_lua_dispatch(focus_expr, env)
        if ok and target.get("floating"):
            HyprlandWindow._eval_lua_dispatch("hl.dsp.window.bring_to_top()", env)
        return ok, msg
    @staticmethod
    def _ancestor_pids() -> list[int]:
        pids = []
        pid = os.getpid()
        visited = set()
        while pid > 1 and pid not in visited:
            pids.append(pid)
            visited.add(pid)
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
                    stat = f.read()
                after_comm = stat.rsplit(")", 1)[1].split()
                pid = int(after_comm[1])
            except (OSError, IndexError, ValueError):
                break
        return pids

    @staticmethod
    def current_address(retries: int = 4, delay: float = 0.05) -> Optional[str]:
        """Return the Hyprland window address hosting this terminal, if any."""
        env = HyprlandWindow._hypr_env()
        if not env:
            return None

        ancestors = HyprlandWindow._ancestor_pids()

        for attempt in range(retries):
            clients = HyprlandWindow._hyprctl_json("clients", env=env)
            if isinstance(clients, list):
                pid_to_clients: dict[int, list[dict]] = {}
                for client in clients:
                    if isinstance(client, dict) and "pid" in client and "address" in client:
                        pid_to_clients.setdefault(int(client["pid"]), []).append(client)

                active = HyprlandWindow._hyprctl_json("activewindow", env=env)
                active_addr = (
                    str(active["address"]).strip()
                    if isinstance(active, dict) and active.get("address")
                    else None
                )

                for pid in ancestors:
                    if pid in pid_to_clients:
                        matches = pid_to_clients[pid]
                        if len(matches) == 1:
                            return str(matches[0]["address"]).strip()
                        if active_addr and any(
                            str(c["address"]).strip() == active_addr for c in matches
                        ):
                            return active_addr
                        best = min(matches, key=lambda c: c.get("focusHistoryID", 999))
                        return str(best["address"]).strip()

                if attempt == retries - 1 and active_addr:
                    return active_addr

            if attempt < retries - 1:
                time.sleep(delay)

        return None

    """ debug
    @staticmethod
    def debug_test() -> None:
        """Diagnostic helper: prints detected window info and tests focusing after 3s."""
        env = HyprlandWindow._hypr_env()
        print(f"HYPRLAND_INSTANCE_SIGNATURE: {env.get('HYPRLAND_INSTANCE_SIGNATURE') if env else None}")
        print(f"Ancestor PIDs: {HyprlandWindow._ancestor_pids()}")
        addr = HyprlandWindow.current_address()
        print(f"Detected window address: {addr}")

        clients = HyprlandWindow._hyprctl_json("clients", env=env)
        if isinstance(clients, list):
            target = next((c for c in clients if c.get("address") == addr), None)
            if target:
                print(
                    f"Matched client: class={target.get('class')!r} "
                    f"title={target.get('title')!r} pid={target.get('pid')} "
                    f"workspace={target.get('workspace', {}).get('name')!r} "
                    f"floating={target.get('floating')}"
                )

        print("Switch to another window/workspace now — focusing back in 3 seconds...")
        time.sleep(3)
        ok, msg = HyprlandWindow.focus(addr)
        print(f"Focus result: ok={ok}, response={msg!r}")
    """

# ---------------------------------------------------------------------------
# InputHandler — raw-mode keyboard; always used as a context manager.
# ---------------------------------------------------------------------------
class InputHandler:
    """Non-blocking keyboard reader in raw/cbreak mode.

    Deliberately requires the `with` statement — it is impossible to
    construct one and forget to restore terminal settings.

    Usage::
        with InputHandler() as kbd:
            key = kbd.get_key()   # str | None
    """

    def __init__(self) -> None:
        self._fd:    int  = sys.stdin.fileno()
        # Capture settings before we touch anything so __exit__ can
        # restore exactly the state we inherited from the shell.
        self._saved: list = termios.tcgetattr(self._fd)

    def __enter__(self) -> "InputHandler":
        # cbreak: signals (Ctrl-C) still delivered; characters available
        # immediately without waiting for newline.
        tty.setcbreak(self._fd)
        # Separately disable echo so typed characters don't appear on screen.
        attrs = termios.tcgetattr(self._fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(self._fd, termios.TCSADRAIN, attrs)
        Terminal.hide_cursor()
        return self

    def __exit__(self, *_) -> None:
        # Unconditional restore — runs even if an exception propagates.
        termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
        Terminal.show_cursor()

    def get_key(self) -> Optional[str]:
        """Return the next keypress character, or None if no input is waiting."""
        ready, _, _ = select.select([sys.stdin], [], [], 0)
        return sys.stdin.read(1) if ready else None


# ---------------------------------------------------------------------------
# ResizeWatcher — encapsulates SIGWINCH so global state is not scattered.
#
# The original code used a bare module-level boolean and `global` keywords
# inside every single mode function.  This class makes the signal's effects
# observable through a clean polling interface and ensures the handler is
# registered in exactly one place.
# ---------------------------------------------------------------------------
class ResizeWatcher:
    """Polls for SIGWINCH (terminal resize) events."""

    def __init__(self) -> None:
        self._dirty = False
        if _UNIX_SYSTEM:
            signal.signal(signal.SIGWINCH, self._on_resize)

    def _on_resize(self, _signum: int, _frame: object) -> None:
        self._dirty = True

    def check_and_clear(self) -> bool:
        """Return True if a resize happened since the last call, then reset."""
        was_dirty, self._dirty = self._dirty, False
        return was_dirty


# ---------------------------------------------------------------------------
# Renderer — pure display logic; no timer state, no control flow.
#
# Key design decisions:
#   1. Terminal size is queried ONCE per public method call and passed to
#      every private helper — avoids multiple syscalls per frame.
#   2. All writes go through sys.stdout.write(); a single flush() closes
#      each frame — reduces write syscall count.
#   3. String rows built with join() instead of += to stay O(n), not O(n²).
# ---------------------------------------------------------------------------
class Renderer:
    """Composable display primitives for each clock mode."""

    def __init__(self, config: ClockConfig) -> None:
        self._cfg = config

    # ------------------------------------------------------------------
    # Public composite frames  (one per mode)
    # ------------------------------------------------------------------

    def clock_frame(self, time_str: str, date_str: str) -> None:
        cols, rows = Terminal.size()
        Terminal.cursor_home()
        self._digits(time_str, Colors.CYAN, cols, rows)
        if not self._cfg.focus:
            self._label(date_str, Colors.MAGENTA, cols)
        sys.stdout.flush()

    def stopwatch_frame(self, time_str: str, paused: bool) -> None:
        cols, rows = Terminal.size()
        Terminal.cursor_home()
        self._digits(time_str, Colors.BLUE, cols, rows)
        if not self._cfg.focus:
            text = (
                "⏸ Paused (q: resume, r: reset)"
                if paused
                else "▶ Running (q: pause, r: reset)"
            )
            self._label(text, Colors.MAGENTA, cols)
        elif paused:
            self._label("⏸ Paused", Colors.GRAY, cols)
        else:
            self._blank_line()
        sys.stdout.flush()

    def timer_frame(
        self,
        time_str: str,
        label: str,
        color: str,
        progress: float,
        paused: bool,
    ) -> None:
        cols, rows = Terminal.size()
        Terminal.cursor_home()
        self._digits(time_str, color, cols, rows)

        # Build the status line once, reusing focus logic in one branch.
        if not self._cfg.focus:
            status = f"⏸ Paused — {label}" if paused else f"▶ {label}"
            self._label(status, Colors.MAGENTA, cols)
        elif paused:
            self._label("⏸ Paused", Colors.GRAY, cols)
        else:
            self._blank_line()

        bar_color = color if not self._cfg.focus else Colors.GRAY
        self._progress_bar(progress, bar_color, cols, rows)
        sys.stdout.flush()

    # ------------------------------------------------------------------
    # Private rendering primitives
    # ------------------------------------------------------------------

    def _digits(self, text: str, color: str, cols: int, rows: int) -> None:
        """Render text as large ASCII-art digits."""
        effective = self._cfg.resolve_color(color)

        if cols < 50 or rows < 15:
            # Terminal too small for art — fall back to plain inline text.
            sys.stdout.write(f"\033[2K\r{effective}{text}{Colors.RESET}\n")
            sys.stdout.write("\033[J")  # Erase stale art below
            return

        table = SEGMENTS_BOLD if self._cfg.bold else SEGMENTS

        # Build every glyph row with join() — O(n) vs the original's O(n²)
        # string concatenation inside a loop.
        glyph_rows = [
            " ".join(table.get(ch, table[" "])[row] for ch in text)
            for row in range(_GLYPH_ROWS)
        ]

        sys.stdout.write("\n")
        for row_text in glyph_rows:
            pad = max(0, (cols - len(row_text)) // 2)
            sys.stdout.write(
                f"\033[2K\r{' ' * pad}{effective}{row_text}{Colors.RESET}\n"
            )
        sys.stdout.write("\n")

    def _label(self, text: str, color: str, cols: int) -> None:
        effective = self._cfg.resolve_color(color)
        pad = max(0, (cols - len(text)) // 2)
        sys.stdout.write(
            f"\033[2K\r{' ' * pad}{effective}{text}{Colors.RESET}\n\n"
        )

    def _progress_bar(
        self, progress: float, color: str, cols: int, rows: int
    ) -> None:
        effective = self._cfg.resolve_color(color)
        clamped   = max(0.0, min(1.0, progress))

        if cols < 35 or rows < 8:
            pct = f"{clamped * 100:.1f}%"
            pad = max(0, (cols - len(pct)) // 2)
            sys.stdout.write(f"\033[2K\r{' ' * pad}{pct}\n")
            return

        bar_len = max(_MIN_BAR_LEN, min(_MAX_BAR_LEN, cols - _BAR_SUFFIX - 2))
        filled  = int(bar_len * clamped)
        bar     = "█" * filled + "░" * (bar_len - filled)
        pad     = max(0, (cols - bar_len - _BAR_SUFFIX) // 2)

        sys.stdout.write(
            f"\033[2K\r{' ' * pad}"
            f"[{effective}{bar}{Colors.RESET}] {clamped * 100:.1f}%\n"
        )
        sys.stdout.write("\033[K\n")  # Erase the line below to remove artifacts

    @staticmethod
    def _blank_line() -> None:
        sys.stdout.write("\033[2K\r\n")


# ---------------------------------------------------------------------------
# Time utilities
# ---------------------------------------------------------------------------
def format_seconds(total: int) -> str:
    """Convert non-negative seconds to HH:MM:SS or MM:SS display string."""
    total = max(0, total)
    h, rem = divmod(total, 3600)
    m, s   = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_duration(value: str) -> int:
    """Parse a duration string into a total number of seconds.

    Accepted formats:
      "90"        → 90 seconds
      "10:30"     → 10 min 30 sec  (MM:SS)
      "1:30:00"   → 1 hr 30 min    (HH:MM:SS)

    Raises:
        ValueError: on any invalid format, negative component, or
                    out-of-range seconds/minutes (≥ 60).
    """
    parts = value.strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"Expected 1–3 colon-separated parts, got {value!r}")

    try:
        nums = [int(p) for p in parts]
    except ValueError:
        raise ValueError(f"Non-integer component in {value!r}")

    if any(n < 0 for n in nums):
        raise ValueError("Duration components must be non-negative")

    # Validate sub-components are in range for their position.
    if len(nums) >= 2 and nums[-1] >= 60:
        raise ValueError(f"Seconds value {nums[-1]} must be < 60")
    if len(nums) == 3 and nums[1] >= 60:
        raise ValueError(f"Minutes value {nums[1]} must be < 60")

    multipliers = {1: (1,), 2: (60, 1), 3: (3600, 60, 1)}
    total = sum(n * m for n, m in zip(nums, multipliers[len(nums)]))

    if total > 99 * 3600:
        raise ValueError(f"Duration {value!r} exceeds the 99-hour maximum")

    return total


# ---------------------------------------------------------------------------
# Mode orchestrators — thin; contain no rendering primitives or timer math.
# ---------------------------------------------------------------------------

def clock_mode(config: ClockConfig, watcher: ResizeWatcher) -> None:
    """Display current wall time, refreshing every tick.  Press q to quit."""
    Terminal.clear()
    renderer = Renderer(config)

    with InputHandler() as kbd:
        try:
            while True:
                if watcher.check_and_clear():
                    Terminal.clear()
                if kbd.get_key() == "q":
                    break

                now = datetime.now()
                renderer.clock_frame(
                    now.strftime("%H:%M:%S"),
                    now.strftime("%A, %B %d, %Y"),
                )
                time.sleep(_TICK)
        except KeyboardInterrupt:
            pass


def stopwatch_mode(config: ClockConfig, watcher: ResizeWatcher) -> None:
    """Count-up timer.  q = pause/resume, r = reset."""
    Terminal.clear()
    renderer = Renderer(config)
    state    = TimerState()

    with InputHandler() as kbd:
        try:
            while True:
                if watcher.check_and_clear():
                    Terminal.clear()

                key = kbd.get_key()
                if key == "q":
                    state.toggle_pause()
                elif key == "r":
                    state.reset()

                state.update()
                renderer.stopwatch_frame(
                    format_seconds(state.elapsed_seconds), state.paused
                )
                time.sleep(_TICK)
        except KeyboardInterrupt:
            pass


def _countdown_session(
    total_seconds: int,
    label: str,
    color: str,
    config: ClockConfig,
    watcher: ResizeWatcher,
    kbd: InputHandler,
) -> bool:
    """Run one countdown.  Returns True if interrupted by Ctrl-C.

    Separated from timer_mode so that pomodoro_mode can share a single
    InputHandler across multiple alternating sessions without tearing down
    and rebuilding the raw-mode terminal state between sessions.
    """
    renderer = Renderer(config)
    state    = TimerState()

    try:
        while True:
            if watcher.check_and_clear():
                Terminal.clear()

            if kbd.get_key() == "q":
                state.toggle_pause()

            state.update()
            remaining = max(0, total_seconds - state.elapsed_seconds)
            progress  = (
                (total_seconds - remaining) / total_seconds
                if total_seconds > 0
                else 1.0
            )

            renderer.timer_frame(
                format_seconds(remaining), label, color, progress, state.paused
            )

            if remaining <= 0 and not state.paused:
                return False  # Completed normally

            time.sleep(_TICK)

    except KeyboardInterrupt:
        return True  # User pressed Ctrl-C


def timer_mode(
    total_seconds: int,
    config: ClockConfig,
    watcher: ResizeWatcher,
    window_address: Optional[str] = None,
) -> None:
    """Single countdown timer session."""
    Terminal.clear()
    with InputHandler() as kbd:
        interrupted = _countdown_session(
            total_seconds, "Countdown Timer", Colors.YELLOW, config, watcher, kbd
        )
    if not interrupted:
        HyprlandWindow.focus(window_address)
        if config.bell_enabled:
            Terminal.ring_bell()


def pomodoro_mode(
    work_minutes: int,
    break_minutes: int,
    config: ClockConfig,
    watcher: ResizeWatcher,
    window_address: Optional[str] = None,
) -> None:
    """Alternating work/break Pomodoro sessions.

    A single InputHandler spans all sessions so that raw-mode terminal
    state is set up and torn down exactly once.
    """
    with InputHandler() as kbd:
        session = 1
        try:
            while True:
                Terminal.clear()
                interrupted = _countdown_session(
                    work_minutes * 60,
                    f"Session {session} — Work",
                    Colors.RED,
                    config,
                    watcher,
                    kbd,
                )
                if interrupted:
                    break
                HyprlandWindow.focus(window_address)
                if config.bell_enabled:
                    Terminal.ring_bell()
                time.sleep(2)

                Terminal.clear()
                interrupted = _countdown_session(
                    break_minutes * 60,
                    f"Session {session} — Break",
                    Colors.GREEN,
                    config,
                    watcher,
                    kbd,
                )
                if interrupted:
                    break
                HyprlandWindow.focus(window_address)
                if config.bell_enabled:
                    Terminal.ring_bell()
                time.sleep(2)

                session += 1

        except KeyboardInterrupt:
            pass


# ---------------------------------------------------------------------------
# Argument parser — built once, reused across all call sites.
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clock.py",
        description="Terminal digital clock with Pomodoro, stopwatch, and countdown timer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  %(prog)s                  Show current time and date
  %(prog)s -b               Bold numbers
  %(prog)s -f               Focus mode (minimal display)
  %(prog)s -s               Stopwatch
  %(prog)s -t 10:30         10 min 30 sec countdown
  %(prog)s -p 25,5          Pomodoro (25 min work, 5 min break)
  %(prog)s -fb -s           Focus + bold stopwatch
  %(prog)s --white -t 5:00  White text 5-minute timer

timer formats:
  90        90 seconds
  10:30     10 minutes 30 seconds
  1:30:00   1 hour 30 minutes

controls:
  q         Pause / resume
  r         Reset (stopwatch only)
  Ctrl-C    Exit
        """,
    )

    style = parser.add_argument_group("display style")
    style.add_argument("-f", "--focus", action="store_true",
                       help="minimal display without labels")
    style.add_argument("-b", "--bold",  action="store_true",
                       help="use bold/thick number style")

    # argparse enforces mutual exclusivity at parse time — no manual check needed.
    color_grp = style.add_mutually_exclusive_group()
    color_grp.add_argument("--white", action="store_true", help="force all text white")
    color_grp.add_argument("--black", action="store_true", help="force all text black")

    parser.add_argument(
        "--bell", action="store_true",
        help="enable terminal bell on completion (off by default)",
    )

    """ debug
    parser.add_argument(
        "--test-focus", action="store_true",
        help="print Hyprland window detection info and test focusing after 3s",
    )
    """

    # Mode flags are also mutually exclusive.
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("-p", "--pomodoro", metavar="W,B",
                          help="Pomodoro: work,break minutes (e.g. 25,5)")
    mode_grp.add_argument("-s", "--stopwatch", action="store_true",
                          help="count-up stopwatch")
    mode_grp.add_argument("-t", "--timer", metavar="TIME",
                          help="countdown timer (MM:SS, HH:MM:SS, or seconds)")
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    # Platform check lives here, not at import time, so this module can be
    # imported freely on any OS (e.g., for unit testing).
    if not _UNIX_SYSTEM:
        sys.exit("Error: a POSIX/Unix system (Linux or macOS) is required")

    parser  = _build_parser()
    args    = parser.parse_args()

    """ debug
    if args.test_focus:
        HyprlandWindow.debug_test()
        return
    """
    config  = ClockConfig(
        focus        = args.focus,
        bold         = args.bold,
        white        = args.white,
        black        = args.black,
        bell_enabled = args.bell,
    )
    watcher = ResizeWatcher()

    try:
        if args.pomodoro:
            # Validate eagerly here so the user sees a tidy argparse-style error
            # before we touch the terminal.
            parts = args.pomodoro.split(",")
            if len(parts) != 2:
                parser.error("--pomodoro expects exactly two integers: W,B (e.g. 25,5)")
            try:
                work_min, break_min = int(parts[0]), int(parts[1])
            except ValueError:
                parser.error("--pomodoro: both values must be integers")
            if work_min <= 0 or break_min <= 0:
                parser.error("--pomodoro: both values must be positive")
            window_address = HyprlandWindow.current_address()
            pomodoro_mode(work_min, break_min, config, watcher, window_address)

        elif args.stopwatch:
            stopwatch_mode(config, watcher)

        elif args.timer:
            try:
                total = parse_duration(args.timer)
            except ValueError as exc:
                parser.error(f"--timer: {exc}")
            if total <= 0:
                parser.error("--timer: duration must be greater than zero")
            window_address = HyprlandWindow.current_address()
            timer_mode(total, config, watcher, window_address)

        else:
            clock_mode(config, watcher)

    except KeyboardInterrupt:
        pass
    finally:
        # Unconditionally restore cursor visibility.  This fires even on
        # unexpected exceptions so the user is never left with a hidden cursor.
        Terminal.show_cursor()
        print()  # Move past the last clock line


if __name__ == "__main__":
    main()
