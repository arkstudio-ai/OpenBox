"""Bring up browser automation *on the cloud desktop*, over raw CDP.

The dev-browser skill drives Chrome through the DevTools protocol, but it can
reach two very different browsers:

* **local** — a headed Chrome that this module launches on the Wuying desktop
  itself, exposing a debug port the relay attaches to. This is the browser the
  agent gets when the user is not watching.
* **extension** — the user's *own* browser, wherever they are, connected back
  to the desktop's relay by the dev-browser extension. The agent then acts
  inside a real, logged-in session the user can see.

Everything here runs against the desktop's loopback (ports 9333 for Chrome,
9222 for the relay), so every probe is a `curl` executed *on the desktop* — the
backend only reaches the desktop through the action-server tunnel and cannot
open those ports directly. Chrome must run inside the X session as its
permitted desktop user, so launches go through `obx-x` and use `sudo -u` only
when the action container allows the user switch.
"""
import asyncio
import base64
import json
import shlex
import time
from dataclasses import dataclass

from core.log import create_logger

from sandbox import events
from sandbox.desktop import ensure_x_helper, x

log = create_logger("sandbox.browser")

#: Debug port for the desktop-local Chrome. Distinct from Chrome's usual 9222
#: so it never collides with the relay, which owns 9222.
CHROME_PORT = 9333
RELAY_PORT = 9222

CHROME_LOG = "/tmp/obx-chrome.log"
IBUS_LOG = "/tmp/obx-ibus.log"
RELAY_LOG = "/tmp/obx-relay.log"
RELAY_PID = "/tmp/obx-relay.pid"
CHROME_LAUNCH_LOCK = "/tmp/obx-chrome-launch.lock"

#: Dedicated profile, relative to the desktop user's home. See the launch script
#: for why a non-default profile is mandatory.
CHROME_PROFILE = ".config/obx-chrome"

#: Where wuying_bootstrap.py deploys the relay.
SKILL_DIR = "/opt/openbox/skills/dev-browser"

#: The desktop's browser, in preference order.
#:
#: Ordinary Google Chrome, deliberately. An earlier iteration installed Chrome
#: for Testing here because it is the last build honouring --load-extension —
#: but on this desktop the extension was never needed. In `local` mode the
#: relay is only a page directory: it hands back Chrome's own
#: webSocketDebuggerUrl and Playwright speaks CDP to Chrome directly, so the
#: relay is not on the data path and no extension is involved. Carrying a
#: second 290MB Chrome to enable a flag nothing used was pure weight.
#:
#: The extension still matters in `extension` mode — but that is the user's
#: OWN browser on their OWN machine, which this desktop never launches.
CHROME_CANDIDATES = (
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/google-chrome",
)

_VALID_MODES = ("local", "extension", "auto")

#: How long a fresh Chrome / relay is given to answer before we give up.
CHROME_READY_BUDGET = 15
RELAY_READY_BUDGET = 20

#: Container keys whose Chrome / relay we have successfully brought up this
#: process lifetime. Recorded for symmetry with desktop.py and to let callers
#: `invalidate()` a rebooted desktop — but never used to skip the live HTTP
#: probe below, because a desktop can be rebooted out from under a cache hit.
_chrome_ready: set[str] = set()
_relay_ready: set[str] = set()


class ChromeUnavailable(RuntimeError):
    """The desktop-local Chrome never opened its remote-debugging port."""


class RelayUnavailable(RuntimeError):
    """The dev-browser relay never came up on its port."""


def invalidate(container_key: str) -> None:
    """Forget that a desktop had a working browser (it was recreated under us)."""
    _chrome_ready.discard(container_key)
    _relay_ready.discard(container_key)


def _chrome_url(path: str = "") -> str:
    return f"http://127.0.0.1:{CHROME_PORT}{path}"


def _relay_url(path: str = "/") -> str:
    return f"http://127.0.0.1:{RELAY_PORT}{path}"


