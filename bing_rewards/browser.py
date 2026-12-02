# SPDX-FileCopyrightText: 2020 jack-mil
#
# SPDX-License-Identifier: MIT

"""Chrome process and WebDriver lifecycle helpers."""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.edge.options import Options as EdgeOptions

from bing_rewards import options as app_options
from bing_rewards.log import get_logger

if TYPE_CHECKING:
    from argparse import Namespace

if os.name == 'posix':
    import signal

log = get_logger('browser')

# Drivers that must be quit if the process exits unexpectedly (Ctrl-C, ESC,
# an exception in the worker thread). Without this, Chrome stays behind.
_ACTIVE_DRIVERS: set[Any] = set()


def register_driver(driver: Any) -> None:
    _ACTIVE_DRIVERS.add(driver)


def unregister_driver(driver: Any) -> None:
    _ACTIVE_DRIVERS.discard(driver)


def cleanup_drivers() -> None:
    """Best-effort quit of every driver still registered."""
    for driver in list(_ACTIVE_DRIVERS):
        with contextlib.suppress(Exception):
            driver.quit()
    _ACTIVE_DRIVERS.clear()


atexit.register(cleanup_drivers)


# Leftover lock markers from a crashed Chrome that still block the next start
# (common Windows failure mode: DevToolsActivePort file doesn't exist).
_STALE_PROFILE_LOCK_NAMES = (
    'lockfile',
    'SingletonLock',
    'SingletonCookie',
    'SingletonSocket',
    'DevToolsActivePort',
)


def find_edge_binary() -> Path | None:
    """Return the Microsoft Edge executable if installed, else ``None``."""
    candidates = [
        Path(os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)'))
        / 'Microsoft'
        / 'Edge'
        / 'Application'
        / 'msedge.exe',
        Path(os.environ.get('PROGRAMFILES', r'C:\Program Files'))
        / 'Microsoft'
        / 'Edge'
        / 'Application'
        / 'msedge.exe',
        Path(os.environ.get('LOCALAPPDATA', ''))
        / 'Microsoft'
        / 'Edge'
        / 'Application'
        / 'msedge.exe',
    ]
    which = shutil.which('msedge') or shutil.which('microsoft-edge')
    if which:
        candidates.insert(0, Path(which))
    for path in candidates:
        if path.is_file():
            return path
    return None


def edge_desktop_agent(edge_binary: Path | None = None) -> str:
    """Build a current desktop Edge UA (``Edg/`` token, matching binary version)."""
    version = '158.0.0.0'
    binary = edge_binary or find_edge_binary()
    if binary is not None:
        try:
            # Edge keeps a versioned folder next to msedge.exe (e.g. 158.0.4370.45).
            for child in binary.parent.iterdir():
                name = child.name
                # Edge version folders look like ``158.0.4370.45`` (at least major.minor.patch).
                min_dots = 2
                if child.is_dir() and name[0].isdigit() and name.count('.') >= min_dots:
                    version = name
                    break
        except OSError:
            pass
    chrome_major = version.split('.', 1)[0]
    return (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        f'Chrome/{chrome_major}.0.0.0 Safari/537.36 Edg/{version}'
    )


def headless_profile_dir(options: Namespace) -> Path:
    """Resolve the persistent User Data dir used for headless runs.

    This is a DEDICATED dir (next to config.json), NOT your real Chrome
    profile. Your real profile cannot be reused: chromedriver crashes on
    it (DevToolsActivePort), copies of it lose the login to app-bound
    encryption, and remote-debugging attach is blocked by Chrome for the
    default data directory. A dedicated dir + one-time `--setup-login`
    is the reliable path.
    """
    custom = getattr(options, 'user_data_dir', None)
    if custom:
        p = Path(custom)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if env_dir := os.environ.get('CHROME_USER_DATA_DIR'):
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    p = app_options.config_location().parent / 'chrome-headless-profile'
    p.mkdir(parents=True, exist_ok=True)
    return p


def edge_profile_dir(options: Namespace) -> Path:
    """Dedicated Edge profile for ``--setup-login`` (Rewards requires Edge)."""
    custom = getattr(options, 'user_data_dir', None)
    if custom:
        p = Path(custom)
        p.mkdir(parents=True, exist_ok=True)
        return p
    p = app_options.config_location().parent / 'edge-login-profile'
    p.mkdir(parents=True, exist_ok=True)
    return p


