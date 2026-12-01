"""Desktop control plumbing for the `computer` tool (X11 sandboxes).

Two problems this module solves, both learned by probing the live Wuying
desktop rather than assuming:

1. **The X session is not where a headless process expects it.** The action
   server runs as root with no DISPLAY, while the desktop is `:1` guarded by
   an xauth file at a path that changes every boot (`/tmp/xauth_XXXXXX`).
   `obx-x` discovers both from the running session's own process environment.

2. **The viewer resizes the X screen.** The Wuying Web SDK asks the desktop
   to match the player pane on every first connect, so a person opening the
   云桌面 tab in a small window turns 1920x1080 into 592x334 — and nothing
   restores it after they leave. `obx-display` pins X11 to 1920x1080 before
   every capture and input transaction, and `obx-display-guard` (a systemd
   service) re-pins it every few seconds so the mode also survives the
   times nobody is acting: people watching, or the desktop sitting idle.

All are installed as system-level CLIs (like `obx-file`), so the agent can
also drive the desktop by hand from the terminal.
"""
import base64
import json
import shlex

from core.log import create_logger

log = create_logger("sandbox.desktop")

#: One framebuffer for everyone: the person's Web SDK viewer streams the same
#: 1920x1080 the agent drives. 16:9 1080p is the deployment-wide standard (the
#: "OpenBox Personal 1080p" ECD policy group pins the session to it); a split
#: resolution meant the model could miss an element the person could plainly
#: see. Keep the X mode here in sync with that policy group.
DESKTOP_W = 1920
DESKTOP_H = 1080
#: What the model is shown: the same frame at 2/3 scale (still 16:9, still
#: every element the person sees) to keep per-step image tokens sane.
#: `to_native` maps model coordinates back onto real pixels.
MODEL_MAX_W = 1280
MODEL_MAX_H = 720

SHOT_PATH = "/tmp/obx-screen.png"

#: Packages the desktop tools need. Installed once per container.
APT_PACKAGES = ["xdotool", "scrot", "x11-utils", "x11-xserver-utils", "wmctrl"]

OBX_X_SCRIPT = """#!/bin/sh
# obx-x - run a command against the desktop's X session.
# Finds DISPLAY/XAUTHORITY from the running session because a headless
# service has neither, and the xauth path is regenerated every boot.
set -e
if [ -z "$DISPLAY" ] || [ -z "$XAUTHORITY" ]; then
  for p in $(pgrep -x gnome-shell 2>/dev/null) \
           $(pgrep -x gnome-session-binary 2>/dev/null) \
           $(pgrep -x plasmashell 2>/dev/null) \
           $(pgrep -x xfce4-session 2>/dev/null) \
           $(pgrep -x Xorg 2>/dev/null); do
    [ -r "/proc/$p/environ" ] || continue
    d=$(tr '\\0' '\\n' < "/proc/$p/environ" 2>/dev/null | grep '^DISPLAY=' | head -1)
    a=$(tr '\\0' '\\n' < "/proc/$p/environ" 2>/dev/null | grep '^XAUTHORITY=' | head -1)
    if [ -n "$d" ]; then
      export "$d"
      [ -n "$a" ] && export "$a"
      break
    fi
  done
fi
# Last resort: a live socket tells us the display number even if no session
# process exposed it.
if [ -z "$DISPLAY" ]; then
  for s in /tmp/.X11-unix/X*; do
    n=${s##*/X}
    case "$n" in [0-9]*) DISPLAY=":$n"; export DISPLAY; break;; esac
  done
fi
[ -n "$DISPLAY" ] || { echo "obx-x: no X display found" >&2; exit 3; }
# A hardened action service (no CAP_SYS_PTRACE) sees the session's pids but
# may not read their environ, so the display is known and the cookie is not.
# Try the places display managers keep it; a candidate counts only if the X
# server actually accepts it.
if [ -z "$XAUTHORITY" ]; then
  for a in $(ls -t /tmp/xauth_* /run/user/*/gdm/Xauthority /home/*/.Xauthority /root/.Xauthority 2>/dev/null); do
    [ -r "$a" ] || continue
    if command -v xdpyinfo >/dev/null 2>&1; then
      XAUTHORITY="$a" xdpyinfo >/dev/null 2>&1 || continue
    fi
    XAUTHORITY="$a"; export XAUTHORITY
    break
  done
fi
exec "$@"
"""