def _parse_json(text: str | None) -> dict | None:
    """Best-effort JSON out of curl's stdout (which may be empty or noisy)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # curl -s can still emit a stray warning line ahead of the body; retry
        # on the last brace-delimited line rather than failing the whole probe.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
    return None


@dataclass
class Probe:
    """One loopback probe, with *why* it failed when it did.

    `stage` names the layer that broke: `transport` (the action server or its
    tunnel did not answer at all), `connect` (curl ran on the desktop but the
    port did not), `http` (the port answered with an error status) or `parse`
    (it answered with something that is not JSON). A bare `None` used to stand
    for all four, which made "Chrome is down" indistinguishable from "the
    desktop is unreachable".
    """
    ok: bool
    data: dict | None = None
    stage: str = ""
    detail: str = ""
    status: int = 0
    ms: int = 0

    def describe(self) -> str:
        if self.ok:
            return "ok"
        return f"{self.stage}: {self.detail}"[:200] if self.detail else self.stage


_HTTP_MARKER = "OBX_HTTP="


async def _probe_url(client, url: str, timeout: int = 3) -> Probe:
    """Fetch and parse a loopback endpoint on the desktop. Never raises."""
    started = time.monotonic()
    command = (
        f"curl -sS --max-time {timeout} -w '\\n{_HTTP_MARKER}%{{http_code}}' {shlex.quote(url)}"
    )
    try:
        res = await client.execute(command, timeout=timeout + 7)
    except Exception as exc:
        return Probe(False, stage="transport", detail=f"{type(exc).__name__}: {exc}",
                     ms=round((time.monotonic() - started) * 1000))
    ms = round((time.monotonic() - started) * 1000)
    body, status = (getattr(res, "stdout", "") or ""), 0
    if _HTTP_MARKER in body:
        body, _, code = body.rpartition(_HTTP_MARKER)
        status = int(code.strip() or 0) if code.strip().isdigit() else 0
    if res.exit_code != 0:
        stderr = getattr(res, "stderr", "") or ""
        detail = stderr.strip().splitlines()[-1:] or [f"curl exit {res.exit_code}"]
        return Probe(False, stage="connect", detail=detail[0][:200], status=status, ms=ms)
    if status and not 200 <= status < 300:
        return Probe(False, stage="http", detail=f"HTTP {status} {body.strip()[:120]}", status=status, ms=ms)
    data = _parse_json(body)
    if data is None:
        return Probe(False, stage="parse", detail=body.strip()[:120] or "empty body", status=status, ms=ms)
    return Probe(True, data=data, status=status, ms=ms)


async def _curl_json(client, url: str, timeout: int = 3) -> dict | None:
    """Parsed JSON from a loopback endpoint, or None. Never raises."""
    return (await _probe_url(client, url, timeout)).data


_CHROME_RENDERER_PROBE = r'''import json,sys,urllib.parse,urllib.request
from websockets.sync.client import connect

base="http://127.0.0.1:9333"
created=None
try:
    with urllib.request.urlopen(base+"/json/version",timeout=2) as response:
        version=json.load(response)
    with urllib.request.urlopen(base+"/json/list",timeout=2) as response:
        targets=json.load(response)
    pages=[target for target in targets if target.get("type")=="page" and target.get("webSocketDebuggerUrl")]
    if not pages:
        request=urllib.request.Request(base+"/json/new?url="+urllib.parse.quote("about:blank",safe=""),method="PUT")
        with urllib.request.urlopen(request,timeout=2) as response:
            created=json.load(response)
        pages=[created]
    last_error="no page target"
    for page in pages[:3]:
        try:
            with connect(page["webSocketDebuggerUrl"],open_timeout=2,close_timeout=1) as socket:
                socket.send(json.dumps({"id":1,"method":"Runtime.evaluate","params":{"expression":"1+1","returnByValue":True}}))
                while True:
                    message=json.loads(socket.recv(timeout=2))
                    if message.get("id")==1:
                        value=message.get("result",{}).get("result",{}).get("value")
                        if value != 2:
                            raise RuntimeError("unexpected Runtime.evaluate result")
                        print(json.dumps(version,separators=(",",":")))
                        raise SystemExit(0)
        except Exception as error:
            last_error=f"{type(error).__name__}: {error}"
    raise RuntimeError(last_error)
except SystemExit:
    raise
except Exception as error:
    print(f"Chrome renderer probe failed: {type(error).__name__}: {error}",file=sys.stderr)
    raise SystemExit(1)
finally:
    if created and created.get("id"):
        try:
            urllib.request.urlopen(base+"/json/close/"+created["id"],timeout=2).read()
        except Exception:
            pass
'''


def _chrome_renderer_probe_command() -> str:
    payload = base64.b64encode(_CHROME_RENDERER_PROBE.encode()).decode()
    # The leading no-op lets the action server classify this as a browser
    # probe in its trace without ever seeing what the command does.
    return f": obx-chrome-probe; printf %s {payload} | base64 -d | python3"


async def _probe_chrome_detailed(client) -> tuple[dict | None, str]:
    """Chrome metadata when a renderer executes a real CDP command, else why not.

    The reason is the thing worth keeping: the renderer probe writes a precise
    diagnosis to stderr ("Target closed", "no page target", a timeout) which
    tells apart a hung renderer from a Chrome that is simply not there.
    """
    version = await _probe_url(client, _chrome_url("/json/version"))
    if not version.ok:
        return None, f"/json/version {version.describe()}"
    try:
        result = await client.execute(_chrome_renderer_probe_command(), timeout=8)
    except Exception as exc:
        return None, f"renderer probe transport: {type(exc).__name__}: {exc}"[:200]
    if result.exit_code != 0:
        text = getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
        reason = text.strip().splitlines()
        return None, (reason[-1] if reason else f"renderer probe exit {result.exit_code}")[:200]
    data = _parse_json(result.stdout)
    if data is None:
        return None, "renderer probe returned no JSON"
    return data, "ok"


async def _probe_chrome(client) -> dict | None:
    """Return Chrome metadata only when a renderer executes a real CDP command."""
    data, _ = await _probe_chrome_detailed(client)
    return data


#: How long to wait on a command whose only job is to *start* something.
#:
#: The action server waits for every descendant of the command it runs, and no
#: amount of detaching changes that — measured on the live desktop, a bare
#: `( setsid sleep 25 >/dev/null 2>&1 </dev/null & )` still blocks the exec for
#: the full timeout. Chrome and the relay are long-lived by definition, so both
#: launches sat there until their timeout expired: 30s and 60s of dead waiting
#: on every cold start, while the ports were actually answering within a second
#: of the command returning.
#:
#: Cutting the wait short is safe: the timeout does not kill what was started.
#: Verified by launching a 20s marker with a 3s timeout — the exec returned at
#: 5s and the marker still ran to completion.
LAUNCH_SETTLE = 3


async def _fire_and_forget(client, command: str, *, failure_type=RuntimeError) -> None:
    """Start something long-lived without waiting for it to finish.

    Readiness is never inferred from this call: the caller polls the port it
    expects, which is the only signal that means anything. A timeout here is
    the expected outcome, not an error.

    Only the timeout is tolerated. Swallowing every exception would turn a real
    failure — a dropped tunnel, a missing binary, a permission error — into a
    full readiness poll followed by a vague "it never came up", hiding the one
    piece of information that would have explained it.
    """
    try:
        result = await client.execute(command, timeout=LAUNCH_SETTLE)
    except (asyncio.TimeoutError, TimeoutError):
        log.debug("launch command hit its settle timeout, as expected; polling for readiness")
        return
    stderr = (getattr(result, "stderr", "") or "").strip()
    # The Action Server also reports its settle timeout as an execution result.
    if result.exit_code == -1 and stderr.startswith("Command timed out after "):
        return
    if result.exit_code != 0:
        detail = stderr or (getattr(result, "stdout", "") or "").strip() or "no output"
        raise failure_type(f"Browser launch command exited {result.exit_code}: {detail[-1500:]}")


async def _log_tail(client, path: str, lines: int = 40) -> str:
    try:
        res = await client.execute(f"tail -n {lines} {shlex.quote(path)} 2>/dev/null", timeout=10)
        return (res.stdout or "").strip() or f"({path} is empty or missing)"
    except Exception as exc:
        return f"({path} unavailable: {type(exc).__name__}: {exc})"


def _reclaim_files_script(*paths: str) -> str:
    """Shell that makes `paths` writable by the current identity before use.

    fs.protected_regular (2 on Ubuntu) refuses to open a file in a sticky
    directory such as /tmp when another user owns it, root included. A log
    left behind by a previous runner identity then silently sinks the whole
    launch: the redirect fails, the error lands in /dev/null, and Chrome or
    the relay simply never starts. Seen on the shared desktop after the
    action service switched from the `sandbox` user to root.
    """
    files = " ".join(shlex.quote(p) for p in paths)
    return f"""for f in {files}; do
  if [ -e "$f" ] && [ "$(stat -c %u "$f" 2>/dev/null)" != "$(id -u)" ]; then rm -f "$f"; fi
  : > "$f" 2>/dev/null || true
