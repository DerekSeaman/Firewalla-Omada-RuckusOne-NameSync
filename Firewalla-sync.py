#!/usr/bin/env python3
"""Firewalla MAC Sync

Syncs device names from the Firewalla cloud API to network management platforms.

Currently supported platforms
------------------------------
  omada   TP-Link Omada controller (via direct REST API)
  ruckus  Ruckus One cloud controller (via REST API)

Adding a new platform
---------------------
1.  Subclass ``Platform`` and set ``platform_name``.
2.  Implement ``set_device_name(mac, name) -> Outcome``:
      ``mac``  is lowercase colon-separated.
      ``name`` is already sanitized by ``sanitize_name``.
      Return ``Outcome.UPDATED``, ``NOT_FOUND``, ``FAILED``, or
      ``UNREACHABLE`` when the platform gave no usable answer.
3.  Override ``sanitize_name(name) -> str`` if the platform has naming
    restrictions. Return an empty string if the name cannot be made
    valid — the device will be reported as SKIPPED (not a failure).
4.  Override ``fetch_known_macs() -> set | None`` to restrict syncing to
    MACs your platform already knows about. Return ``None`` to attempt
    sync for every device; return a set to restrict to those MACs only.
5.  Override ``fetch_existing_names() -> dict[str, str]`` to enable skip-if-unchanged.
    Return a dict of lowercase colon-separated MAC -> current sanitized name
    (``_normalize_mac`` converts other MAC formats).
6.  Add required ``secrets.conf`` keys to ``PLATFORM_REQUIRED_KEYS``.
7.  Register your class in ``PLATFORM_REGISTRY``.

See the ``Platform`` docstring for full details.
"""

from __future__ import annotations

import argparse
import configparser
import os
import re
import sys
import time
import traceback
import unicodedata
import warnings
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum

import requests

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONFIG_FILE = 'secrets.conf'
# \Z, not $: '$' also matches just before a trailing newline.
MAC_PATTERN    = re.compile(r'^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\Z')
MSP_ID_PATTERN = re.compile(r'^[a-zA-Z0-9-]+\Z')
_MAC_SEPARATORS = re.compile(r'[-:.]')
_MAC_HEX        = re.compile(r'^[0-9a-fA-F]{12}\Z')
_WHITESPACE     = re.compile(r'\s+')
# Line breaks, tabs and other control characters inside a device name
_CONTROL_CHARS  = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]+')

# Accepted spellings for true/false settings in secrets.conf
_TRUE_VALUES  = frozenset({'true', 'yes', '1', 'on'})
_FALSE_VALUES = frozenset({'false', 'no', '0', 'off'})

# URL template for the Firewalla MSP device-list endpoint.
# FIREWALLA_MSP_ID in secrets.conf is substituted at runtime.
FIREWALLA_DEVICES_URL = 'https://{msp_id}.firewalla.net/v2/devices'

# Config keys always required, regardless of which platforms are selected
BASE_REQUIRED_KEYS = ['FIREWALLA_API_TOKEN', 'FIREWALLA_MSP_ID']

# Config keys required per platform — only validated when that platform is active
PLATFORM_REQUIRED_KEYS: dict[str, list[str]] = {
    'omada': ['OMADA_URL', 'OMADA_USERNAME', 'OMADA_PASSWORD'],
    'ruckus': [
        'RUCKUS_CLIENT_ID',
        'RUCKUS_CLIENT_SECRET',
        'RUCKUS_TENANT_ID',
        'RUCKUS_REGION',
    ],
}

_FIREWALLA_REQUEST_TIMEOUT = 10   # seconds for all Firewalla HTTP requests
_OMADA_REQUEST_TIMEOUT     = 10   # seconds for all Omada HTTP requests
_OMADA_NOT_FOUND_CODE      = -41011  # Omada error code when the client MAC is unknown
# Omada error code when the login session is no longer valid. Taken from
# community reports, not official documentation; if it is wrong the
# re-login below simply never triggers.
_OMADA_SESSION_ENDED_CODE  = -1200
_OMADA_PAGE_SIZE           = 100
_RUCKUS_REQUEST_TIMEOUT    = 10   # seconds for all Ruckus HTTP requests
_RUCKUS_PAGE_SIZE          = 100

# Upper bound on pages fetched from any paginated endpoint, so an API that
# ignores the page parameter can't loop forever.
_MAX_PAGES = 1000

# Replies that mean "try again shortly": rate limiting and gateway errors.
_RETRY_STATUSES     = frozenset({429, 502, 503, 504})
_MAX_STATUS_RETRIES = 2    # extra attempts after one of those replies
_MAX_RETRY_WAIT     = 30   # seconds; cap on a Retry-After the server asks for

# Devices in a row with no usable answer (connection error, timeout, or a
# 429/5xx that outlasted its retries) after which a platform is abandoned
# for this run, instead of waiting out the same delays for every device left.
_MAX_UNANSWERED = 3

# Allowlist for RUCKUS_REGION — any other value is rejected at startup.
_RUCKUS_VALID_REGIONS     = frozenset({'us', 'eu', 'asia'})
# RUCKUS_TENANT_ID must be exactly 32 hex characters (as shown in the portal URL).
_RUCKUS_TENANT_ID_PATTERN = re.compile(r'^[0-9a-fA-F]{32}\Z')

# Process exit codes — used by sys.exit() and SyncError.exit_code.
EXIT_CONFIG_ERROR  = 1   # missing or invalid configuration
EXIT_AUTH_ERROR    = 2   # authentication failure
EXIT_API_ERROR     = 3   # network or API error
EXIT_SYNC_FAILURES = 4   # sync ran, but one or more devices failed to update
EXIT_UNEXPECTED    = 5   # internal error (bug) — a traceback is printed

# ---------------------------------------------------------------------------
# ANSI colour codes
# Automatically disabled when stdout is not a TTY (e.g. piped output, cron)
# or when the NO_COLOR environment variable is set (https://no-color.org)
# ---------------------------------------------------------------------------