def clear_stale_profile_locks(profile_dir: Path) -> list[str]:
    """Remove leftover Chrome lock files that block Selenium from starting.

    Safe when no live Chrome process holds the dedicated profile. Returns the
    names of files that were removed (empty when nothing was stale).
    """
    removed: list[str] = []
    for name in _STALE_PROFILE_LOCK_NAMES:
        path = profile_dir / name
        if not path.exists():
            continue
        try:
            path.unlink()
        except OSError as e:
            log.debug('Could not remove stale lock %s: %s', path, e)
            continue
        removed.append(name)
    if removed:
        log.info('Cleared stale Chrome profile lock(s): %s', ', '.join(removed))
    return removed


def terminate_profile_chrome_processes(profile_dir: Path) -> int:
    """Kill Chrome processes whose command line references ``profile_dir``.

    Only the dedicated bing-rewards profile is targeted — never the user's
    normal Chrome ``User Data`` directory. Returns the number of PIDs signaled.
    """
    target = str(profile_dir.resolve())
    needle = target.lower().replace('/', '\\')
    killed = 0

    if os.name == 'nt':
        script = (
            '$needle = $args[0]; '
            'Get-CimInstance Win32_Process | '
            "Where-Object { $_.Name -in @('chrome.exe','msedge.exe') } | "
            'ForEach-Object { '
            '  $cmd = $_.CommandLine; '
            '  if ($cmd -and $cmd.ToLower().Replace("/","\\").Contains($needle)) { '
            '    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; '
            '    $_.ProcessId '
            '  } '
            '}'
        )
        try:
            result = subprocess.run(
                ['powershell', '-NoProfile', '-Command', script, needle],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            log.debug('Could not enumerate profile Chrome processes: %s', e)
            return 0
        for line in result.stdout.splitlines():
            if line.strip().isdigit():
                killed += 1
    else:
        try:
            result = subprocess.run(
                ['pgrep', '-af', 'chrome'],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            log.debug('Could not enumerate profile Chrome processes: %s', e)
            return 0
        for line in result.stdout.splitlines():
            low = line.lower()
            if target.lower() not in low and needle not in low.replace('/', '\\'):
                continue
            pid_s = line.split(None, 1)[0]
            if not pid_s.isdigit():
                continue
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(int(pid_s), signal.SIGTERM)
                killed += 1

    if killed:
        log.warning(
            'Terminated %d leftover Chrome process(es) holding profile %s',
            killed,
            profile_dir,
        )
        time.sleep(1.0)
    return killed


def _is_chrome_profile_start_failure(exc: BaseException) -> bool:
    """Return True for the common crashed-profile / DevToolsActivePort failures."""
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            'already in use',
            'user data directory',
            'devtoolsactiveport',
            'no longer running',
            'failed to start',
        )
    )


def reset_corrupt_profile_dir(profile_dir: Path) -> Path | None:
    """Move a corrupt Chrome user-data dir aside so the next start is fresh.

    Returns the backup path on success, or ``None`` if the rename failed.
    """
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = profile_dir.with_name(f'{profile_dir.name}.broken-{stamp}')
    try:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        profile_dir.rename(backup)
        profile_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.warning('Could not reset corrupt profile dir %s: %s', profile_dir, e)
        return None
    log.warning(
        'Chrome profile at %s was corrupt and was moved to %s. '
        'Re-run --setup-login to restore the Microsoft session.',
        profile_dir,
        backup,
    )
    return backup


def resolve_profile(options: Namespace) -> str:
    """Return the current Chrome profile name as a single string."""
    profile = getattr(options, 'profile', 'Default')
    if isinstance(profile, (list, tuple)):
        return profile[0] if profile else 'Default'
    return profile or 'Default'