done"""


#: Where branded Google Chrome reads enterprise policy on Linux. Confirmed
#: loaded from here — chrome://policy lists these entries as
#: Platform / Machine / Mandatory / OK.
POLICY_DIRS = (
    "/etc/opt/chrome/policies/managed",
)

#: An automation browser must never stop and ask a human something. The native
#: dialogs are the dangerous ones: they are drawn by the browser, not the page,
#: so no amount of CDP can dismiss them and the run simply hangs. The worst
#: offender is the external-protocol prompt ("Open xdg-open?") that Chinese
#: sites trigger constantly trying to hand off to their native app.
AUTOMATION_POLICY = {
    # Default-deny, then allow back what automation actually navigates to.
    #
    # This replaced a list of 29 app schemes (`douyin:*`, `snssdk1128:*`, …).
    # Enumeration cannot win: the scheme behind the report that prompted this
    # was `bitbrowser://cc/`, a fingerprint-browser probe on
    # creator.douyin.com, which nobody would have thought to list.
    #
    # **This does NOT suppress the "Open xdg-open?" hand-off dialog**, and it
    # is important not to believe otherwise. `URLBlocklist` is enforced by
    # PolicyBlocklistNavigationThrottle at the navigation layer, while the
    # dialog is drawn by ExternalProtocolHandler, whose GetBlockState() never
    # consults it — a renderer-initiated launch reaches the handler without
    # passing the throttle. The only policy that acts on that path is
    # AutoLaunchProtocolsFromOrigins — and it suppresses the prompt by actually
    # *launching* the handler, which on a desktop the user shares with the agent
    # means starting real programs. Not enabled here for that reason.
    #
    # What this setting does buy is real: it cancels throttled navigations to
    # anything that is not an automation scheme. Verified on the live desktop —
    # example.com and creator.douyin.com both load and interact normally
    # (132 a11y refs after a login click).
    "URLBlocklist": ["*"],
    "URLAllowlist": [
        "http://*", "https://*", "ws://*", "wss://*",
        # chrome:// and devtools:// keep chrome://policy and DevTools usable;
        # about:// covers the about:blank we launch with.
        "chrome://*", "chrome-extension://*", "devtools://*", "about://*",
        "blob://*", "data://*", "file://*",
    ],
    "ExternalProtocolDialogShowAlwaysOpenCheckbox": False,
    # 5 == open the New Tab page. Policy rather than a profile preference,
    # because the two failure modes here trade off against each other and only
    # a policy pins both: an unclean exit makes Chrome offer "Restore pages?"
    # (a browser-drawn bubble no CDP call can dismiss), while marking the exit
    # clean makes it silently reopen every tab of the last run instead —
    # measured, a killed session came back with ten stale tabs. This setting
    # closes the second door, and it cannot be undone from inside the profile.
    "RestoreOnStartup": 5,
    # 2 == block, for every prompt that would otherwise stop the run dead.
    "DefaultNotificationsSetting": 2,
    "DefaultGeolocationSetting": 2,
    "DefaultPopupsSetting": 2,
    "DefaultMediaStreamSetting": 2,
    "DefaultSensorsSetting": 2,
    "DefaultFileSystemWriteGuardSetting": 2,
    "PromptForDownloadLocation": False,
    # Nothing here should try to be a browser for a person.
    "PasswordManagerEnabled": False,
    "AutofillAddressEnabled": False,
    "AutofillCreditCardEnabled": False,
    "BrowserSignin": 0,
    "SyncDisabled": True,
    "DefaultBrowserSettingEnabled": False,
    "MetricsReportingEnabled": False,
    "BackgroundModeEnabled": False,
}


def _policy_install_script() -> str:
    """Shell that drops the automation policy into every path Chrome reads."""
    payload = json.dumps(AUTOMATION_POLICY, indent=2)
    b64 = base64.b64encode(payload.encode()).decode()
    dirs = " ".join(shlex.quote(d) for d in POLICY_DIRS)
    return f"""set -e
printf %s {b64} | base64 -d > /tmp/.obx-chrome-policy.json
for d in {dirs}; do
  mkdir -p "$d" 2>/dev/null || continue
  cp /tmp/.obx-chrome-policy.json "$d/openbox-automation.json" 2>/dev/null || true
  chmod 644 "$d/openbox-automation.json" 2>/dev/null || true