OBX_DISPLAY_SCRIPT = """#!/bin/sh
# obx-display - keep screenshots and injected input in one coordinate space.
set -eu
target="1920x1080"
current=$(xdpyinfo 2>/dev/null | awk '/dimensions:/{print $2; exit}')
[ "$current" = "$target" ] && exit 0

# Wuying exposes more than one ASP-DUMMY output while only one has a CRTC.
# Selecting an output explicitly can therefore hit "Configure crtc failed";
# the screen-size form asks XRandR to choose the active CRTC and works across
# reconnects and dynamically-created viewer modes.
xrandr -s "$target" >/dev/null

i=0
while [ "$i" -lt 20 ]; do
  current=$(xdpyinfo 2>/dev/null | awk '/dimensions:/{print $2; exit}')
  [ "$current" = "$target" ] && exit 0
  i=$((i + 1))
  sleep 0.1
done
echo "obx-display: requested $target but X reports ${current:-unknown}" >&2
exit 5
"""

#: Seconds between guard ticks: long enough to be free, short enough that a
#: viewer-induced resize is gone before the person notices.
GUARD_INTERVAL_SEC = 3
#: Pause after a restore that did not stick, so a stale helper or a client
#: that re-asserts its own size never turns into a 3-second tug of war.
GUARD_BACKOFF_SEC = 60
GUARD_SERVICE = "obx-display-guard"
GUARD_UNIT_PATH = f"/etc/systemd/system/{GUARD_SERVICE}.service"

OBX_DISPLAY_GUARD_SCRIPT = f"""#!/bin/sh
# obx-display-guard - pin the X screen to {DESKTOP_W}x{DESKTOP_H}, whoever moved it.
#
# The Wuying Web SDK asks the desktop to match the viewer's window on every
# first connect (uiConfig.defaultResolution "A"), and nothing restores the
# mode once the person leaves; obx-display only runs ahead of agent actions.
# This loop runs as a system service and re-pins within a few seconds.
#
# Every tick re-discovers the X session through obx-x (the xauth path changes
# per boot and the session may not exist yet) and runs xrandr as the session
# owner, so the X server's own access rules stay untouched.
#
# The outcome is re-read instead of trusting obx-display's exit code: a stale
# helper pinning another size (the 2026-08 XGA one) would otherwise be logged
# as a success and re-run every tick, flapping the screen. Anything that
# undoes a restore within the same tick earns a long back-off, never a fight.
target="{DESKTOP_W}x{DESKTOP_H}"
interval={GUARD_INTERVAL_SEC}
backoff={GUARD_BACKOFF_SEC}
export PATH="/usr/local/bin:$PATH"

size() {{ xdpyinfo 2>/dev/null | awk '/dimensions:/{{print $2; exit}}'; }}

tick() {{
  current=$(size)
  [ -n "$current" ] || return 0
  [ "$current" = "$target" ] && return 0
  owner=$(stat -c %U "${{XAUTHORITY:-/nonexistent}}" 2>/dev/null || true)
  if [ "$(id -u)" = 0 ] && [ -n "$owner" ] && [ "$owner" != root ]; then
    runuser -u "$owner" -- env DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" obx-display
  else
    obx-display
  fi
  now=$(size)
  if [ "$now" = "$target" ]; then
    echo "obx-display-guard: restored $target (was $current)"
  else
    echo "obx-display-guard: obx-display left ${{now:-unknown}} (was $current); backing off ${{backoff}}s" >&2
    sleep "$backoff"
  fi
}}

while :; do
  # Blank the inherited values so obx-x looks the session up afresh.
  found=$(DISPLAY= XAUTHORITY= obx-x sh -c 'printf "DISPLAY=%s\\nXAUTHORITY=%s\\n" "$DISPLAY" "$XAUTHORITY"' 2>/dev/null) || found=""
  if [ -n "$found" ]; then
    eval "$found"
    export DISPLAY XAUTHORITY
    tick
  fi
  sleep "$interval"
done
"""