def _build_chrome_options(
    options: Namespace,
    agent: str,
    *,
    headed: bool,
    profile_dir: Path,
) -> ChromeOptions:
    chrome_options = ChromeOptions()
    chrome_options.add_argument(f'--user-agent={agent}')
    if not headed:
        # NOTE: `chrome_options.headless = True` was removed in Selenium 4.x.
        # It silently did nothing, so Chrome launched headed. The flag must
        # be passed explicitly. (Do NOT add excludeSwitches/useAutomation
        # tweaks here: they break networking when a profile is attached.)
        chrome_options.add_argument('--headless=new')
    chrome_options.add_argument('--disable-gpu')
    chrome_options.add_argument('--no-sandbox')
    chrome_options.add_argument('--disable-dev-shm-usage')
    # Force a free debugging port so chromedriver can find DevToolsActivePort
    # after a previous crash left the profile half-locked.
    chrome_options.add_argument('--remote-debugging-port=0')
    chrome_options.add_argument(f'--window-size={options.window_size}')

    profile = resolve_profile(options)
    if profile:
        chrome_options.add_argument(f'--profile-directory={profile}')
    chrome_options.add_argument(f'--user-data-dir={profile_dir}')

    # Respect custom browser binary (--exe / browser_path) if provided
    browser_path = getattr(options, 'browser_path', None)
    if browser_path and str(browser_path) not in ('chrome', 'chrome.exe'):
        chrome_options.binary_location = str(browser_path)
    return chrome_options


def create_chrome_driver(options: Namespace, agent: str, headed: bool = False):
    """Create and return a Chrome WebDriver using the persistent profile.

    Always uses the dedicated `--user-data-dir` so the Microsoft login
    (saved via `--setup-login`) is present. Without persistence Selenium
    gets a fresh anonymous profile and Bing awards no points.

    If the existing profile crashes on start (DevToolsActivePort), it is moved
    aside once and Chrome is retried with a clean directory.
    """
    profile_dir = headless_profile_dir(options)
    # Zombie crashpad/gpu processes from a previous crash hold the profile open
    # on Windows and cause DevToolsActivePort failures on the next start.
    if (profile_dir / 'lockfile').exists() or (profile_dir / 'SingletonLock').exists():
        terminate_profile_chrome_processes(profile_dir)
    clear_stale_profile_locks(profile_dir)
    chrome_options = _build_chrome_options(options, agent, headed=headed, profile_dir=profile_dir)

    try:
        driver = webdriver.Chrome(options=chrome_options)
    except Exception as e:
        if not _is_chrome_profile_start_failure(e):
            raise
        terminate_profile_chrome_processes(profile_dir)
        clear_stale_profile_locks(profile_dir)
        backup = reset_corrupt_profile_dir(profile_dir)
        if backup is None:
            log.error(
                'Chrome could not start with the persistent headless profile at %s. '
                'Close any other bing-rewards Chrome window using that profile, '
                'or delete the profile dir and re-run --setup-login.',
                profile_dir,
            )
            raise
        chrome_options = _build_chrome_options(
            options, agent, headed=headed, profile_dir=profile_dir
        )
        try:
            driver = webdriver.Chrome(options=chrome_options)
        except Exception:
            log.error(
                'Chrome still could not start after resetting the profile at %s. '
                'Re-run --setup-login, or pass --user-data-dir to a writable path.',
                profile_dir,
            )
            raise
    register_driver(driver)
    return driver


def _build_edge_options(
    options: Namespace,
    agent: str,
    *,
    headed: bool,
    profile_dir: Path,
    edge_binary: Path,
) -> EdgeOptions:
    edge_options = EdgeOptions()
    # Empty agent => keep Edge's native UA (best for rewards.bing.com).
    if agent:
        edge_options.add_argument(f'--user-agent={agent}')
    if not headed:
        edge_options.add_argument('--headless=new')
    edge_options.add_argument('--disable-gpu')
    edge_options.add_argument('--no-sandbox')
    edge_options.add_argument('--disable-dev-shm-usage')
    edge_options.add_argument('--remote-debugging-port=0')
    edge_options.add_argument(f'--window-size={options.window_size}')
    profile = resolve_profile(options)
    if profile:
        edge_options.add_argument(f'--profile-directory={profile}')
    edge_options.add_argument(f'--user-data-dir={profile_dir}')
    edge_options.binary_location = str(edge_binary)
    return edge_options