_USE_COLOUR = sys.stdout.isatty() and not os.environ.get('NO_COLOR')
GREEN  = '\033[1;92m' if _USE_COLOUR else ''
YELLOW = '\033[1;93m' if _USE_COLOUR else ''
RED    = '\033[1;91m' if _USE_COLOUR else ''
CYAN   = '\033[1;96m' if _USE_COLOUR else ''
BOLD   = '\033[1m'    if _USE_COLOUR else ''
RESET  = '\033[0m'    if _USE_COLOUR else ''

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SyncError(Exception):
    """Fatal error raised by platform code; caught in main() to exit cleanly.

    Prefer raising this over calling sys.exit() inside platform methods so
    that callers can catch, log, and choose the exit code.
    """

    def __init__(self, message: str, exit_code: int = EXIT_CONFIG_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class Outcome(str, Enum):
    """Result of pushing one device name; returned by ``set_device_name``.

    A ``str`` subclass, so a platform that returns the plain strings
    (``'updated'``, ``'not_found'``…) keeps working.
    """

    UPDATED     = 'updated'       # name pushed successfully
    NOT_FOUND   = 'not_found'     # MAC is not known to the platform
    UNREACHABLE = 'unreachable'   # no usable answer: connection error, timeout,
                                  # or a 429/5xx that outlasted its retries
    FAILED      = 'failed'        # any other error


@dataclass
class SyncCounts:
    """One platform's tally, shown in its summary line."""

    total: int
    updated: int = 0
    unchanged: int = 0
    not_found: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def not_attempted(self) -> int:
        """Devices never reached because the run ended early."""
        handled = (self.updated + self.unchanged + self.not_found
                   + self.skipped + self.failed)
        return self.total - handled


# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------


def _retry_wait(response, attempt: int) -> float:
    """Seconds to wait before repeating a request that got a retryable status."""
    retry_after = str(response.headers.get('Retry-After', ''))
    if retry_after.isdigit():
        return min(int(retry_after), _MAX_RETRY_WAIT)
    return 2 * (attempt + 1)   # 2 s, then 4 s


def _request_with_retry(request_fn):
    """Call request_fn(), retrying transient failures.

    A connection-level error (ConnectionError, Timeout) is retried once after
    2 s; a second one propagates. A 429, 502, 503 or 504 reply is retried up
    to twice more, waiting for the server's Retry-After (capped) or 2 s then
    4 s. Any other HTTP error response is returned as-is for the caller.
    """
    for attempt in range(_MAX_STATUS_RETRIES + 1):
        try:
            response = request_fn()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            time.sleep(2)
            response = request_fn()
        if response.status_code not in _RETRY_STATUSES or attempt == _MAX_STATUS_RETRIES:
            break
        time.sleep(_retry_wait(response, attempt))
    return response


def _status_of(exc: Exception) -> int | None:
    """HTTP status carried by a requests exception, or None."""
    return getattr(getattr(exc, 'response', None), 'status_code', None)


def _describe_error(exc: Exception) -> str:
    """Describe a failed request in a few words, without its URL.

    str() of a requests exception embeds the full URL, which for Ruckus One
    includes the tenant ID, and buries the cause in a long message.
    """
    status = _status_of(exc)
    if status is not None:
        return f"HTTP {status}"
    if isinstance(exc, requests.exceptions.SSLError):   # a ConnectionError subclass
        return "TLS certificate verification failed"
    if isinstance(exc, requests.exceptions.Timeout):
        return "no answer within the timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "could not connect"
    if 'JSONDecodeError' in type(exc).__name__:
        return "the reply was not valid JSON"
    if isinstance(exc, requests.exceptions.RequestException):
        return type(exc).__name__
    return str(exc)


def _no_usable_answer(exc: Exception) -> bool:
    """True if ``exc`` means the service is down or overloaded, not that it refused."""
    return (isinstance(exc, (requests.exceptions.ConnectionError,
                             requests.exceptions.Timeout))
            or _status_of(exc) in _RETRY_STATUSES)


def _paginate(fetch_page, first_page: int = 0, what: str = 'results'):
    """Yield each page's rows from ``fetch_page(page) -> (rows, is_last)``.

    Stops when ``is_last`` is true, on an empty page, or on a page identical
    to the one before it (the API ignoring the page number). A short page is
    not the end, because the API may cap the page size below what was asked
    for; nor is a page of already-seen rows, because a row can be listed twice.
    Gives up with a warning after ``_MAX_PAGES`` pages.
    """
    previous = None
    for page in range(first_page, first_page + _MAX_PAGES):
        rows, is_last = fetch_page(page)
        if not rows or rows == previous:
            return
        yield rows
        if is_last:
            return
        previous = rows
    print(f"\n  Warning: stopped after {_MAX_PAGES} pages of {what}.", file=sys.stderr)


def _normalize_mac(mac: object) -> str:
    """Return ``mac`` as lowercase colon-separated, or ``''`` if it isn't a MAC.

    Accepts colon-, hyphen- or dot-separated forms and bare hex, so MACs from
    platform APIs compare equal to the colon-separated Firewalla format.
    """
    if not isinstance(mac, str):
        return ''
    digits = _MAC_SEPARATORS.sub('', mac)
    if not _MAC_HEX.match(digits):
        return ''
    digits = digits.lower()
    return ':'.join(digits[i:i + 2] for i in range(0, 12, 2))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def load_config() -> configparser.SectionProxy:
    """Load and return configuration from secrets.conf.

    configparser's DEFAULT section is special: keys defined under [DEFAULT]
    are merged into every other section and accessible via config['DEFAULT'].
    We use it as a flat key-value store, which is the simplest pattern for
    a single-section config file like secrets.conf.

    Interpolation is disabled so secrets containing ``%`` are read literally.
    """
    config = configparser.ConfigParser(interpolation=None)
    try:
        # Opened here rather than with config.read(), which treats a file it
        # can't open as missing. utf-8-sig: read UTF-8 whatever the locale,
        # and tolerate a leading BOM.
        with open(CONFIG_FILE, encoding='utf-8-sig') as config_file:
            config.read_file(config_file)
    except FileNotFoundError:
        print(f"Error: Config file '{CONFIG_FILE}' not found.", file=sys.stderr)
        print(f"       Copy secrets.conf.example to {CONFIG_FILE} "
              f"and fill in your values.", file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)
    except OSError as e:
        print(f"Error: Config file '{CONFIG_FILE}' could not be read "
              f"({e.strerror or e}).", file=sys.stderr)
        print("       Check that the user running this script may read it.",
              file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)
    except configparser.MissingSectionHeaderError:
        print(f"Error: '{CONFIG_FILE}' is missing a [DEFAULT] section header.",
              file=sys.stderr)
        print("       The first line of the file must be: [DEFAULT]", file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)
    except configparser.Error as e:
        print(f"Error: Could not parse '{CONFIG_FILE}': {e}", file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)
    except UnicodeDecodeError as e:
        print(f"Error: '{CONFIG_FILE}' is not valid UTF-8 text ({e}).", file=sys.stderr)
        print("       Re-save the file with UTF-8 encoding.", file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)

    _warn_if_config_readable_by_others()
    return config['DEFAULT']


def _warn_if_config_readable_by_others() -> None:
    """Warn (but continue) when secrets.conf is accessible to group or others."""
    if os.name != 'posix':
        return
    try:
        mode = os.stat(CONFIG_FILE).st_mode
    except OSError:
        return
    if mode & 0o077:
        print(f"Warning: '{CONFIG_FILE}' is readable by other users. "
              f"Restrict it with: chmod 600 {CONFIG_FILE}", file=sys.stderr)


def validate_config(config: configparser.SectionProxy, platforms: list[str]) -> None:
    """Exit with a clear message if any required config keys are missing."""
    required = list(BASE_REQUIRED_KEYS)
    for platform in platforms:
        required.extend(PLATFORM_REQUIRED_KEYS.get(platform, []))

    missing = [key for key in required if not config.get(key)]
    if missing:
        print("Error: The following required keys are missing from secrets.conf:",
              file=sys.stderr)
        for key in missing:
            print(f"  - {key}", file=sys.stderr)
        print("\nSee secrets.conf.example for a complete reference.", file=sys.stderr)
        sys.exit(EXIT_CONFIG_ERROR)


# ---------------------------------------------------------------------------
# Firewalla
# ---------------------------------------------------------------------------


def fetch_firewalla_devices(
    api_token: str, msp_id: str,
) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """Fetch all devices from the Firewalla cloud API.

    Returns ``(devices, ignored)``. ``devices`` is a list of (name, mac)
    tuples, filtered to valid MAC addresses and non-blank string names
    (surrounding whitespace is trimmed). ``ignored`` maps each reason an
    entry was left out to how many entries it applied to, so a change in
    the API's format can't silently hide devices.

    ``msp_id`` is the subdomain portion of your MSP URL, e.g. ``your-msp-id``
    from ``https://your-msp-id.firewalla.net``.  Set it as ``FIREWALLA_MSP_ID``
    in secrets.conf.
    """
    if not MSP_ID_PATTERN.match(msp_id):
        raise SyncError(
            "Error: FIREWALLA_MSP_ID contains invalid characters "
            "(only letters, numbers, and hyphens are allowed).",
            EXIT_CONFIG_ERROR,
        )
    url = FIREWALLA_DEVICES_URL.format(msp_id=msp_id)
    headers = {'Authorization': f'Token {api_token}'}
    try:
        response = _request_with_retry(
            lambda: requests.get(url, headers=headers, timeout=_FIREWALLA_REQUEST_TIMEOUT)
        )
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        status = _status_of(e)
        if status in (401, 403):
            raise SyncError(
                f"Error: Firewalla rejected the API token (HTTP {status}). "
                "Check FIREWALLA_API_TOKEN in secrets.conf.",
                EXIT_AUTH_ERROR,
            ) from e
        hint = (" Check FIREWALLA_MSP_ID and your network connection."
                if status is None else '')
        raise SyncError(
            f"Error: Could not fetch Firewalla devices ({_describe_error(e)}).{hint}",
            EXIT_API_ERROR,
        ) from e

    if not isinstance(data, list):
        raise SyncError(
            f"Error: Unexpected Firewalla API response — "
            f"expected a list, got {type(data).__name__}.",
            EXIT_API_ERROR,
        )

    result = []
    ignored: dict[str, int] = {}
    for device in data:
        if not isinstance(device, dict):
            reason = 'not in the expected format'
        elif not isinstance(device.get('mac'), str) or not MAC_PATTERN.match(device['mac']):
            reason = 'with a missing or invalid MAC'
        elif not isinstance(device.get('name'), str):
            reason = 'without a name'
        else:
            # A line break or other control character in a name would split log
            # lines and be pushed to the platforms as-is; make each run one space.
            name = _CONTROL_CHARS.sub(' ', device['name']).strip()
            if name:
                result.append((name, device['mac']))
                continue
            reason = 'without a name'
        ignored[reason] = ignored.get(reason, 0) + 1
    return result, ignored


def drop_duplicate_macs(devices: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Keep one device per MAC, warning when duplicates disagree on the name.

    The same MAC can appear more than once when an MSP account has several
    Firewalla boxes that have each seen the device. Pushing every copy would
    flip the platform's name back and forth on each run.

    When the names differ, the alphabetically first one is used. That choice
    doesn't depend on the order Firewalla lists the boxes in, so the name
    pushed stays the same from run to run.
    """
    names_by_mac: dict[str, list[str]] = {}   # lowercase MAC -> distinct names
    first_seen: list[str] = []                # MACs as written, in input order
    for name, mac in devices:
        key = mac.lower()
        if key not in names_by_mac:
            names_by_mac[key] = []
            first_seen.append(mac)
        if name not in names_by_mac[key]:
            names_by_mac[key].append(name)

    unique = []
    for mac in first_seen:
        names = names_by_mac[mac.lower()]
        chosen = min(names, key=lambda n: (n.casefold(), n))
        if len(names) > 1:
            listed = ', '.join(f"'{n}'" for n in names)
            print(f"Warning: {mac} appears more than once in Firewalla "
                  f"({listed}); using '{chosen}'.", file=sys.stderr)
        unique.append((chosen, mac))
    return unique


# ---------------------------------------------------------------------------
# Platform base class
# ---------------------------------------------------------------------------


class Platform(ABC):
    """Abstract base class for network management platform integrations.

    Subclass this to add support for a new platform. See the module
    docstring for the step-by-step guide.
    """

    def __init__(
        self,
        config: configparser.SectionProxy,
        dry_run: bool = False,
        quiet: bool = False,
        force_all: bool = False,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.quiet = quiet
        self.force_all = force_all

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Human-readable display name shown in output headers and summaries."""

    def sanitize_name(self, name: str) -> str:
        """Sanitize a raw Firewalla device name for this platform.

        Override if the platform imposes naming restrictions (e.g. no spaces).
        Return an empty string if the name cannot be made valid — the device
        is reported as SKIPPED and is not counted as a failure.
        """
        return name

    def fetch_known_macs(self) -> set | None:
        """Return the set of lowercase MACs this platform knows about.

        ``None``  →  no filtering; sync is attempted for every Firewalla device.
        ``set``   →  only devices whose MAC is in the set are synced; all others
                     are reported as NOT FOUND without calling set_device_name.
        """
        return None

    def fetch_existing_names(self) -> dict[str, str]:
        """Return a dict of lowercase MAC → current sanitized name.

        Used for skip-if-unchanged optimisation. Devices whose current name
        already matches the sanitized Firewalla name will not be pushed again.
        Return ``{}`` (the default) to always push every candidate device.
        """
        return {}

    @abstractmethod
    def set_device_name(self, mac: str, name: str) -> Outcome:
        """Push a sanitized device name to the platform.

        Args:
            mac:  Lowercase colon-separated MAC address.
            name: Already-sanitized device name (output of ``sanitize_name``).

        Returns an ``Outcome``. ``UNREACHABLE`` counts as failed, and several
        in a row end this platform's run.
        """

    def close(self) -> None:
        """Release connections and sessions. Called once, after ``sync``."""

    # ------------------------------------------------------------------
    # Sync orchestration — not normally overridden
    # ------------------------------------------------------------------

    def sync(self, devices: list[tuple[str, str]]) -> int:
        """Sync device names to this platform and print a live summary.

        Returns the number of devices that failed to update. Raises
        ``SyncError`` if the platform stops answering part-way through.
        """
        counts = SyncCounts(total=len(devices))
        print(f"\n--- {self.platform_name} ---")

        known_macs     = self.fetch_known_macs()
        existing_names = self.fetch_existing_names() or {}

        print(f"Syncing to {self.platform_name}...")
        unanswered = 0   # devices in a row with no usable answer

        try:
            for name, mac in devices:
                mac_lower = mac.lower()

                # Skip if platform doesn't know this device
                if known_macs is not None and mac_lower not in known_macs:
                    counts.not_found += 1
                    if not self.quiet:
                        print(f"  {YELLOW}[NOT FOUND]{RESET} {mac}  {name}")
                    continue

                sanitized = self.sanitize_name(name)
                if not sanitized:
                    # Nothing the platform accepts is left of the name. That
                    # is a property of the name, not a sync failure, so it
                    # must not turn every run into exit code 4.
                    counts.skipped += 1
                    if not self.quiet:
                        print(f"  {YELLOW}[SKIPPED]  {RESET} {mac}  {name}"
                              f"  (no characters {self.platform_name} accepts)")
                    continue

                # Skip if already up to date
                if existing_names.get(mac_lower) == sanitized:
                    counts.unchanged += 1
                    continue

                if self.dry_run:
                    suffix = f"  →  '{sanitized}'" if sanitized != name else ''
                    print(f"  [DRY RUN]  {mac}  {name}{suffix}")
                    counts.updated += 1
                    continue

                outcome = self.set_device_name(mac_lower, sanitized)
                unanswered = unanswered + 1 if outcome == Outcome.UNREACHABLE else 0
                if outcome == Outcome.UPDATED:
                    counts.updated += 1
                    if not self.quiet:
                        print(f"  {GREEN}[UPDATED]  {RESET} {mac}  {sanitized}")
                elif outcome == Outcome.NOT_FOUND:
                    counts.not_found += 1
                    if not self.quiet:
                        print(f"  {YELLOW}[NOT FOUND]{RESET} {mac}  {name}")
                else:
                    counts.failed += 1
                    print(f"  {RED}[FAILED]   {RESET} {mac}  {name}")

                if unanswered >= _MAX_UNANSWERED:
                    # The platform is down. Each further device would wait
                    # out the same timeouts and retries, long enough to run
                    # into the next cron run.
                    break
        finally:
            # Printed even when an error ends the run early, so the log shows
            # how far it got; "Not attempted" covers the rest.
            self._print_summary(counts)

        if unanswered >= _MAX_UNANSWERED:
            raise SyncError(
                f"  {self.platform_name}: stopped after {_MAX_UNANSWERED} devices in a "
                f"row got no answer; {counts.not_attempted} devices were not attempted.",
                EXIT_API_ERROR,
            )
        return counts.failed

    def _print_summary(self, counts: SyncCounts) -> None:
        # "Skipped" and "Not attempted" are shown only when they happened, so
        # the usual line is unchanged
        skipped_part = (
            f"{YELLOW}Skipped: {counts.skipped}{RESET}  |  " if counts.skipped else ''
        )
        not_attempted_part = (
            f"  |  {RED}Not attempted: {counts.not_attempted}{RESET}"
            if counts.not_attempted else ''
        )
        print(
            f"  {BOLD}Summary{RESET} — "
            f"{GREEN}Updated {counts.updated}/{counts.total}{RESET}  |  "
            f"{CYAN}Unchanged: {counts.unchanged}{RESET}  |  "
            f"{YELLOW}Not found: {counts.not_found}{RESET}  |  "
            f"{skipped_part}"
            f"{RED}Failed: {counts.failed}{RESET}"
            f"{not_attempted_part}"
        )


# ---------------------------------------------------------------------------
# Omada platform
# ---------------------------------------------------------------------------


_OMADA_LEADING_INVALID = re.compile(r'^[\s-]+')


class OmadaPlatform(Platform):
    """TP-Link Omada SDN controller via direct REST API.

    Required secrets.conf keys
    --------------------------
    OMADA_URL         Full URL of the controller, e.g. https://192.168.1.1:8043
    OMADA_USERNAME    Admin username
    OMADA_PASSWORD    Admin password
    OMADA_SITE        Site name to sync (default: Default)
    OMADA_VERIFY_SSL  Set to 'false' to skip TLS certificate verification (default: true)
    OMADA_CA_CERT     Path to the controller's certificate (PEM). Lets a self-signed
                      controller be verified instead of turning verification off
    OMADA_ALLOW_HTTP  Set to 'true' to silence the warning about an http:// URL

    Controller firmware 5.1+ is required.
    """

    def __init__(
        self,
        config: configparser.SectionProxy,
        dry_run: bool = False,
        quiet: bool = False,
        force_all: bool = False,
    ) -> None:
        super().__init__(config, dry_run, quiet, force_all)
        self._authenticated = False
        self._relogged_in = False
        self._client_names: dict[str, str] | None = None
        self._client_names_loaded = False
        self._controller_id: str | None = None
        self._site_id: str | None = None

        url = config.get('OMADA_URL', '').rstrip('/')
        if not url.lower().startswith(('http://', 'https://')):
            url = 'https://' + url
        self._url = url
        allow_http = config.get('OMADA_ALLOW_HTTP', '').lower().strip() in _TRUE_VALUES
        if url.lower().startswith('http://') and not allow_http:
            print("Warning: OMADA_URL uses http://, so the Omada password is sent "
                  "unencrypted. Use https://, or set OMADA_ALLOW_HTTP=true to "
                  "silence this warning.", file=sys.stderr)

        self._username = config.get('OMADA_USERNAME', '')
        self._password = config.get('OMADA_PASSWORD', '')
        # `or`: a key left blank (OMADA_SITE=) means "use the default" too
        self._site_name = config.get('OMADA_SITE', '') or 'Default'

        verify = config.get('OMADA_VERIFY_SSL', '').lower().strip() or 'true'
        if verify not in _TRUE_VALUES and verify not in _FALSE_VALUES:
            raise SyncError(
                f"Error: OMADA_VERIFY_SSL '{verify}' is invalid. "
                "Must be 'true' or 'false'.",
                EXIT_CONFIG_ERROR,
            )
        # What requests' `verify` gets: True, False, or the path of a
        # certificate to trust. A pinned certificate keeps the identity check
        # that OMADA_VERIFY_SSL=false gives up, so it takes precedence.
        self._verify: bool | str = verify in _TRUE_VALUES
        ca_cert = config.get('OMADA_CA_CERT', '').strip()
        if ca_cert:
            if not os.path.isfile(ca_cert):
                raise SyncError(
                    f"Error: OMADA_CA_CERT file '{ca_cert}' was not found.",
                    EXIT_CONFIG_ERROR,
                )
            self._verify = ca_cert

        # Persistent session for cookie-based auth and HTTP keep-alive
        self._session = requests.Session()

    @property
    def platform_name(self) -> str:
        return 'Omada'

    def sanitize_name(self, name: str) -> str:
        """Strip leading hyphens — the Omada API treats them as invalid.

        Whitespace left at the front (``'- Kitchen'``) goes too, so the name
        pushed is the name the controller stores and compares equal next run.
        """
        return _OMADA_LEADING_INVALID.sub('', name)

    # ------------------------------------------------------------------
    # Internal REST helpers
    # ------------------------------------------------------------------

    def _api_url(self, endpoint: str, site: bool = False) -> str:
        """Build an Omada controller API v2 URL."""
        base = f"{self._url}/{self._controller_id}/api/v2"
        if site:
            return f"{base}/sites/{self._site_id}/{endpoint}"
        return f"{base}/{endpoint}"

    def _request(self, method: str, url: str, **kwargs) -> dict:
        """Perform an Omada REST request and return the full parsed JSON body.

        Raises ``ValueError`` if the body is not a JSON object, so callers can
        rely on ``dict`` methods, and ``HTTPError`` if the controller is still
        answering 429/502/503/504 after the retries.

        When SSL verification is disabled, the InsecureRequestWarning is
        suppressed only for this call via a warnings context manager, avoiding
        the global side-effect of urllib3.disable_warnings().
        """
        kwargs['verify'] = self._verify
        kwargs.setdefault('timeout', _OMADA_REQUEST_TIMEOUT)
        if self._verify is False:
            import urllib3  # noqa: PLC0415
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', urllib3.exceptions.InsecureRequestWarning)
                resp = _request_with_retry(
                    lambda: self._session.request(method, url, **kwargs)
                )
        else:
            resp = _request_with_retry(lambda: self._session.request(method, url, **kwargs))
        if resp.status_code in _RETRY_STATUSES:
            # Still overloaded or unavailable after the retries. Raise rather
            # than parse an error page, so callers see it as "no answer".
            raise requests.exceptions.HTTPError(f"HTTP {resp.status_code}", response=resp)
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"expected a JSON object, got {type(data).__name__}")
        return data

    def _authed_request(self, method: str, url: str, **kwargs) -> dict:
        """``_request`` for calls made after login.

        If the controller says the session has ended, logs in again and
        repeats the request — once per run.
        """
        data = self._request(method, url, **kwargs)
        if data.get('errorCode') == _OMADA_SESSION_ENDED_CODE and not self._relogged_in:
            self._relogged_in = True
            self._authenticated = False
            self._authenticate('Session ended — logging in again...')
            data = self._request(method, url, **kwargs)
        return data

    def _failure(self, doing: str, exc: Exception) -> SyncError:
        """Build the SyncError for a controller request that failed while ``doing``."""
        if isinstance(exc, ValueError):
            # Something answered, but not with the JSON an Omada controller sends
            return SyncError(
                f"  Omada: {self._url} answered while {doing}, but not as an Omada "
                "controller. Check OMADA_URL and its port.",
                EXIT_API_ERROR,
            )
        hint = (" Set OMADA_VERIFY_SSL=false if the controller uses a self-signed "
                "certificate." if isinstance(exc, requests.exceptions.SSLError) else '')
        return SyncError(
            f"  Omada: could not reach the controller at {self._url} while {doing} "
            f"({_describe_error(exc)}).{hint}",
            EXIT_API_ERROR,
        )

    # ------------------------------------------------------------------
    # Authentication (cached after first call)
    # ------------------------------------------------------------------

    def _authenticate(self, label: str = 'Authenticating...') -> None:
        """Log in to the Omada controller and resolve the target site ID.

        Three-step sequence:
          1. GET /api/info            — fetch controller ID (unauthenticated)
          2. POST /api/v2/login       — obtain CSRF token; session cookie set
          3. GET /api/v2/users/current — resolve site name → site ID
        """
        if self._authenticated:
            return

        print(f"  {label}", end=' ', flush=True)

        # Step 1 — controller info
        try:
            data = self._request('get', f"{self._url}/api/info")
        except (requests.exceptions.RequestException, ValueError) as e:
            print("FAILED")
            raise self._failure('fetching controller info', e) from e
        try:
            controller_id = data['result']['omadacId']
        except (KeyError, TypeError):
            controller_id = None
        # A null or empty ID would otherwise be formatted into every URL
        if not isinstance(controller_id, str) or not controller_id:
            print("FAILED")
            raise SyncError(
                "  Omada: /api/info returned unexpected schema — "
                f"'result.omadacId' missing or empty. Response: {str(data)[:200]}",
                EXIT_API_ERROR,
            )
        self._controller_id = controller_id

        # Step 2 — login
        try:
            data = self._request(
                'post', self._api_url('login'),
                json={'username': self._username, 'password': self._password},
            )
        except (requests.exceptions.RequestException, ValueError) as e:
            print("FAILED")
            raise self._failure('logging in', e) from e

        code = data.get('errorCode', -1)
        if code != 0:
            print("FAILED")
            raise SyncError(
                f"  Omada login failed (code {code}): {data.get('msg', '')}",
                EXIT_AUTH_ERROR,
            )
        try:
            token = data['result']['token']
        except (KeyError, TypeError):
            token = None
        if not isinstance(token, str) or not token:
            print("FAILED")
            # Only the keys: the response may hold other session secrets
            result_keys = sorted(data['result']) if isinstance(data.get('result'), dict) else []
            raise SyncError(
                "  Omada: login response missing token — unexpected API schema. "
                f"Fields returned: {', '.join(map(str, result_keys)) or 'none'}",
                EXIT_API_ERROR,
            )
        self._session.headers.update({
            'Csrf-Token': token,
            'Omada-Request-Source': 'web-local',
            'Referer': self._url + '/',
            'Origin': self._url,
        })

        # Step 3 — resolve site name → site ID
        try:
            data = self._request('get', self._api_url('users/current'))
        except (requests.exceptions.RequestException, ValueError) as e:
            print("FAILED")
            raise self._failure('looking up the site', e) from e
        # Check each level's type instead of catching AttributeError/TypeError,
        # which would also hide a coding error in this block.
        result = data.get('result')
        privilege = result.get('privilege') if isinstance(result, dict) else None
        sites = privilege.get('sites') if isinstance(privilege, dict) else None
        sites = [s for s in sites if isinstance(s, dict)] if isinstance(sites, list) else []
        site = next((s for s in sites if s.get('name') == self._site_name), None)

        if site is None:
            print("FAILED")
            available = ', '.join(str(s.get('name')) for s in sites)
            raise SyncError(
                f"  Omada site '{self._site_name}' not found. "
                f"Available sites: {available or 'none'}",
                EXIT_CONFIG_ERROR,
            )
        site_id = site.get('key')
        if not isinstance(site_id, str) or not site_id:
            print("FAILED")
            raise SyncError(
                f"  Omada: site '{self._site_name}' was found, but the controller "
                "returned no ID for it — unexpected API schema.",
                EXIT_API_ERROR,
            )
        self._site_id = site_id

        self._authenticated = True
        print("OK")

    # ------------------------------------------------------------------
    # Platform hooks
    # ------------------------------------------------------------------

    def _client_names_or_none(self) -> dict[str, str] | None:
        """Current client names by MAC, read once per run.

        The controller's client list covers every client it knows about, so
        it answers both "which devices exist" and "what are they called".
        Returns ``None`` (after a warning) if the list can't be read.

        Authenticating here, before any device is processed, also means
        ``--dry-run`` verifies the controller URL, credentials and site name.
        """
        if self._client_names_loaded:
            return self._client_names
        self._client_names_loaded = True

        self._authenticate()
        url = self._api_url('insight/clients', site=True)
        names: dict[str, str] = {}
        rows_seen = 0

        def fetch_page(page: int):
            nonlocal rows_seen
            data = self._authed_request('get', url, params={
                'currentPage': page, 'currentPageSize': _OMADA_PAGE_SIZE,
            })
            if data.get('errorCode', -1) != 0:
                raise ValueError(f"error {data.get('errorCode')}: {data.get('msg', '')}")
            result = data.get('result')
            if not isinstance(result, dict):
                raise ValueError("the reply has no result object")
            rows = result.get('data') or []
            if not isinstance(rows, list):
                raise ValueError(f"the client list is a {type(rows).__name__}, not a list")
            # Count the rows actually returned rather than assuming full
            # pages: the controller may cap the page size below what was
            # requested, and may not report totalRows at all.
            rows_seen += len(rows)
            total = result.get('totalRows')
            return rows, isinstance(total, int) and rows_seen >= total

        print("  Fetching existing client names...", end=' ', flush=True)
        try:
            for rows in _paginate(fetch_page, first_page=1, what='Omada clients'):
                for client in rows:
                    if not isinstance(client, dict):
                        continue
                    mac  = _normalize_mac(client.get('mac'))
                    name = client.get('name')
                    # Keep clients without a usable name too: a MAC missing
                    # from this dict is treated as unknown to the controller.
                    if mac:
                        names[mac] = name if isinstance(name, str) else ''
        except (requests.exceptions.RequestException, ValueError) as e:
            print("skipped")
            print(f"  Warning: could not read Omada client names ({_describe_error(e)}); "
                  f"pushing every device.", file=sys.stderr)
            return None

        print(f"{len(names)} found.")
        self._client_names = names
        return names

    def fetch_known_macs(self) -> set | None:
        """MACs in the controller's client list.

        Devices outside it are reported as NOT FOUND without a request each.
        ``None`` if the list can't be read: every device is then attempted
        (the pre-1.3.0 behaviour) instead of aborting.
        """
        names = self._client_names_or_none()
        return set(names) if names is not None else None

    def fetch_existing_names(self) -> dict[str, str]:
        """Current client names for skip-if-unchanged detection."""
        return self._client_names_or_none() or {}

    def set_device_name(self, mac: str, name: str) -> Outcome:
        """PATCH the client alias via the Omada REST API."""
        self._authenticate()
        mac_hyphen = mac.replace(':', '-')
        url = self._api_url(f"clients/{mac_hyphen}", site=True)
        try:
            data = self._authed_request('patch', url, json={'name': name})
        except (requests.exceptions.RequestException, ValueError) as e:
            if _no_usable_answer(e):
                print(f"  Warning: Omada did not answer for {mac} ({_describe_error(e)}).",
                      file=sys.stderr)
                return Outcome.UNREACHABLE
            print(f"  Warning: Omada request failed for {mac} ({_describe_error(e)}).",
                  file=sys.stderr)
            return Outcome.FAILED
        code = data.get('errorCode', -1)
        if code == 0:
            return Outcome.UPDATED
        if code == _OMADA_NOT_FOUND_CODE:
            return Outcome.NOT_FOUND
        print(f"  Omada error {code} for {mac}: {data.get('msg', '')}", file=sys.stderr)
        return Outcome.FAILED

    def close(self) -> None:
        """Log out, so each run doesn't leave a session open on the controller."""
        try:
            if self._authenticated:
                self._request('post', self._api_url('logout'), timeout=5)
        except (requests.exceptions.RequestException, ValueError):
            # Best effort: an unanswered logout is harmless, the session
            # expires on its own, and the run's result is already decided.
            pass
        finally:
            self._authenticated = False
            self._session.close()


# ---------------------------------------------------------------------------
# Ruckus One platform
# ---------------------------------------------------------------------------

_RUCKUS_ALIAS_INVALID = re.compile(r'[^a-zA-Z0-9_-]')
_RUCKUS_MULTI_HYPHEN  = re.compile(r'-{2,}')


class RuckusPlatform(Platform):
    """Ruckus One cloud controller via REST API.

    Required secrets.conf keys
    --------------------------
    RUCKUS_CLIENT_ID      Application token client ID
    RUCKUS_CLIENT_SECRET  Application token client secret
    RUCKUS_TENANT_ID      32-character hex tenant ID (found in the portal URL)
    RUCKUS_REGION         Region code: us | eu | asia

    Create an Application Token in Ruckus One under:
    Administration → Account Management → Settings → Application Tokens
    """

    def __init__(
        self,
        config: configparser.SectionProxy,
        dry_run: bool = False,
        quiet: bool = False,
        force_all: bool = False,
    ) -> None:
        super().__init__(config, dry_run, quiet, force_all)
        self._authenticated = False
        self._reauthenticated = False
        self._alias_cache: dict[str, str] | None = None

        region = config.get('RUCKUS_REGION', 'us').lower().strip()
        if region not in _RUCKUS_VALID_REGIONS:
            raise SyncError(
                f"Error: RUCKUS_REGION '{region}' is invalid. "
                f"Must be one of: {', '.join(sorted(_RUCKUS_VALID_REGIONS))}.",
                EXIT_CONFIG_ERROR,
            )

        tenant_id = config.get('RUCKUS_TENANT_ID', '')
        if not _RUCKUS_TENANT_ID_PATTERN.match(tenant_id):
            raise SyncError(
                "Error: RUCKUS_TENANT_ID must be a 32-character hexadecimal string "
                "(copy it from your Ruckus One portal URL).",
                EXIT_CONFIG_ERROR,
            )

        api_host  = 'api.ruckus.cloud'  if region == 'us' else f'api.{region}.ruckus.cloud'
        auth_host = 'ruckus.cloud'      if region == 'us' else f'{region}.ruckus.cloud'

        self._api_base = f'https://{api_host}'
        self._auth_url = f'https://{auth_host}/oauth2/token/{tenant_id}'

        # Persistent session for HTTP keep-alive across many sequential requests
        self._session = requests.Session()
        self._session.headers.update({'Accept': 'application/json'})

    @property
    def platform_name(self) -> str:
        return 'Ruckus One'

    # ------------------------------------------------------------------
    # Authentication (token is cached after first call)
    # ------------------------------------------------------------------

    def _authenticate(self, label: str = 'Authenticating...') -> None:
        """Obtain and cache a JWT access token via OAuth2 client credentials.

        The token is stored on ``self._session`` so all subsequent requests
        include it automatically.
        """
        if self._authenticated:
            return

        print(f"  {label}", end=' ', flush=True)
        # Don't send an old (possibly expired) bearer token to the token endpoint
        self._session.headers.pop('Authorization', None)
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        }
        data = {
            'grant_type':    'client_credentials',
            'client_id':     self.config['RUCKUS_CLIENT_ID'],
            'client_secret': self.config['RUCKUS_CLIENT_SECRET'],
        }

        try:
            response = _request_with_retry(
                lambda: self._session.post(
                    self._auth_url, data=data, headers=headers,
                    timeout=_RUCKUS_REQUEST_TIMEOUT, allow_redirects=False,
                )
            )
        except (requests.exceptions.RequestException, ValueError) as e:
            print("FAILED")
            raise SyncError(
                f"  Ruckus One: could not reach the sign-in service ({_describe_error(e)}).",
                EXIT_API_ERROR,
            ) from e

        if response.status_code in (301, 302, 303, 307, 308):
            print("FAILED")
            raise SyncError(
                "  Auth redirected — check client_id/client_secret.\n"
                "  Check: Administration → Account Management → "
                "Settings → Application Tokens",
                EXIT_AUTH_ERROR,
            )

        status = response.status_code
        if status == 429 or status >= 500:
            print("FAILED")
            raise SyncError(
                f"  Ruckus One: the sign-in service is unavailable (HTTP {status}). "
                "Try again later.",
                EXIT_API_ERROR,
            )
        if status >= 400:
            print("FAILED")
            raise SyncError(
                f"  Ruckus One rejected the application token (HTTP {status}). "
                "Check RUCKUS_CLIENT_ID, RUCKUS_CLIENT_SECRET and RUCKUS_TENANT_ID.",
                EXIT_AUTH_ERROR,
            )
        try:
            body = response.json()
        except ValueError as e:
            print("FAILED")
            raise SyncError(
                "  Ruckus One: the sign-in reply was not valid JSON.", EXIT_API_ERROR,
            ) from e
        token = body.get('access_token') if isinstance(body, dict) else None

        if not token:
            print("FAILED")
            # Only the field names: the reply may hold other tokens or secrets
            fields = ', '.join(sorted(map(str, body))) if isinstance(body, dict) else ''
            raise SyncError(
                f"  No access_token in response (fields returned: {fields or 'none'}).",
                EXIT_AUTH_ERROR,
            )

        print("OK")
        self._session.headers.update({'Authorization': f'Bearer {token}'})
        self._authenticated = True

    def _send(self, method: str, url: str, **kwargs) -> requests.Response:
        """Send an authenticated API request and return the response.

        If the token expires mid-run (HTTP 401), re-authenticates and repeats
        the request — once per run. A 401 after that means the token itself
        is the problem, so it ends the platform's run with a ``SyncError``
        rather than failing every remaining device one at a time.
        """
        self._authenticate()
        kwargs.setdefault('timeout', _RUCKUS_REQUEST_TIMEOUT)
        response = _request_with_retry(lambda: self._session.request(method, url, **kwargs))
        if response.status_code == 401 and not self._reauthenticated:
            self._reauthenticated = True
            self._authenticated = False
            self._authenticate('Token rejected — re-authenticating...')
            response = _request_with_retry(lambda: self._session.request(method, url, **kwargs))
        if response.status_code == 401:
            raise SyncError(
                "  Ruckus One still rejects the token after signing in again (HTTP 401). "
                "Check the application token's permissions.",
                EXIT_AUTH_ERROR,
            )
        return response

    def _fetch_failure(self, what: str, exc: Exception) -> SyncError:
        """Build the SyncError for a failed list request (``what`` = 'fetching …')."""
        if _status_of(exc) == 403:
            return SyncError(
                f"  Ruckus One: {what} was refused (HTTP 403). "
                "The application token may lack permission.",
                EXIT_AUTH_ERROR,
            )
        return SyncError(
            f"  Ruckus One: {what} failed ({_describe_error(exc)}).", EXIT_API_ERROR,
        )

    def close(self) -> None:
        self._session.close()

    # ------------------------------------------------------------------
    # Name sanitization
    # ------------------------------------------------------------------

    def sanitize_name(self, name: str) -> str:
        """Sanitize a name to meet Ruckus One alias requirements.

        Rules: must start with a letter or number; may only contain letters,
        numbers, hyphens, and underscores; 1–255 characters.
        Accented letters are reduced to their base letter (``ü`` → ``u``);
        whitespace becomes hyphens; other invalid characters are stripped;
        consecutive hyphens are collapsed.

        Returns an empty string if the result would be empty (e.g. the name
        is an emoji or is written entirely in a non-Latin script). The caller
        reports the device as SKIPPED.
        """
        alias = unicodedata.normalize('NFKD', name)
        alias = ''.join(c for c in alias if not unicodedata.combining(c))
        alias = _WHITESPACE.sub('-', alias)
        alias = _RUCKUS_ALIAS_INVALID.sub('', alias)
        alias = _RUCKUS_MULTI_HYPHEN.sub('-', alias)
        # Strip again after truncating so the alias can't end in '-' or '_'
        return alias.strip('-_')[:255].rstrip('-_')

    # ------------------------------------------------------------------
    # Platform hooks
    # ------------------------------------------------------------------

    def fetch_known_macs(self) -> set | None:
        """Return the MACs Ruckus One will take an alias for.

        That is every WiFi client in its client list, plus every MAC that
        already has an alias. The client list holds only clients connected
        right now, so on its own it would leave the alias of an offline or
        wired device out of date for good.

        Returns ``None`` when ``--force-all`` is set, which causes the sync
        engine to attempt every Firewalla device regardless of whether Ruckus
        has seen it before.
        """
        if self.force_all:
            print("  Force-all mode — skipping WiFi client filter, syncing all Firewalla devices.")
            return None

        self._authenticate()
        url = f'{self._api_base}/venues/aps/clients/query'
        macs: set[str] = set()
        rows_seen = 0

        def fetch_page(page: int):
            nonlocal rows_seen
            try:
                response = self._send(
                    'post', url, json={
                        'fields':    ['macAddress'],
                        # A fixed order, so no client moves between pages
                        'sortField': 'macAddress',
                        'sortOrder': 'ASC',
                        'page':      page,
                        'pageSize':  _RUCKUS_PAGE_SIZE,
                    },
                )
                response.raise_for_status()
                data = response.json()
            except (requests.exceptions.RequestException, ValueError) as e:
                print("FAILED")
                raise self._fetch_failure('fetching WiFi clients', e) from e
            rows = data.get('data') if isinstance(data, dict) else None
            if not isinstance(rows, list):
                print("FAILED")
                raise SyncError(
                    "  /venues/aps/clients/query returned no 'data' list — "
                    "the API response format may have changed.",
                    EXIT_API_ERROR,
                )
            rows_seen += len(rows)
            # Without a usable total, paging runs until an empty page
            total = data.get('totalCount')
            return rows, isinstance(total, int) and 0 < total <= rows_seen

        print("  Fetching WiFi clients...", end=' ', flush=True)
        # Pages start at 1 here; page 0 returns the same rows as page 1
        for rows in _paginate(fetch_page, first_page=1, what='WiFi clients'):
            for client in rows:
                if isinstance(client, dict):
                    mac = _normalize_mac(client.get('macAddress'))
                    if mac:
                        macs.add(mac)

        if rows_seen and not macs:
            # Clients came back but none could be read. Carrying on would
            # report every device as NOT FOUND and exit 0.
            print("FAILED")
            raise SyncError(
                f"  /venues/aps/clients/query returned {rows_seen} clients, but none had "
                "a readable 'macAddress' field — the API response format may have changed.",
                EXIT_API_ERROR,
            )

        print(f"{len(macs)} found.")
        return macs | set(self._aliases())

    def _aliases(self) -> dict[str, str]:
        """All current client aliases by MAC, read once per run."""
        if self._alias_cache is not None:
            return self._alias_cache

        self._authenticate()
        url = f'{self._api_base}/clients/aliases/query'
        aliases: dict[str, str] = {}

        def fetch_page(page: int):
            try:
                response = self._send(
                    'post', url, json={},
                    headers={'Content-Type': 'application/json'},
                    params={'page': page, 'size': _RUCKUS_PAGE_SIZE},
                )
                response.raise_for_status()
                data = response.json()
            except (requests.exceptions.RequestException, ValueError) as e:
                print("FAILED")
                raise self._fetch_failure('fetching aliases', e) from e
            if not isinstance(data, dict):
                print("FAILED")
                raise SyncError(
                    f"  /clients/aliases/query returned "
                    f"{type(data).__name__} instead of a dict.",
                    EXIT_API_ERROR,
                )
            content = data.get('content') or []
            if not isinstance(content, list):
                print("FAILED")
                raise SyncError(
                    f"  /clients/aliases/query returned 'content' as "
                    f"{type(content).__name__} instead of a list.",
                    EXIT_API_ERROR,
                )
            # Only a literal `true` means the last page. If the flag is
            # missing or isn't a boolean, paging runs until an empty page.
            return content, data.get('last') is True

        print("  Fetching existing aliases...", end=' ', flush=True)
        for content in _paginate(fetch_page, what='aliases'):
            for client in content:
                if not isinstance(client, dict):
                    continue
                mac   = _normalize_mac(client.get('macAddress'))
                alias = client.get('alias')
                if mac:
                    aliases[mac] = alias if isinstance(alias, str) else ''

        print(f"{len(aliases)} found.")
        self._alias_cache = aliases
        return aliases

    def fetch_existing_names(self) -> dict[str, str]:
        """Current client aliases for skip-if-unchanged detection."""
        return self._aliases()

    def set_device_name(self, mac: str, name: str) -> Outcome:
        """Set a client alias in Ruckus One. ``name`` is already sanitized."""
        url     = f'{self._api_base}/clients/aliases/{mac}'
        # deviceType must be 'WIFI' — Ruckus One aliases are WiFi-only;
        # wired clients are not manageable via this endpoint.
        payload = {'alias': name, 'macAddress': mac, 'deviceType': 'WIFI'}

        try:
            response = self._send(
                'put', url, json=payload,
                headers={'Content-Type': 'application/json'},
            )
        except requests.exceptions.RequestException as e:
            if _no_usable_answer(e):
                print(f"  Warning: Ruckus One did not answer for {mac} "
                      f"({_describe_error(e)}).", file=sys.stderr)
                return Outcome.UNREACHABLE
            print(f"  Warning: Ruckus One request failed for {mac} "
                  f"({_describe_error(e)}).", file=sys.stderr)
            return Outcome.FAILED

        status = response.status_code
        # The API normally answers 202 Accepted; treat any 2xx as success
        if 200 <= status < 300:
            return Outcome.UPDATED
        if status == 404:
            return Outcome.NOT_FOUND
        if status in _RETRY_STATUSES:
            # Still overloaded or unavailable after the retries
            print(f"  Warning: Ruckus One is unavailable for {mac} (HTTP {status}).",
                  file=sys.stderr)
            return Outcome.UNREACHABLE
        print(f"  Warning: HTTP {status} for {mac}: {response.text[:200]}", file=sys.stderr)
        return Outcome.FAILED