OBX_DISPLAY_GUARD_UNIT = f"""[Unit]
Description=OpenBox display guard (pins the X screen to {DESKTOP_W}x{DESKTOP_H})
After=display-manager.service

[Service]
Type=simple
ExecStart=/usr/local/bin/{GUARD_SERVICE}
Restart=always
RestartSec={GUARD_INTERVAL_SEC}

[Install]
WantedBy=multi-user.target
"""

OBX_SHOT_SCRIPT = '''#!/usr/bin/env python3
"""obx-shot <max_w> <max_h> <dest> - screenshot the desktop, downscaled.

Prints one JSON line describing the geometry so the caller can map model
coordinates back to real pixels. Downscaling happens HERE, on the desktop,
so a 4K PNG never crosses the network.
"""
import ctypes
import ctypes.util
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time

from PIL import Image, ImageDraw, ImageGrab

if sys.argv[1:] == ["--version"]:
    print("obx-shot-v3")
    raise SystemExit(0)

max_w, max_h, dest = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
settle_ms = max(0, int(sys.argv[4])) if len(sys.argv) > 4 else 0
interval_ms = max(40, int(sys.argv[5])) if len(sys.argv) > 5 else 120
threshold = max(0.0, float(sys.argv[6])) if len(sys.argv) > 6 else 0.003

def _is_blank(image):
    """One flat colour across the frame: nothing was actually captured.

    Sampled, not scanned — a full 4K getdata() would cost more than the grab
    it is guarding. A genuinely dark screen also lands here, and that is fine:
    the fallback simply captures the same dark screen a second way.
    """
    small = image.convert("RGB").resize((32, 18))
    return len(set(small.getdata())) <= 1


def capture():
    # Pillow's XCB grab reads the root window as raw pixels in ~60ms on the
    # 4K WUYING desktop. `scrot` first PNG-encoded the full 4K frame and then
    # we decoded it again, which measured 3-4 seconds on a detailed browser
    # page. Keep scrot only as a compatibility fallback.
    try:
        image = ImageGrab.grab()
        if _is_blank(image):
            # The XCB path reads the frame through MIT-SHM, and shared memory
            # is scoped to the IPC namespace. Run from the action container —
            # a different namespace from the desktop host — the attach yields
            # a uniformly black frame and raises nothing, so this fallback
            # never fired and every screenshot came back blank. scrot speaks
            # ordinary X protocol and is unaffected.
            raise RuntimeError("xcb grab returned a blank frame")
        sampler = ScreenSampler()
        try:
            pointer = sampler.pointer()
        finally:
            sampler.close()
        if pointer:
            px, py = pointer
            points = [(px, py), (px + 9, py + 24), (px + 14, py + 16), (px + 23, py + 16)]
            draw = ImageDraw.Draw(image)
            draw.polygon(points, fill=(255, 255, 255))
            draw.line(points + [points[0]], fill=(0, 0, 0), width=3)
        return image.convert("RGB"), "xcb"
    except Exception:
        pass

    tmp = tempfile.mktemp(suffix=".png")
    # -o overwrites; -p keeps the pointer visible so the model can see it.
    try:
        subprocess.run(["scrot", "-o", "-p", tmp], check=True, capture_output=True, timeout=30)
        with Image.open(tmp) as source:
            image = source.convert("RGB")
            image.load()
        return image, "scrot"
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

class ScreenSampler:
    """Small visual signatures from X11 without encoding a full PNG."""

    def __init__(self):
        self.lib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        self.lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.lib.XOpenDisplay.restype = ctypes.c_void_p
        self.lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.lib.XDefaultRootWindow.restype = ctypes.c_ulong
        self.lib.XGetGeometry.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ]
        self.lib.XGetGeometry.restype = ctypes.c_int
        self.lib.XGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
        ]
        self.lib.XGetImage.restype = ctypes.c_void_p
        self.lib.XGetPixel.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        self.lib.XGetPixel.restype = ctypes.c_ulong
        self.lib.XQueryPointer.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint),
        ]
        self.lib.XQueryPointer.restype = ctypes.c_int
        self.lib.XDestroyImage.argtypes = [ctypes.c_void_p]
        self.lib.XDestroyImage.restype = ctypes.c_int
        self.lib.XCloseDisplay.argtypes = [ctypes.c_void_p]

        self.display = self.lib.XOpenDisplay(None)
        if not self.display:
            raise RuntimeError("cannot open X display for frame sampling")
        self.root = self.lib.XDefaultRootWindow(self.display)
        root_return = ctypes.c_ulong()
        x_return = ctypes.c_int()
        y_return = ctypes.c_int()
        width = ctypes.c_uint()
        height = ctypes.c_uint()
        border = ctypes.c_uint()
        depth = ctypes.c_uint()
        if not self.lib.XGetGeometry(
            self.display, self.root, ctypes.byref(root_return),
            ctypes.byref(x_return), ctypes.byref(y_return),
            ctypes.byref(width), ctypes.byref(height),
            ctypes.byref(border), ctypes.byref(depth),
        ):
            self.close()
            raise RuntimeError("cannot read X display geometry")
        self.width, self.height = width.value, height.value

    def sample(self, columns=64, rows=36):
        image = self.lib.XGetImage(
            self.display, self.root, 0, 0, self.width, self.height,
            ctypes.c_ulong(-1).value, 2,  # AllPlanes, ZPixmap
        )
        if not image:
            raise RuntimeError("XGetImage failed")
        try:
            signature = bytearray()
            for row in range(rows):
                y = min(self.height - 1, round((row + 0.5) * self.height / rows))
                for column in range(columns):
                    x = min(self.width - 1, round((column + 0.5) * self.width / columns))
                    pixel = int(self.lib.XGetPixel(image, x, y))
                    signature.extend(pixel.to_bytes(4, sys.byteorder, signed=False))
            return bytes(signature)
        finally:
            self.lib.XDestroyImage(image)

    def pointer(self):
        root_return = ctypes.c_ulong()
        child_return = ctypes.c_ulong()
        root_x = ctypes.c_int()
        root_y = ctypes.c_int()
        win_x = ctypes.c_int()
        win_y = ctypes.c_int()
        mask = ctypes.c_uint()
        if not self.lib.XQueryPointer(
            self.display, self.root, ctypes.byref(root_return), ctypes.byref(child_return),
            ctypes.byref(root_x), ctypes.byref(root_y), ctypes.byref(win_x),
            ctypes.byref(win_y), ctypes.byref(mask),
        ):
            return None
        return root_x.value, root_y.value

    def close(self):
        if getattr(self, "display", None):
            self.lib.XCloseDisplay(self.display)
            self.display = None


def signature_delta(previous, current):
    if not previous or len(previous) != len(current):
        return 1.0
    return sum(abs(left - right) for left, right in zip(previous, current)) / (len(current) * 255)

started = time.monotonic()
stable = settle_ms <= 0
stable_samples = 0
delta = 0.0
wait_ms = 0

if settle_ms > 0:
    deadline = started + settle_ms / 1000
    sampler = None
    try:
        sampler = ScreenSampler()
        previous = sampler.sample()
        while time.monotonic() < deadline:
            time.sleep(interval_ms / 1000)
            current = sampler.sample()
            delta = signature_delta(previous, current)
            stable_samples = stable_samples + 1 if delta <= threshold else 0
            previous = current
            if stable_samples >= 2:
                stable = True
                break
    except Exception:
        # X11 sampling is an optimisation, not a reason to lose the screenshot.
        # A short fallback delay remains substantially below the former 1.2s.
        time.sleep(min(0.35, settle_ms / 1000))
    finally:
        if sampler is not None:
            sampler.close()
    wait_ms = round((time.monotonic() - started) * 1000)

capture_started = time.monotonic()
img, capture_backend = capture()
native_w, native_h = img.size
scale = min(1.0, max_w / native_w, max_h / native_h)
if scale < 1.0:
    img = img.resize((round(native_w * scale), round(native_h * scale)), Image.LANCZOS)
def writable_capture(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and os.access(path, os.W_OK))

# Older desktops retain a root-owned /tmp/obx-screen.png. Keep it intact;
# use an execution-user file instead of chmod/chown or deleting the old PNG.
if not writable_capture(dest):
    dest = dest + "." + str(os.geteuid())
    if not writable_capture(dest):
        fd, dest = tempfile.mkstemp(prefix="obx-screen-", suffix=".png",
                                    dir=os.path.dirname(os.path.abspath(dest)))
        os.close(fd)
fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as output:
    info = os.fstat(output.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeError("Screenshot destination changed ownership")
    output.truncate(0)
    img.save(output, "PNG", optimize=False, compress_level=3)
with open(dest, "rb") as captured_file:
    captured_digest = hashlib.sha256(captured_file.read()).hexdigest()
print(json.dumps({
    "native": [native_w, native_h],
    "scaled": list(img.size),
    "bytes": os.path.getsize(dest),
    "path": os.path.abspath(dest),
    "sha256": captured_digest,
    "stable": stable,
    "settle_ms": round((time.monotonic() - started) * 1000),
    "wait_ms": wait_ms,
    "capture_ms": round((time.monotonic() - capture_started) * 1000),
    "capture_backend": capture_backend,
    "frame_delta": round(delta, 6),
}))
'''