def create_edge_driver(options: Namespace, agent: str = '', headed: bool = True):
    """Create an Edge WebDriver for Rewards login (dashboard requires Edge)."""
    edge_binary = find_edge_binary()
    if edge_binary is None:
        raise FileNotFoundError(
            'Microsoft Edge was not found. Install Edge, or pass --exe to a Chromium browser.'
        )

    profile_dir = edge_profile_dir(options)
    if (profile_dir / 'lockfile').exists() or (profile_dir / 'SingletonLock').exists():
        terminate_profile_chrome_processes(profile_dir)
    clear_stale_profile_locks(profile_dir)

    edge_options = _build_edge_options(
        options, agent, headed=headed, profile_dir=profile_dir, edge_binary=edge_binary
    )

    try:
        driver = webdriver.Edge(options=edge_options)
    except Exception as e:
        if not _is_chrome_profile_start_failure(e):
            raise
        terminate_profile_chrome_processes(profile_dir)
        clear_stale_profile_locks(profile_dir)
        backup = reset_corrupt_profile_dir(profile_dir)
        if backup is None:
            log.error(
                'Edge could not start with profile %s. Close other Edge windows '
                'using that profile, or delete the dir and retry --setup-login.',
                profile_dir,
            )
            raise
        edge_options = _build_edge_options(
            options, agent, headed=headed, profile_dir=profile_dir, edge_binary=edge_binary
        )
        driver = webdriver.Edge(options=edge_options)
    register_driver(driver)
    return driver


@contextlib.contextmanager
def chrome_driver(options: Namespace, agent: str, headed: bool = False):
    """Yield a Chrome driver and always quit it afterwards."""
    driver = create_chrome_driver(options, agent, headed=headed)
    try:
        yield driver
    finally:
        with contextlib.suppress(Exception):
            driver.quit()
        unregister_driver(driver)


@contextlib.contextmanager
def edge_driver(options: Namespace, agent: str, headed: bool = True):
    """Yield an Edge driver and always quit it afterwards."""
    driver = create_edge_driver(options, agent, headed=headed)
    try:
        yield driver
    finally:
        with contextlib.suppress(Exception):
            driver.quit()
        unregister_driver(driver)


def browser_cmd(exe: Path | str, agent: str, profile: str = '', headless: bool = False) -> list[str]:
    """Validate command to open a Chrome-compatible browser with user-agent `agent`."""
    exe = Path(exe)
    if exe.is_file():
        cmd = [str(exe.resolve())]
    elif pth := shutil.which(str(exe)):
        cmd = [str(pth)]
    else:
        log.error(
            'Command "%s" could not be found. '
            'Make sure it is available on PATH, '
            'or use the --exe flag to give an absolute path.',
            exe,
        )
        raise SystemExit(1)

    # NOTE: no shell is involved, so quotes must not be embedded in the
    # argument - otherwise they become part of the user agent string.
    cmd.extend(['--new-window', f'--user-agent={agent}'])
    # Switch to non default profile if supplied with valid string
    # NO CHECKING IS DONE if the profile exists
    if profile:
        cmd.append(f'--profile-directory={profile}')
    if os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland':
        cmd.append('--ozone-platform=x11')
    if headless:
        # --headless=new is the current headless mode in Chrome
        cmd.append('--headless=new')
        cmd.extend(['--disable-gpu', '--no-sandbox'])
    return cmd


def open_browser(cmd: list[str]) -> subprocess.Popen:
    """Open a browser, returning the process handle.

    Exits if the command cannot be started.
    """
    try:
        # Only if a new window should be opened
        if os.name == 'posix':
            chrome = subprocess.Popen(
                cmd,
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            chrome = subprocess.Popen(cmd)
    except OSError as e:
        log.error('Unexpected error: %s', e)
        log.error("Running command: '%s'", ' '.join(cmd))
        raise SystemExit(1) from e

    log.info('Opening browser [%s]', chrome.pid)
    return chrome


def close_browser(chrome: subprocess.Popen | None) -> None:
    """Close the browser process if it exists and is still running."""
    if chrome is None:
        return

    if chrome.poll() is not None:  # Check if the process has already terminated
        log.debug('Browser [%s] has already terminated.', chrome.pid)
        return

    log.info('Closing browser [%s]', chrome.pid)
    try:
        if os.name == 'posix':
            os.killpg(chrome.pid, signal.SIGTERM)
            # Wait for process termination to avoid zombies
            chrome.wait(timeout=5)
        else:
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(chrome.pid)],
                capture_output=True,
                check=True,  # raise exception if taskkill fails
                timeout=5,
            )
    except ProcessLookupError:
        log.debug('Browser process [%s] not found (already closed).', chrome.pid)
    except subprocess.CalledProcessError as e:
        log.warning('Error closing browser [%s]: %s', chrome.pid, e)
        if e.stderr:
            log.debug('Stderr: %s', e.stderr.decode(errors='replace'))
    except subprocess.TimeoutExpired:
        log.warning('Timeout while closing browser [%s].', chrome.pid)
    except OSError as e:
        log.warning('Error closing browser [%s]: %s', chrome.pid, e)