# ---------------------------------------------------------------------------
# Platform registry
# ---------------------------------------------------------------------------


# To register a new platform, add an entry here.
PLATFORM_REGISTRY: dict[str, type[Platform]] = {
    'omada':  OmadaPlatform,
    'ruckus': RuckusPlatform,
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    available = list(PLATFORM_REGISTRY.keys())
    parser = argparse.ArgumentParser(
        description='Sync Firewalla device names to network management platforms.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
platforms:
  omada    TP-Link Omada  (requires OMADA_* credentials in secrets.conf)
  ruckus   Ruckus One     (requires RUCKUS_* credentials in secrets.conf)

examples:
  python Firewalla-sync.py
  python Firewalla-sync.py --platform ruckus
  python Firewalla-sync.py --dry-run
  python Firewalla-sync.py --platform omada ruckus --dry-run
  python Firewalla-sync.py --quiet
  python Firewalla-sync.py --platform ruckus --force-all
  python Firewalla-sync.py --platform ruckus --force-all --dry-run

exit codes:
  0  success
  1  configuration error (missing or invalid config)
  2  authentication failure
  3  network or API error
  4  sync ran, but one or more devices failed to update
  5  unexpected internal error (a traceback is printed)
""",
    )
    parser.add_argument(
        '--platform',
        nargs='+',
        choices=available,
        default=available,
        metavar='PLATFORM',
        help=f"One or more platforms to sync (default: all). "
             f"Choices: {', '.join(available)}.",
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Preview what would change without pushing anything.',
    )
    parser.add_argument(
        '--quiet',
        action='store_true',
        help='Suppress per-device NOT FOUND, SKIPPED and UPDATED output; show only '
             'summaries and failures.',
    )
    parser.add_argument(
        '--force-all',
        action='store_true',
        help=(
            'Ruckus only: push all Firewalla devices to Ruckus One, '
            'even if their MAC has never connected to a Ruckus AP. '
            'By default only connected WiFi clients and devices that already '
            'have an alias are synced.'
        ),
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_platform(name: str, config: configparser.SectionProxy,
                 args: argparse.Namespace, devices: list[tuple[str, str]]) -> int:
    """Build and sync one platform; return its exit code (0 on full success).

    Errors are reported here rather than raised, so one platform failing
    doesn't stop the others from syncing.
    """
    platform = None
    try:
        platform = PLATFORM_REGISTRY[name](config, args.dry_run, args.quiet, args.force_all)
        failed = platform.sync(devices)
    except SyncError as e:
        print(str(e), file=sys.stderr)
        return e.exit_code
    except Exception:
        print(f"Error: unexpected failure while syncing '{name}':", file=sys.stderr)
        traceback.print_exc()
        return EXIT_UNEXPECTED
    finally:
        # Runs on every path above, so a failed sync still logs out
        if platform is not None:
            platform.close()
    return EXIT_SYNC_FAILURES if failed else 0


def main() -> None:
    # Keep stdout and stderr lines in order when both go to one log (cron's 2>&1)
    # Escape characters the output encoding can't represent (a non-UTF-8 locale,
    # an emoji in a device name) instead of raising UnicodeEncodeError mid-run.
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(line_buffering=True, errors='backslashreplace')
    args = parse_args()
    platforms = list(dict.fromkeys(args.platform))  # drop repeats, keep order
    config = load_config()
    validate_config(config, platforms)

    print("Fetching Firewalla devices...", end=' ', flush=True)
    try:
        devices, ignored = fetch_firewalla_devices(
            config['FIREWALLA_API_TOKEN'],
            config['FIREWALLA_MSP_ID'],
        )
    except SyncError as e:
        print("FAILED")
        print(str(e), file=sys.stderr)
        sys.exit(e.exit_code)
    except Exception:
        print("FAILED")
        traceback.print_exc()
        sys.exit(EXIT_UNEXPECTED)
    print(f"{len(devices)} found.")
    # Hidden by --quiet: entries without a MAC (VPN peers) are normal, and
    # would otherwise repeat in the cron log on every run.
    if ignored and not args.quiet:
        reasons = ', '.join(f"{count} {reason}" for reason, count in ignored.items())
        print(f"  Ignored {sum(ignored.values())} Firewalla entries: {reasons}.")
    if not devices:
        # An empty list means the token, MSP ID or API is wrong, not that
        # there is nothing to do; don't let cron see that as success.
        print("Error: Firewalla returned no devices with a name and a valid MAC; "
              "nothing was synced.", file=sys.stderr)
        sys.exit(EXIT_API_ERROR)
    devices = drop_duplicate_macs(devices)

    if args.dry_run:
        print(f"{YELLOW}Dry-run mode — no changes will be made.{RESET}")
    if args.force_all and 'ruckus' not in platforms:
        print(
            f"{YELLOW}Warning: --force-all has no effect without --platform ruckus.{RESET}"
        )
    elif args.force_all:
        print(f"{YELLOW}Force-all mode — pushing all Firewalla devices to Ruckus One.{RESET}")

    # A platform-level error (config, auth, API, bug) outranks per-device
    # failures in the exit code; otherwise the first error wins.
    exit_code = 0
    for name in platforms:
        code = run_platform(name, config, args, devices)
        if code and exit_code in (0, EXIT_SYNC_FAILURES):
            exit_code = code

    if exit_code:
        print(f"\nDone with errors (exit code {exit_code}).")
        sys.exit(exit_code)
    print("\nDone.")


def run() -> None:
    """Entry point: ``main()``, with a clean exit instead of a traceback on Ctrl-C."""
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)   # 128 + SIGINT, the shell convention


if __name__ == '__main__':
    run()