#: Container keys whose desktop tooling is ready, for this process lifetime.
_ready: set[str] = set()


def _install_script(name: str, body: str) -> str:
    """Shell that writes a script to PATH, preferring /usr/local/bin."""
    b64 = base64.b64encode(body.encode()).decode()
    quoted_name = shlex.quote(name)
    return (
        f'stage=$(mktemp "${{TMPDIR:-/tmp}}/.{quoted_name}.XXXXXX") && '
        "trap 'rm -f -- \"$stage\"' EXIT HUP INT TERM && "
        f'printf %s {b64} | base64 -d > "$stage" && chmod 755 "$stage" && '
        f'(sudo -n install -m755 "$stage" /usr/local/bin/{quoted_name} 2>/dev/null || '
        f'(mkdir -p "$HOME/.local/bin" && install -m755 "$stage" "$HOME/.local/bin/{quoted_name}"))'
    )


def _install_guard_service() -> str:
    """Shell that installs + starts the display guard as a systemd service.

    Idempotent on a desktop that already has it: the script and unit are only
    rewritten (and the service only restarted) when their content changed,
    so re-running desktop setup on a live desktop is free. Prints one word of
    outcome for the log. Needs root via `sudo -n` and systemd; anything else
    (a container sandbox, a locked-down image) skips with exit 0 because the
    guard is a backstop, not a prerequisite for driving the desktop.
    """
    script_b64 = base64.b64encode(OBX_DISPLAY_GUARD_SCRIPT.encode()).decode()
    unit_b64 = base64.b64encode(OBX_DISPLAY_GUARD_UNIT.encode()).decode()
    return (
        "sudo -n true 2>/dev/null || { echo guard-skipped-no-root; exit 0; }; "
        "command -v systemctl >/dev/null 2>&1 || { echo guard-skipped-no-systemd; exit 0; }; "
        f'stage=$(mktemp -d "${{TMPDIR:-/tmp}}/.{GUARD_SERVICE}.XXXXXX") && '
        "trap 'rm -rf -- \"$stage\"' EXIT HUP INT TERM && "
        f'printf %s {script_b64} | base64 -d > "$stage/script" && '
        f'printf %s {unit_b64} | base64 -d > "$stage/unit" && '
        "changed=0; "
        f'if ! sudo -n cmp -s "$stage/script" /usr/local/bin/{GUARD_SERVICE} 2>/dev/null; then '
        f'sudo -n install -m755 "$stage/script" /usr/local/bin/{GUARD_SERVICE} && changed=1; fi; '
        f'if ! sudo -n cmp -s "$stage/unit" {GUARD_UNIT_PATH} 2>/dev/null; then '
        f'sudo -n install -m644 "$stage/unit" {GUARD_UNIT_PATH} && sudo -n systemctl daemon-reload && changed=1; fi; '
        f"sudo -n systemctl enable --now {GUARD_SERVICE} >/dev/null 2>&1; "
        f'if [ "$changed" = 1 ]; then sudo -n systemctl restart {GUARD_SERVICE}; fi; '
        f'echo "guard-$(sudo -n systemctl is-active {GUARD_SERVICE} 2>/dev/null || echo unknown)-changed-$changed"'
    )