done
rm -f /tmp/.obx-chrome-policy.json
"""


def _chrome_recovery_guard_script() -> str:
    """Serialize launch and remove only stale OpenBox automation browsers."""
    return f"""# Serialize health check, stale-process cleanup and launch across API workers.
exec 9>{CHROME_LAUNCH_LOCK}
flock -w 20 9 || {{ echo "another Chrome launch/recovery is still running" >&2; exit 5; }}
if {_chrome_renderer_probe_command()} >/dev/null 2>&1; then
  exit 0
fi

# A dead CDP endpoint can still have a live Chrome browser process behind it.
# Reconcile only root browser processes explicitly owned by OpenBox automation;
# never touch an ordinary user Chrome without the dedicated debug-port flag.
AUTOMATION_ROOTS=$(python3 - <<'OPENBOX_CHROME_PIDS'
import pathlib,shlex
for proc in pathlib.Path('/proc').iterdir():
    if not proc.name.isdigit():
        continue
    try:
        args=(proc/'cmdline').read_bytes().split(b'\\0')
        text=[arg.decode(errors='replace') for arg in args if arg]
    except OSError:
        continue
    # The inherited BossIP launcher uses exec -a with one flattened argv
    # string; newer OpenBox launches expose ordinary NUL-separated arguments.
    if len(text) == 1 and ' ' in text[0]:
        try:
            text=shlex.split(text[0])
        except ValueError:
            continue
    if not text or any(arg.startswith('--type=') for arg in text):
        continue
    executable=pathlib.Path(text[0]).name
    browsers={{'chrome','google-chrome','google-chrome-stable','google-chrome.bossip-real','chromium','chromium-browser'}}
    wrapped=executable == 'runuser' and any(pathlib.Path(arg).name in browsers for arg in text[1:])
    if executable not in browsers and not wrapped:
        continue
    if '--remote-debugging-port={CHROME_PORT}' in text:
        print(proc.name)
OPENBOX_CHROME_PIDS
)
if [ -n "$AUTOMATION_ROOTS" ]; then
  echo "recovering unresponsive OpenBox Chrome pid(s): $AUTOMATION_ROOTS" >&2
  for pid in $AUTOMATION_ROOTS; do
    kill -TERM "$pid" 2>/dev/null || sudo -n kill -TERM "$pid" 2>/dev/null || true
  done
  n=0
  while [ "$n" -lt 20 ]; do
    alive=""
    for pid in $AUTOMATION_ROOTS; do kill -0 "$pid" 2>/dev/null && alive="$alive $pid"; done
    [ -z "$alive" ] && break
    n=$((n + 1))
    sleep 0.25
  done
  for pid in $AUTOMATION_ROOTS; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || sudo -n kill -KILL "$pid" 2>/dev/null || true
    fi
  done
  sleep 0.5
  for pid in $AUTOMATION_ROOTS; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "unable to stop stale OpenBox Chrome pid $pid; refusing a duplicate launch" >&2
      exit 4
    fi
  done
fi"""


def _chrome_readiness_wait_script() -> str:
    return f"""# Hold the launch lock until a renderer executes a CDP command.
n=0
while [ "$n" -lt {CHROME_READY_BUDGET} ]; do
  if {_chrome_renderer_probe_command()} >/dev/null 2>&1; then exit 0; fi
  n=$((n + 1))
  sleep 1
done
echo "Chrome launched but its renderer did not become healthy" >&2
exit 6"""


def _chrome_launch_script() -> str:
    """Shell that launches a headed, debuggable Chrome as the desktop user.

    Detached with setsid + a log file so it outlives the exec call. When the
    action server may switch users it runs as the X-session owner; restricted
    containers keep their current isolated user. DISPLAY/XAUTHORITY come from
    the obx-x wrapper in both cases.

    Wuying's action container shares X11 with the Ubuntu desktop but not its
    session D-Bus. A Chrome launched with only DISPLAY therefore receives key
    presses but has no input-method context: pinyin is rendered as raw ASCII,
    and the Web SDK's local-IME fallback cannot help when the guest agent
    reports `guestInputState=false`. When Intelligent Pinyin is installed we
    give Chrome its own D-Bus + IBus session. It starts in English and a lone
    Shift toggles Chinese/English, which uses ordinary key forwarding and does
    not depend on the SDK's filtered CapsLock/local-composition path.
    """
    # Chrome 136+ refuses --remote-debugging-port when it is pointed at the
    # DEFAULT user-data-dir, a hardening measure against other local processes
    # hijacking the debug endpoint. A dedicated obx-chrome profile sidesteps it,
    # which is what lets ordinary Google Chrome serve as the automation browser
    # — verified on this desktop: Chrome 151 opens the port on this profile.
    return f"""set -e
{_reclaim_files_script(CHROME_LOG)}
U=$(ps -o user= -p "$(pgrep -x gnome-shell | head -n1)" 2>/dev/null | tr -d ' ')
if [ -z "$U" ] || [ "$U" = root ]; then U=$(stat -c %U /tmp/.X11-unix/X* 2>/dev/null | grep -v '^root$' | head -n1); fi
if [ -z "$U" ]; then U=$(getent passwd 1000 | cut -d: -f1); fi
H=$(getent passwd "$U" | cut -d: -f6)
# Production action containers may run as an unprivileged sandbox user with
# no-new-privileges, so sudo cannot switch to the host X11 socket owner. In
# that topology the current user is intentionally allowed to use the mounted
# display; keep its isolated HOME/profile instead. Traditional root action
# servers retain the sudo path.
CURRENT_U=$(id -un)
CURRENT_H=$HOME
SUDO=""
if [ "$CURRENT_U" != "$U" ]; then
  if sudo -n -u "$U" true >/dev/null 2>&1; then
    SUDO="sudo -u $U -H"
  else
    U="$CURRENT_U"
    H="$CURRENT_H"
  fi