def driver_quit(driver: Any) -> None:
    """Quit a Selenium driver, ignoring teardown errors."""
    if driver is None:
        return
    with contextlib.suppress(Exception):
        driver.quit()
    unregister_driver(driver)


# Cookies set by the Microsoft identity/Rewards flows. The dedicated profile
# is only used for bing.com sign-in, so unrelated sites' cookies must not be
# exported into the session file.
MICROSOFT_COOKIE_DOMAINS = (
    'bing.com',
    'microsoft.com',
    'microsoftonline.com',
    'live.com',
    'msn.com',
)


def _is_microsoft_cookie_domain(domain: str) -> bool:
    """Return True for hosts on a Microsoft domain (including subdomains)."""
    host = domain.lower().lstrip('.')
    return any(host == suffix or host.endswith(f'.{suffix}') for suffix in MICROSOFT_COOKIE_DOMAINS)


def _cookie_domain_priority(domain: str) -> int:
    """Lower score wins when the same cookie name exists on multiple hosts.

    Identity cookies on ``.live.com`` / ``.microsoft.com`` must not be
    overwritten by same-named Bing cookies during flat name→value export.
    """
    host = domain.lower().lstrip('.')
    for index, suffix in enumerate(
        ('live.com', 'microsoftonline.com', 'microsoft.com', 'bing.com', 'msn.com')
    ):
        if host == suffix or host.endswith(f'.{suffix}'):
            return index
    return len(MICROSOFT_COOKIE_DOMAINS)


def driver_cookie_records(driver: Any) -> list[dict[str, object]]:
    """Extract Microsoft cookies with domain/path metadata (CDP preferred).

    Flat name→value maps lose Bing vs live.com duplicates (e.g. ANON/NAP) and
    break panelflyout auth. Prefer this for :func:`save_cookies`.
    """
    records: list[dict[str, object]] = []

    try:
        raw = driver.execute_cdp_cmd('Network.getAllCookies', {})
        entries = raw.get('cookies', []) if isinstance(raw, dict) else []
    except Exception:  # noqa: BLE001 - CDP is Chrome-only; other drivers fall back
        log.debug('CDP cookie export unavailable; using current-page cookies')
        entries = []

    for cookie in entries:
        name = cookie.get('name')
        value = cookie.get('value')
        domain = str(cookie.get('domain', ''))
        if not (name and value is not None and _is_microsoft_cookie_domain(domain)):
            continue
        # Bing sets MSPAuth=Disabled as a placeholder; it is not a session.
        if str(name) in {'MSPAuth', 'MSPProf'} and str(value) in {'Disabled', 'disabled'}:
            continue
        records.append(
            {
                'name': str(name),
                'value': str(value),
                'domain': domain,
                'path': str(cookie.get('path') or '/'),
                'secure': bool(cookie.get('secure')),
                'httpOnly': bool(cookie.get('httpOnly')),
            }
        )

    if records:
        return records

    try:
        for cookie in driver.get_cookies():
            name = cookie.get('name')
            value = cookie.get('value')
            if name and value is not None:
                if str(name) in {'MSPAuth', 'MSPProf'} and str(value) in {'Disabled', 'disabled'}:
                    continue
                records.append(
                    {
                        'name': str(name),
                        'value': str(value),
                        'domain': str(cookie.get('domain') or ''),
                        'path': str(cookie.get('path') or '/'),
                        'secure': bool(cookie.get('secure')),
                        'httpOnly': bool(cookie.get('httpOnly')),
                    }
                )
    except Exception:  # noqa: BLE001 - cookie extraction is best-effort
        log.debug('Could not extract cookies from driver')
    return records


def driver_cookies(driver: Any) -> dict[str, str]:
    """Extract Microsoft session cookies as a flat name→value map.

    Prefer :func:`driver_cookie_records` for persistence / HTTP. Flat export
    collapses duplicates with Bing-safe ranking via
    :func:`bing_rewards.rewards.http.records_to_flat`.
    """
    records = driver_cookie_records(driver)
    if not records:
        return {}
    # Local import avoids a hard cycle at module import time.
    from bing_rewards.rewards.http import records_to_flat  # noqa: PLC0415

    return records_to_flat(records)


if __name__ == '__main__':  # pragma: no cover - manual smoke helper
    sys.exit('This module is not a script.')