class NoDesktopError(RuntimeError):
    """The sandbox has no graphical session at all."""


async def has_display(client) -> bool:
    """Whether this sandbox has an X display to drive.

    Checked before installing anything: plain Docker sandboxes are
    headless, and spending a 5-minute apt install to then fail with
    "cannot open display" is a miserable way to learn that.
    """
    probe = await client.execute(
        "ls /tmp/.X11-unix/X* >/dev/null 2>&1 && echo yes || echo no", timeout=15
    )
    return probe.stdout.strip().endswith("yes")


def invalidate(container_key: str) -> None:
    """Forget that a sandbox was prepared (it was recreated under us)."""
    _ready.discard(container_key)
    _x_ready.discard(container_key)


#: Containers that have `obx-x` alone, without the screenshot toolchain.
_x_ready: set[str] = set()


async def ensure_x_helper(client, container_key: str) -> None:
    """Install just `obx-x` — the X-session finder.

    Launching a browser needs the desktop's DISPLAY/XAUTHORITY and nothing
    else; making that path wait on the screenshot toolchain's apt install
    would put minutes of unrelated setup in front of the first page load.
    """
    if container_key in _ready or container_key in _x_ready:
        return
    result = await client.execute(_install_script("obx-x", OBX_X_SCRIPT), timeout=30)
    if result.exit_code != 0:
        raise RuntimeError(f"obx-x install failed: {result.stderr[:200]}")
    _x_ready.add(container_key)