fi
BIN=""
for c in {" ".join(CHROME_CANDIDATES)}; do [ -x "$c" ] && {{ BIN="$c"; break; }}; done
[ -n "$BIN" ] || BIN=$(command -v google-chrome || command -v chromium || true)
[ -n "$BIN" ] || {{ echo "no chrome binary found" >&2; exit 3; }}
{_chrome_recovery_guard_script()}
# An automation browser must start from nothing every time, and two separate
# mechanisms fight that.
#
# 1. We stop Chrome with a signal, so it records an unclean exit and offers
#    "Restore pages?" on the next start — a bubble the BROWSER draws, so no CDP
#    call can dismiss it, over the top-right of whatever page is loaded.
#    --disable-session-crashed-bubble no longer suppresses it; marking the exit
#    clean in the profile does.
# 2. Marking it clean then lets Chrome silently reopen the previous session
#    instead — measured here: a killed run came back with ten stale tabs, which
#    cost memory and pollute the relay's page list. RestoreOnStartup=5 in the
#    managed policy did NOT stop it.
#
# Deleting the session files closes both: there is no crash to report and
# nothing to restore. They are pure scratch state; the profile's cookies,
# logins and history live in other files and survive.
# The launch runs inside the action container, whose root — and therefore the
# X session user's /home — is mounted read-only; only /workspace and /tmp are
# writable there. Chrome then cannot manage its profile's SingletonLock and
# aborts before opening the debug port. The desktop already has a runner user
# whose home sits under /workspace for exactly this reason, and that is what a
# working deployment uses (verified on the shared desktop: Chrome runs as
# `sandbox` with its profile under /workspace). Switch to it when, and only
# when, the X user's home cannot actually be written — a real create, because
# the permission bits still read "writable" for the owner on a read-only mount.
if ! $SUDO sh -c ': > "$1"' _ "$H/.obx-write-probe" 2>/dev/null; then
  RUNNER_H=$(getent passwd sandbox | cut -d: -f6)
  if [ -n "$RUNNER_H" ]; then
    U=sandbox
    H="$RUNNER_H"
    if [ "$(id -un)" = "$U" ]; then SUDO=""; else SUDO="sudo -u $U -H"; fi
  fi
else
  $SUDO rm -f "$H/.obx-write-probe" 2>/dev/null || true