async def ensure_desktop_tools(client, container_key: str) -> None:
    """Install xdotool/scrot + the obx-x / obx-shot helpers (idempotent).

    Raises NoDesktopError when the sandbox is headless, and RuntimeError with
    the actual apt output when a package is missing and cannot be installed —
    a silent failure here shows up much later as an inscrutable "command not
    found" mid-task.
    """
    if container_key in _ready:
        return

    if not await has_display(client):
        raise NoDesktopError(
            "This sandbox has no graphical desktop (no X display). The computer "
            "tool only works on desktop-backed sandboxes; use bash for headless work."
        )

    missing = await client.execute(
        "for t in xdotool scrot xdpyinfo xrandr; do command -v $t >/dev/null || echo $t; done",
        timeout=20,
    )
    needed = [t for t in missing.stdout.split() if t]
    if needed:
        pkgs = " ".join(APT_PACKAGES)
        install = await client.execute(
            f"sudo -n apt-get update -qq >/dev/null 2>&1; sudo -n DEBIAN_FRONTEND=noninteractive "
            f"apt-get install -y -qq {pkgs} 2>&1 | tail -5",
            timeout=300,
        )
        verify = await client.execute(
            "for t in xdotool scrot xdpyinfo xrandr; do command -v $t >/dev/null || echo $t; done",
            timeout=20,
        )
        still = [t for t in verify.stdout.split() if t]
        if still:
            raise RuntimeError(
                f"Desktop tools missing and apt could not install them: {', '.join(still)}. "
                f"apt said: {install.stdout.strip()[:300]}"
            )

    # PIL does the downscale; without it obx-shot cannot run.
    pil = await client.execute('python3 -c "import PIL" 2>&1', timeout=20)
    if pil.exit_code != 0:
        await client.execute(
            "sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-pil 2>&1 | tail -3",
            timeout=300,
        )
        pil = await client.execute('python3 -c "import PIL" 2>&1', timeout=20)
        if pil.exit_code != 0:
            raise RuntimeError("python3-pil is required for screenshot scaling and could not be installed")

    for name, body in (
        ("obx-x", OBX_X_SCRIPT),
        ("obx-display", OBX_DISPLAY_SCRIPT),
        ("obx-shot", OBX_SHOT_SCRIPT),
    ):
        result = await client.execute(_install_script(name, body), timeout=30)
        if result.exit_code != 0:
            raise RuntimeError(f"{name} install failed: {result.stderr[:200]}")

    await ensure_display_guard(client, container_key)

    _ready.add(container_key)


async def ensure_display_guard(client, container_key: str) -> None:
    """Install/refresh the `obx-display-guard` systemd service (idempotent).

    A missing guard is logged, never raised: the computer tool still pins the
    mode itself before every action, so the agent keeps working — only the
    unattended, person-watching case loses its safety net.
    """
    try:
        result = await client.execute(_install_guard_service(), timeout=60)
    except Exception as e:  # noqa: BLE001 - backstop must not block the tool
        log.warning(f"display guard install errored for {container_key}: {e}")
        return
    outcome = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if result.exit_code != 0 or not outcome.startswith("guard-active"):
        log.warning(
            f"display guard not running for {container_key}: exit={result.exit_code} "
            f"out={outcome!r} err={result.stderr.strip()[:200]!r}"
        )
    else:
        log.info(f"display guard {outcome} for {container_key}")


def x(command: str) -> str:
    """Wrap a command so it runs against the desktop's X session."""
    return f'PATH="$HOME/.local/bin:$PATH" obx-x {command}'


def fixed_x(command: str) -> str:
    """Run one desktop transaction only after restoring the fixed 1080p mode."""
    program = f"obx-display && {command}"
    return x(f"sh -c {shlex.quote(program)}")


async def capture_size(client, path: str, geometry: dict) -> int:
    size = geometry.get("bytes")
    if size is None:
        # Older obx-shot receipts have dimensions but omit the byte count.
        probe = await client.execute(f"stat -c %s -- {shlex.quote(path)}", timeout=10)
        if probe.exit_code != 0:
            raise RuntimeError("Could not measure the captured screenshot")
        size = probe.stdout.strip()
    size = int(size)
    if size <= 0:
        raise RuntimeError("The captured screenshot is empty")
    return size


async def take_screenshot(client, dest: str = SHOT_PATH) -> dict:
    """Capture + downscale on the desktop. Returns geometry metadata."""
    result = await client.execute(
        fixed_x(f"obx-shot {MODEL_MAX_W} {MODEL_MAX_H} {shlex.quote(dest)}"), timeout=90
    )
    if result.exit_code != 0:
        raise RuntimeError(result.stderr.strip()[:300] or "screenshot failed")
    line = (result.stdout or "").strip().splitlines()
    if not line:
        raise RuntimeError("obx-shot returned no geometry")
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        raise RuntimeError(f"unexpected obx-shot output: {line[-1][:160]}")


async def take_stable_screenshot(
    client,
    dest: str = SHOT_PATH,
    *,
    timeout_ms: int = 1500,
    interval_ms: int = 120,
    threshold: float = 0.003,
) -> dict:
    """Wait for the desktop to stop changing, then keep its latest screenshot.

    Stability sampling runs entirely on the desktop. Only the final PNG is
    uploaded by the caller, so this replaces a blind fixed sleep without
    adding tunnel or OSS round trips. Two consecutive quiet samples avoid
    capturing the pre-action frame when an app reacts a little late.
    """
    timeout_ms = max(200, min(5000, int(timeout_ms)))
    interval_ms = max(40, min(500, int(interval_ms)))
    threshold = max(0.0, min(0.05, float(threshold)))
    result = await client.execute(
        fixed_x(
            f"obx-shot {MODEL_MAX_W} {MODEL_MAX_H} {shlex.quote(dest)} "
            f"{timeout_ms} {interval_ms} {threshold:g}"
        ),
        timeout=max(90, timeout_ms // 1000 + 45),
    )
    if result.exit_code != 0:
        raise RuntimeError(result.stderr.strip()[:300] or "stable screenshot failed")
    line = (result.stdout or "").strip().splitlines()
    if not line:
        raise RuntimeError("obx-shot returned no geometry")
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        raise RuntimeError(f"unexpected obx-shot output: {line[-1][:160]}")


def to_native(x_model: int, y_model: int, geometry: dict) -> tuple[int, int]:
    """Map model-space coordinates onto real screen pixels.

    The model aims at the downscaled screenshot it was shown; xdotool needs
    real pixels. Clamped to the screen so an overshoot lands on the edge
    rather than being silently dropped by X.
    """
    native_w, native_h = geometry["native"]
    scaled_w, scaled_h = geometry["scaled"]
    real_x = round(x_model * native_w / max(1, scaled_w))
    real_y = round(y_model * native_h / max(1, scaled_h))
    return (
        max(0, min(native_w - 1, real_x)),
        max(0, min(native_h - 1, real_y)),
    )