fi
PROF="$H/{CHROME_PROFILE}"
# A scoped container may have its own HOME, but never select the newest
# profile across all users. Only reuse the current execution user's own HOME.
case "$CURRENT_H" in
  /workspace/openbox/users/*/.openbox/home)
    if [ "$CURRENT_U" = "$U" ] && [ "$(stat -c %u "$CURRENT_H")" = "$(id -u "$U")" ]; then
      H="$CURRENT_H"
      PROF="$H/{CHROME_PROFILE}"
    fi
    ;;
esac
# A non-answering CDP port does not prove that Chrome is stopped. Never edit
# session files underneath a browser that still owns the managed profile.
if [ -L "$PROF" ]; then echo "refusing symlinked browser profile" >&2; exit 4; fi
LOCK=$(readlink "$PROF/SingletonLock" 2>/dev/null || true)
LOCK_PID=${{LOCK##*-}}
case "$LOCK_PID" in
  ''|*[!0-9]*) ;;
  *) if kill -0 "$LOCK_PID" 2>/dev/null; then
       echo "managed browser profile is in use; refusing to modify or stop it" >&2
       exit 4
     fi ;;
esac
PREF="$PROF/Default/Preferences"
if [ -f "$PREF" ]; then
  $SUDO sed -i 's/"exit_type":"[^"]*"/"exit_type":"Normal"/g; s/"exited_cleanly":false/"exited_cleanly":true/g' "$PREF" 2>/dev/null || true
fi
$SUDO rm -rf "$PROF/Default/Sessions" 2>/dev/null || true
$SUDO rm -f "$PROF/Default/Current Session" "$PROF/Default/Current Tabs" \
                   "$PROF/Default/Last Session" "$PROF/Default/Last Tabs" 2>/dev/null || true
if command -v dbus-run-session >/dev/null 2>&1 \\
   && command -v ibus-daemon >/dev/null 2>&1 \\
   && {{ [ -x /usr/libexec/ibus-engine-libpinyin ] \\
        || [ -x /usr/lib/ibus/ibus-engine-libpinyin ]; }}; then
  # ibus-daemon opens its log as $U, so the file must belong to $U.
  {_reclaim_files_script(IBUS_LOG)}
  [ -z "$SUDO" ] || chown "$U" {IBUS_LOG} 2>/dev/null || true
  ( setsid $SUDO env -u CHROME_HEADLESS -u PLAYWRIGHT_HEADLESS -u PUPPETEER_HEADLESS \\
    DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" \\
    OPENBOX_CHROME_BIN="$BIN" OPENBOX_CHROME_PROFILE="$PROF" \\
    dbus-run-session -- sh -c '
      export GTK_IM_MODULE=ibus
      export QT_IM_MODULE=ibus
      export XMODIFIERS=@im=ibus
      export IBUS_ENABLE_SYNC_MODE=1
      export IBUS_USE_PORTAL=0

      # Keep ordinary typing English by default. The default libpinyin main
      # switch is Shift; pin it so a stale user setting cannot break the UI
      # hint shown by DesktopTab.
      if command -v gsettings >/dev/null 2>&1; then
        gsettings set org.freedesktop.ibus.general preload-engines "[\\\"libpinyin\\\"]" >/dev/null 2>&1 || true
        gsettings set org.freedesktop.ibus.general engines-order "[\\\"libpinyin\\\"]" >/dev/null 2>&1 || true
        gsettings set com.github.libpinyin.ibus-libpinyin.libpinyin init-chinese false >/dev/null 2>&1 || true
        gsettings set com.github.libpinyin.ibus-libpinyin.libpinyin main-switch "<Shift>" >/dev/null 2>&1 || true
      fi

      # The panel is what draws the candidate list. Started with
      # --panel=disable there is no way to see or choose a character: the
      # engine converts, but the reader only ever sees the committed result,
      # which is not usable pinyin input. Start the real panel when it is
      # installed and keep "disable" only as the fallback.
      PANEL=disable
      for cand in /usr/libexec/ibus-ui-gtk3 /usr/lib/ibus/ibus-ui-gtk3; do
        if [ -x "$cand" ]; then PANEL="$cand"; break; fi
      done
      ibus-daemon --replace --xim --panel="$PANEL" >{IBUS_LOG} 2>&1 &
      # Set the global engine after Chrome has opened an input context. Bound
      # every attempt because IBus otherwise waits 15 seconds when no context
      # exists yet; this helper must never delay Chrome readiness.
      (
        sleep 1
        n=0
        while [ "$n" -lt 6 ]; do
          timeout 2 ibus engine libpinyin >/dev/null 2>&1 && exit 0
          n=$((n + 1))
          sleep 0.25
        done
      ) &

      exec "$OPENBOX_CHROME_BIN" \\
        --remote-debugging-port={CHROME_PORT} \\
        --remote-debugging-address=127.0.0.1 \\
        --user-data-dir="$OPENBOX_CHROME_PROFILE" \\
        --gtk-version=3 \\
        --no-first-run \\
        --no-default-browser-check \\
        --disable-session-crashed-bubble \\
        --restore-last-session=false \\
        --disable-features=TranslateUI,MediaRouter \\
        --disable-notifications \\
        --deny-permission-prompts \\
        --disable-infobars \\
        --no-service-autorun \\
        --password-store=basic \\
        --use-mock-keychain \\
        --start-maximized \\
        about:blank
    ' >{CHROME_LOG} 2>&1 </dev/null 9>&- & ) >/dev/null 2>&1 </dev/null
else
  # Minimal/headless images may not carry IBus; retain the existing browser
  # path so English keyboard and CDP automation still work there.
  ( setsid $SUDO env -u CHROME_HEADLESS -u PLAYWRIGHT_HEADLESS -u PUPPETEER_HEADLESS \\
    DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" \\
    "$BIN" \\
    --remote-debugging-port={CHROME_PORT} \\
    --remote-debugging-address=127.0.0.1 \\
    --user-data-dir="$PROF" \\
    --no-first-run \\
    --no-default-browser-check \\
    --disable-session-crashed-bubble \\
    --restore-last-session=false \\
    --disable-features=TranslateUI,MediaRouter \\
    --disable-notifications \\
    --deny-permission-prompts \\
    --disable-infobars \\
    --no-service-autorun \\
    --password-store=basic \\
    --use-mock-keychain \\
    --start-maximized \\
    about:blank \\
    >{CHROME_LOG} 2>&1 </dev/null 9>&- & ) >/dev/null 2>&1 </dev/null
fi
{_chrome_readiness_wait_script()}
"""


def _relay_start_script(mode: str) -> str:
    """Shell that (re)starts the dev-browser relay detached, in `mode`.

    The double fork matters. The action server reads the command's stdout to
    completion, so a background child that merely redirects its own output
    still holds the pipe open through the process group and the exec never
    returns — the relay would come up and the caller would hang until its
    timeout. Detaching with `setsid` in a subshell, and closing every
    descriptor, hands the pipe back immediately.
    """
    # Stopping the old relay by PID file, not `pkill -f start-relay`: that
    # pattern also matches the very shell running it (the command line contains
    # the string), so the restart killed itself and the port never opened.
    return f"""set -e
{_reclaim_files_script(RELAY_LOG)}
if [ -f {RELAY_PID} ]; then
  kill -TERM "-$(cat {RELAY_PID})" 2>/dev/null || kill -TERM "$(cat {RELAY_PID})" 2>/dev/null || true
  rm -f {RELAY_PID}
  sleep 1
fi
fuser -k -TERM {RELAY_PORT}/tcp >/dev/null 2>&1 || true
sleep 0.5
cd {SKILL_DIR}
( DEV_BROWSER_MODE={shlex.quote(mode)} DEV_BROWSER_CHROME_PORT={CHROME_PORT} PATH=/usr/local/bin:$PATH \\
  setsid npm run start-relay >{RELAY_LOG} 2>&1 </dev/null &
  echo $! > {RELAY_PID} ) >/dev/null 2>&1 </dev/null
exit 0
"""


def _headless_chrome_launch_script() -> str:
    """No Web SDK login yet: use a fresh service profile, never image/user data.

This is browser automation readiness, not a visible desktop. It must not
create a second X server or interfere with Wuying's eventual desktop session.
"""
    return f"""set -eu
{_reclaim_files_script(CHROME_LOG)}
U=obx-browser
H=/var/lib/openbox/browser
if ! getent passwd "$U" >/dev/null; then
  [ ! -e "$H" ] && [ ! -L "$H" ]
  install -d -m 755 /var/lib/openbox
  /usr/sbin/useradd --system --user-group --home-dir "$H" --no-create-home --shell /usr/sbin/nologin "$U"
  install -d -m 700 -o "$U" -g "$U" "$H"
fi
[ "$(getent passwd "$U" | cut -d: -f6)" = "$H" ]
[ "$(id -u "$U")" != 0 ]
[ ! -L "$H" ] && [ "$(stat -c %u "$H")" = "$(id -u "$U")" ]
BIN=""
for c in {" ".join(CHROME_CANDIDATES)}; do [ -x "$c" ] && {{ BIN="$c"; break; }}; done
[ -n "$BIN" ] || {{ echo "no Chrome binary" >&2; exit 3; }}
{_chrome_recovery_guard_script()}
PROF="$H/{CHROME_PROFILE}"
[ ! -L "$PROF" ]
# Recovery above may stop an unresponsive OpenBox browser, but it never edits
# this isolated profile's session or login data.
( setsid /usr/sbin/runuser -u "$U" -- env HOME="$H" \\
  "$BIN" --headless=new --remote-debugging-port={CHROME_PORT} \\
  --remote-debugging-address=127.0.0.1 --user-data-dir="$PROF" \\
  --no-first-run --no-default-browser-check --password-store=basic \\
  --use-mock-keychain --window-size=1920,1080 about:blank \\
  >{CHROME_LOG} 2>&1 </dev/null 9>&- & ) >/dev/null 2>&1 </dev/null
{_chrome_readiness_wait_script()}
"""


def is_headless(chrome: dict | None) -> bool:
    return any("HeadlessChrome/" in (chrome or {}).get(key, "") for key in ("Browser", "User-Agent"))


async def ensure_chrome(client, container_key: str) -> dict:
    """Launch (or reuse) debuggable Chrome, headed when an X session exists.

    Idempotent: if the debug port already answers we return its /json/version
    verbatim without touching anything. The cache is deliberately *not* trusted
    to short-circuit the probe — a rebooted desktop would hand back a dead port.
    Returns the parsed /json/version JSON (webSocketDebuggerUrl, Browser, ...).
    """
    existing, reason = await _probe_chrome_detailed(client)
    if existing:
        _chrome_ready.add(container_key)
        return existing
    log.info("Chrome on :%d not usable (%s); launching", CHROME_PORT, reason)

    async with events.span("browser.chrome_launch", client=client, container_key=container_key) as event:
        event.detail["why"] = reason
        # obx-x is what discovers the desktop's X session for the sudo launch below.
        await ensure_x_helper(client, container_key)
        # Policy must be on disk before Chrome starts: it is read once at launch.
        await client.execute(_policy_install_script(), timeout=30)
        display = await client.execute("obx-x xdpyinfo >/dev/null 2>&1", timeout=10)
        if display.exit_code == 0:
            log.info("launching headed Chrome with remote debugging on :%d", CHROME_PORT)
            command = x("sh -c " + shlex.quote(_chrome_launch_script()))
            event.detail["presentation"] = "headed"
        else:
            log.info("no desktop session yet; launching isolated headless Chrome on :%d", CHROME_PORT)
            command = _headless_chrome_launch_script()
            event.detail["presentation"] = "headless"
        await _fire_and_forget(client, command, failure_type=ChromeUnavailable)

        deadline = time.monotonic() + CHROME_READY_BUDGET
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            data, reason = await _probe_chrome_detailed(client)
            if data:
                _chrome_ready.add(container_key)
                event.summary = f"{event.detail['presentation']} {data.get('Browser', 'Chrome')} up"
                return data

        event.summary = f"Chrome did not answer within {CHROME_READY_BUDGET}s: {reason}"
        raise ChromeUnavailable(
            f"Chrome did not open its debug port on :{CHROME_PORT} within "
            f"{CHROME_READY_BUDGET}s (last probe: {reason}).\n"
            f"chrome log:\n{await _log_tail(client, CHROME_LOG)}"
        )


async def ensure_relay(client, container_key: str, mode: str) -> dict:
    """Ensure the dev-browser relay is running on the desktop in `mode`.

    Reuses a running relay only when its reported `configuredMode` already
    matches — a relay wired to the wrong browser is worse than useless, so a
    mismatch forces a clean restart. Returns the relay's parsed GET / JSON.
    """
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {_VALID_MODES}, got {mode!r}")

    probe = await _probe_url(client, _relay_url())
    existing = probe.data
    if existing and existing.get("configuredMode") == mode:
        _relay_ready.add(container_key)
        return existing

    why = f"configuredMode={existing.get('configuredMode')!r}" if existing else probe.describe()
    log.info("(re)starting dev-browser relay in %s mode (was: %s)", mode, why)

    async with events.span("browser.relay_start", client=client, container_key=container_key) as event:
        event.detail.update({"mode": mode, "why": why})
        await _fire_and_forget(client, _relay_start_script(mode), failure_type=RelayUnavailable)

        deadline = time.monotonic() + RELAY_READY_BUDGET
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            probe = await _probe_url(client, _relay_url())
            if probe.data:
                _relay_ready.add(container_key)
                event.summary = f"relay up in {mode} mode (reports {probe.data.get('mode')!r})"
                return probe.data

        event.summary = f"relay did not answer within {RELAY_READY_BUDGET}s: {probe.describe()}"
        raise RelayUnavailable(
            f"dev-browser relay did not answer on :{RELAY_PORT} within "
            f"{RELAY_READY_BUDGET}s (last probe: {probe.describe()}).\n"
            f"relay log:\n{await _log_tail(client, RELAY_LOG)}"
        )


async def browser_status(client) -> dict:
    """Cheap read-only probe of both endpoints for the API. Never raises.

    `problems` says why a side is missing, in the probe's stage vocabulary, so
    the settings page and the browser_mode tool can distinguish "the desktop
    is unreachable" from "Chrome is not running" instead of showing one grey
    dot for both.
    """
    chrome = await _probe_url(client, _chrome_url("/json/version"))
    relay = await _probe_url(client, _relay_url())
    return {
        "chrome": chrome.data,
        "presentation": "headless" if is_headless(chrome.data) else "headed",
        "relay": relay.data,
        "problems": {
            "chrome": None if chrome.ok else chrome.describe(),
            "relay": None if relay.ok else relay.describe(),
        },
    }


async def ensure_local_browser(client, container_key: str) -> dict:
    """Bring up the desktop-local Chrome and a relay wired to it."""
    chrome = await ensure_chrome(client, container_key)
    relay = await ensure_relay(client, container_key, "local")
    return {"chrome": chrome, "relay": relay}


def _effective_mode(relay: dict | None, fallback: str) -> str:
    """The mode the relay says it is actually running (`local`|`extension`).

    `launch` is the relay's legacy name for driving a local Chrome; normalise it
    so callers only ever see the two-value vocabulary.
    """
    reported = (relay or {}).get("mode")
    if reported == "launch":
        return "local"
    if reported in ("local", "extension"):
        return reported
    return fallback


async def _ensure_browser_locked(client, container_key: str, mode: str) -> dict:
    """Bring up whichever browser `mode` asks for, falling back when it cannot.

    mode is the RELAY vocabulary: "auto" | "local" | "extension".
    Returns at least: {"mode": <effective mode actually running>, "relay": {...}, "chrome": {...}|None}
    where "mode" is one of "local" | "extension".

    `extension`/`auto` prefer the user's own browser but degrade to the cloud
    desktop's Chrome whenever the extension is not attached — a missing user
    browser is the normal case, not an error, so only a failure of BOTH paths
    raises.
    """
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {_VALID_MODES}, got {mode!r}")

    if mode == "local":
        chrome = await ensure_chrome(client, container_key)
        relay = await ensure_relay(client, container_key, "local")
        return {"mode": _effective_mode(relay, "local"), "relay": relay, "chrome": chrome}

    # extension / auto: try the user's own browser first, tolerating a relay
    # that cannot even start (fall through to local rather than surfacing it).
    fallback_reason = None
    try:
        # Auto already selects local when the extension is absent. Keep that
        # single relay alive: switching extension -> local on every skill load
        # discards page identities and leaves the old Chrome tabs orphaned.
        relay = await ensure_relay(client, container_key, "auto")
    except RelayUnavailable as exc:
        relay = None
        fallback_reason = str(exc).splitlines()[0][:200]
        log.warning("relay in %s mode unavailable, falling back to local Chrome: %s", mode, fallback_reason)

    if relay and relay.get("extensionConnected"):
        return {"mode": _effective_mode(relay, "extension"), "relay": relay, "chrome": None}

    # No user browser attached — fall back to the desktop's own Chrome so the
    # agent still has something to drive. Any failure here is a real one.
    chrome = await ensure_chrome(client, container_key)
    relay = await ensure_relay(client, container_key, "auto")
    return {
        "mode": _effective_mode(relay, "local"),
        "relay": relay,
        "chrome": chrome,
        "fallback_reason": fallback_reason,
    }


async def ensure_browser(client, container_key: str, mode: str) -> dict:
    """Bring up a browser while holding the shared desktop lease.

    Browser launch enters the X session and changes the visible desktop. Shell-based
    browser actions can call this without going through `computer`, so the lock
    belongs at this shared boundary rather than only in one caller.
    """
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {_VALID_MODES}, got {mode!r}")
    from core.config import get_config
    from sandbox.browser_runtime import BrowserRuntimeUnavailable, ensure_browser_runtime
    # The tool path keys the browser by session; channel verification keys it
    # by desktop. Label the timeline row with whichever one this is.
    is_desktop = container_key.startswith("ecd-")
    labels = {
        "container_key": container_key,
        "desktop_id": container_key if is_desktop else "",
        "session_id": "" if is_desktop else container_key,
    }
    async with events.span("browser.ensure", client=client, **labels) as event:
        event.detail["requested"] = mode
        try:
            if get_config().sandbox_provider == "wuying":
                # Static runtime work does not touch the GUI. Do it before acquiring
                # the display lease so npm cannot outlive a turn's GUI lease.
                await ensure_browser_runtime(client)
            lease_factory = getattr(client, "desktop_lease", None)
            if lease_factory is None:
                state = await _ensure_browser_locked(client, container_key, mode)
            else:
                async with lease_factory(
                    session_id=container_key,
                    tool_call_id=f"browser-{container_key}",
                    operation="browser",
                ):
                    state = await _ensure_browser_locked(client, container_key, mode)
        except (ChromeUnavailable, RelayUnavailable, BrowserRuntimeUnavailable) as exc:
            # The failure message names the step; the desktop snapshot explains
            # it. Taken after the lease is released — the collector is read-only
            # and needs no display, and the turn has already failed. The span
            # closes after this, so its row cites the snapshot.
            from sandbox.diag import capture_failure
            await capture_failure(
                client, container_key=container_key, session_id=labels["session_id"],
                desktop_id=labels["desktop_id"], reason=type(exc).__name__, error=exc,
            )
            raise
        _describe_state(event, mode, state)
        return state


def _describe_state(event, requested: str, state: dict) -> None:
    """Fill the browser.ensure row from what actually came up."""
    chrome = state.get("chrome") or {}
    relay = state.get("relay") or {}
    presentation = "headless" if is_headless(chrome) else ("headed" if chrome else "user")
    event.summary = f"{requested} -> {state.get('mode')} ({presentation})"
    if state.get("fallback_reason"):
        event.summary += f"; fell back: {state['fallback_reason']}"
    event.detail.update({
        "effective": state.get("mode"),
        "presentation": presentation,
        "chrome": chrome.get("Browser"),
        "relay_mode": relay.get("mode"),
        "extension_connected": relay.get("extensionConnected"),
        "fallback_reason": state.get("fallback_reason"),
    })
