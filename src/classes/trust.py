"""Make Python's HTTPS trust match the operating system's trust store.

Why this module exists
----------------------
Every non-upload call the plugin makes (`login`, token exchange, profile, validate,
finalize) goes through `requests`.  `requests` verifies the server certificate against
`certifi`'s bundled CA list and, by default, *never consults the operating system trust
store*.  QGIS itself, Qt and every browser use the OS store.

On a corporate network that difference is fatal.  When the estate TLS-inspects traffic
(Zscaler, Netskope, Palo Alto, or a government/department proxy such as the US
Department of the Interior's `co_ssl.doi.net`), every connection is re-signed by an
internal CA.  That CA is pushed into the machine's trust store, so browsers and Qt work;
`requests` raises `CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate
chain` on the same URL.  The user sees a login that never completes.

The fix implemented here is to merge the OS trust store into the CA list Python
verifies against, and point `requests` at the merged bundle:

1. Start from `certifi` (the public CAs we shipped with), then
2. append every certificate in the platform trust store that is not already there
   (`ssl.create_default_context()` loads the Windows ROOT/CA stores; on macOS and
   Linux it loads the OpenSSL default paths), then
3. export the union to a PEM file and point `REQUESTS_CA_BUNDLE` at it.

That trusts exactly what the browser already trusts -- no more, no less -- so it fixes
enterprise interception without weakening verification (never `verify=False`).  Nothing
is pinned: if the OS store is empty the result is plain certifi, and if IT has already
set `REQUESTS_CA_BUNDLE` we leave it alone.

This module is deliberately free of Qt and QGIS imports so it can be used from the
diagnostics runner and from tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
from typing import Any, Callable

# `requests` reads this per request (via Session.merge_environment_settings), so setting
# it after requests has been imported -- but before the first API call -- is enough.
MERGE_ENV_VAR = "REQUESTS_CA_BUNDLE"

BUNDLE_FILENAME = "riverscapes-ca-bundle.pem"

# Sanity ceiling: a bundle larger than this means something went wrong while merging.
MAX_BUNDLE_BYTES = 8 * 1024 * 1024

# How many of the added certificates we decode to name in the log/report. Naming every
# one is wasted work -- the report only needs to say whose CA got added.
MAX_SAMPLED_ISSUERS = 12

# macOS: where the machine's trusted roots live.  The Keychain is what Safari, Python's
# Security.framework and every native macOS client consult, so a corporate root that
# "works in the browser" is in one of these.
KEYCHAIN_PATHS = (
    "/System/Library/Keychains/SystemRootCertificates.keychain",
    "/Library/Keychains/System.keychain",
)
SECURITY_BIN = "/usr/bin/security"
KEYCHAIN_TIMEOUT_S = 20

# Linux: the distribution's CA bundles, by path.  `ssl.create_default_context()` reads
# these through OpenSSL's compiled-in default paths when they are configured -- but a
# Python built without them, or running inside a Flatpak/snap sandbox, finds nothing,
# and then a perfectly good machine looks like one with no trusted roots at all.
DISTRO_CA_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL, Fedora, CentOS
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/ssl/cert.pem",  # BSD-style layouts
)

_STATUS_CACHE: TrustStatus | None = None


@dataclass
class TrustStatus:
    """What the plugin did about Python's CA trust, and what it found."""

    # Short machine-ish label: "preset" | "merged" | "os-only" | "certifi-only" |
    # "unavailable".  "os-only" means certifi could not be read at all and requests is
    # pointed at the operating system store alone.
    source: str = "unavailable"
    # Path of the bundle requests now verifies against (None when unchanged).
    bundle_path: str | None = None
    # Number of certificates read from certifi, and how many the OS store added.
    certifi_roots: int = 0
    os_roots_added: int = 0
    # True when we pointed requests at the merged bundle.
    env_var_set: bool = False
    # True when REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE was already set by the environment
    # (an IT-managed override, which we must not fight).
    preset: bool = False
    # Which variable supplied that override ("REQUESTS_CA_BUNDLE"), when it can be told.
    preset_var: str = ""
    # Non-empty when the override cannot serve as a CA bundle at all: no such file, a
    # directory, unreadable, or no certificates in it.  requests then fails on every
    # call with "Could not find a suitable TLS CA certificate bundle" -- so this is
    # reported rather than shrugged at, and the plugin still does not touch the
    # variable (replacing an operator's configuration would be worse than a loud error).
    preset_error: str = ""
    # Human-readable summary for the plugin log and the diagnostics report.
    detail: str = ""
    # Which readers actually contributed OS certificates ("ssl default paths",
    # "macOS system keychains"). Reported so the reader knows what was consulted.
    os_sources: list[str] = field(default_factory=list)
    # Non-empty when the merge could not be built; the plugin keeps working either way.
    error: str = ""
    # Subjects of the extra roots we added, e.g. ["Department of the Interior"].
    # Reported so the user can see what is being trusted on their behalf.
    added_issuers: list[str] = field(default_factory=list)

    def describe(self) -> str:
        """One paragraph a support engineer can read."""
        if self.error:
            return f"Could not build a merged CA bundle ({self.error}); requests is using its default CA list."
        if self.preset and self.preset_error:
            variable = self.preset_var or MERGE_ENV_VAR
            return f"{variable} points at {self.bundle_path}, which cannot be used ({self.preset_error}), so requests will fail on every call until it is corrected or unset."
        if self.preset:
            variable = self.preset_var or MERGE_ENV_VAR
            return f"{variable} was already set, so the plugin left it untouched: {self.bundle_path}"
        if self.source == "merged":
            issuers = ", ".join(sorted(set(self.added_issuers))[:5]) or "none named"
            return f"requests now trusts certifi's {self.certifi_roots} CA(s) plus {self.os_roots_added} from the operating system trust store ({issuers})."
        if self.source == "os-only":
            issuers = ", ".join(sorted(set(self.added_issuers))[:5]) or "none named"
            return f"certifi gave no CA list here, so requests is using this machine's {self.os_roots_added} operating-system CA(s) only ({issuers})."

        return f"requests is using certifi's {self.certifi_roots} CA(s) only; the operating system trust store added nothing."


def install(force: bool = False, log: Callable[[str, Any], None] | None = None) -> TrustStatus:
    """Merge the OS trust store into the CA list `requests` uses (idempotent).

    Args:
        force: rebuild even if this has already run in this interpreter.
        log: optional ``log(message, level)`` callback. Pass the plugin's
            ``settings.log``; the module never imports QGIS itself.

    Returns:
        TrustStatus: what was found and what was changed. Never raises.
    """
    global _STATUS_CACHE
    if _STATUS_CACHE is not None and not force:
        return _STATUS_CACHE
    status = _install_uncached()
    _STATUS_CACHE = status
    if log is not None:
        try:
            level = _warning_level() if (status.error or status.source == "preset") else _info_level()
            log(f"CA trust: {status.describe()}", level)
        except Exception:
            pass
    return status


def status() -> TrustStatus:
    """Return the current trust status, probing if `install` has not run yet."""
    return _STATUS_CACHE if _STATUS_CACHE is not None else install()


def merged_cafile() -> str:
    """Path of the merged bundle `requests` is verifying against, or "" if none.

    Diagnostics uses this to hand-shake with the CA list ``requests`` will really
    use, rather than an approximation of it.  An empty string means the merge did
    not happen (preset bundle, or nothing to merge) and ``requests`` is on its own
    default -- certifi.

    A non-empty result is the path requests was pointed at: either the bundle the
    plugin merged, or the operator's own override.  Check ``status().preset_error``
    before reporting it, because an override can name a file that cannot be used --
    in which case requests fails rather than falling back.
    """
    try:
        return status().bundle_path or ""
    except Exception:
        return ""


def verify_context() -> ssl.SSLContext:
    """An SSLContext configured like the one ``requests`` will verify with.

    Note the difference from a bare ``ssl.create_default_context()``: on macOS that
    one does **not** include the Keychain roots, because macOS does not populate
    OpenSSL's default paths (measured: 0 extra roots under QGIS's own Python, 71 via
    the Keychain).  Building the context from the merged bundle is therefore the only
    way to answer "will this connection work?" on a Mac -- which is the question the
    diagnostics report is asking.
    """
    cafile = merged_cafile()
    if cafile:
        try:
            return ssl.create_default_context(cafile=cafile)
        except Exception:
            pass
    return ssl.create_default_context()


def _install_uncached() -> TrustStatus:
    """Do the merge. Split out so `install` can cache the result and guard exceptions."""
    preset = os.environ.get(MERGE_ENV_VAR) or os.environ.get("CURL_CA_BUNDLE")
    preset_var = MERGE_ENV_VAR if os.environ.get(MERGE_ENV_VAR) else ("CURL_CA_BUNDLE" if preset else "")
    try:
        _certifi_path, certifi_pems = _certifi_pems()
        certifi_error = ""
    except Exception as exc:
        # Not fatal: a build without certifi installed still has the operating system
        # store, which is what `requests` needs. install() promises never to raise, so
        # the problem is carried in the returned status instead.
        certifi_pems, certifi_error = [], f"{type(exc).__name__}: {exc}"
    if preset:
        problem = _preset_problem(preset)
        detail = f"{preset_var} was already set in the environment, so the plugin did not modify trust configuration."
        if problem:
            detail += f" It points at {preset}, which cannot be used ({problem}), so requests will fail on every call until it is corrected or unset."
        return TrustStatus(
            source="preset",
            bundle_path=preset,
            certifi_roots=len(certifi_pems),
            preset=True,
            preset_var=preset_var,
            preset_error=problem,
            detail=detail,
        )
    if not certifi_pems:
        return _os_only_status(certifi_error)
    try:
        extra_pems, issuers, sources = _os_store_pems(certifi_pems)
    except Exception as exc:
        return TrustStatus(
            source="unavailable",
            certifi_roots=len(certifi_pems),
            error=f"{type(exc).__name__}: {exc}",
            detail=f"Could not read the operating system trust store ({type(exc).__name__}: {exc}); requests keeps its default CA list.",
        )
    if not extra_pems:
        return TrustStatus(
            source="certifi-only",
            certifi_roots=len(certifi_pems),
            detail=f"The operating system trust store added no CA(s) beyond certifi's {len(certifi_pems)}, so requests is unchanged.",
        )

    try:
        bundle_path = _write_bundle([*certifi_pems, *extra_pems])
    except Exception as exc:
        return TrustStatus(
            source="unavailable",
            certifi_roots=len(certifi_pems),
            os_roots_added=len(extra_pems),
            error=f"{type(exc).__name__}: {exc}",
            detail=f"Could not write the merged CA bundle ({type(exc).__name__}: {exc}); requests keeps its default CA list.",
        )
    # requests prefers REQUESTS_CA_BUNDLE, so this is the whole switch.
    os.environ[MERGE_ENV_VAR] = bundle_path
    from_where = f" ({', '.join(sources)})" if sources else ""
    return TrustStatus(
        source="merged",
        bundle_path=bundle_path,
        certifi_roots=len(certifi_pems),
        os_roots_added=len(extra_pems),
        env_var_set=True,
        added_issuers=issuers,
        os_sources=sources,
        detail=f"Merged {len(extra_pems)} operating-system CA(s){from_where} into certifi's {len(certifi_pems)} so Python trusts what this machine already trusts.",
    )


def _os_only_status(certifi_error: str) -> TrustStatus:
    """Trust status when certifi gave us nothing: the OS store alone, or unavailable.

    Some Linux QGIS builds ship no ``python3-certifi`` at all.  Without certifi, urllib3
    falls back to a bare ``ssl.create_default_context()``: the same store as the reader
    below on Windows and Linux, but *missing the Keychain roots on macOS*.  An
    operating-system-only bundle is therefore never worse and can be the entire
    difference between a working login and a dead one, so it is installed rather than
    leaving trust configuration alone.
    """
    reason = "certifi's CA bundle could not be read" + (f" ({certifi_error})" if certifi_error else "")
    try:
        extra_pems, issuers, sources = _os_store_pems([])
    except Exception as exc:
        return TrustStatus(
            source="unavailable",
            error=reason,
            detail=f"{reason}, and reading the operating system trust store failed too ({type(exc).__name__}: {exc}); requests keeps its default CA list.",
        )
    if not extra_pems:
        return TrustStatus(
            source="unavailable",
            error=reason,
            detail=f"{reason}, and this machine's trust store yielded no CA(s); leaving requests' default trust configuration in place.",
        )
    try:
        bundle_path = _write_bundle(extra_pems)
    except Exception as exc:
        return TrustStatus(
            source="unavailable",
            os_roots_added=len(extra_pems),
            error=reason,
            detail=f"{reason}, and an operating-system-only CA bundle could not be written ({type(exc).__name__}: {exc}); requests keeps its default CA list.",
        )
    os.environ[MERGE_ENV_VAR] = bundle_path
    from_where = f" ({', '.join(sources)})" if sources else ""
    return TrustStatus(
        source="os-only",
        bundle_path=bundle_path,
        os_roots_added=len(extra_pems),
        env_var_set=True,
        added_issuers=issuers,
        os_sources=sources,
        detail=f"{reason}, so requests is pointed at this machine's {len(extra_pems)} operating-system CA(s) alone{from_where}.",
    )


def _preset_problem(path: str) -> str:
    """Why `path` cannot serve as the CA bundle requests was pointed at, or "".

    An override set by IT or by Group Policy is left alone -- but when it names a file
    that is missing, unreadable, a directory, or empty of certificates, every request
    fails with ``Could not find a suitable TLS CA certificate bundle``. Retrying does
    not help and no firewall or proxy change will fix it, so the plugin reports the
    fact and leaves the variable alone: silently replacing an operator's configuration
    would hide the misconfiguration instead of surfacing it.
    """
    try:
        if os.path.isdir(path):
            return "it is a directory, not a PEM file"
        if not os.path.exists(path):
            return "there is no such file"
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except Exception as exc:
        return f"it could not be read ({type(exc).__name__}: {exc})"
    if "-----BEGIN CERTIFICATE-----" not in text:
        return "it contains no certificates"
    return ""


def _certifi_pems() -> tuple[str, list[str]]:
    """Return (path, PEM blocks) for the certifi bundle."""
    import certifi

    path = certifi.where()
    with open(path, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    return path, _split_pem(text)


def _split_pem(text: str) -> list[str]:
    """Split a PEM file into individual certificate blocks."""
    blocks = []
    marker = "-----BEGIN CERTIFICATE-----"
    end = "-----END CERTIFICATE-----"
    for chunk in text.split(marker):
        if end in chunk:
            blocks.append(f"{marker}{chunk.split(end)[0]}{end}\n")
    return blocks


def _os_store_pems(known: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Return (PEM blocks, issuer names, sources) for OS certs not already in `known`.

    Two readers, because no single one covers every platform:

    * ``ssl.create_default_context()`` -> ``load_default_certs()``, which reads the
      machine's ROOT and CA stores on Windows and the OpenSSL default paths
      elsewhere.  This is the one that matters on Windows, which is where the
      corporate TLS-interception reports have come from.
    * The macOS Keychain, via ``security find-certificate``.  macOS keeps its roots
      in the Keychain and does *not* populate OpenSSL's default paths, so on a Mac
      the ``ssl`` reader on its own finds nothing at all (verified against QGIS
      3.42's bundled Python 3.9: 0 extra roots, versus 75 with Homebrew's Python).

    Reading the system keychains needs no privileges and cannot prompt: the
    certificates are public, and a locked keychain still lists them.
    """
    seen = {_pem_body(pem) for pem in known}
    extra: list[str] = []
    sources: list[str] = []
    try:
        context = ssl.create_default_context()
        # CPython returns raw DER bytes here (older builds returned dicts with a "data"
        # key), so accept both shapes.
        for item in context.get_ca_certs(binary_form=True):
            der = item.get("data") if isinstance(item, dict) else item
            if not der:
                continue
            _add_pem(extra, seen, ssl.DER_cert_to_PEM_cert(der))
        if extra:
            sources.append("ssl default paths")
    except Exception:
        pass  # the keychain reader below may still work
    try:
        found = _keychain_pems(seen)
    except Exception:
        found = []
    if found:
        extra.extend(found)
        sources.append("macOS system keychains")
    try:
        found = _distro_ca_pems(seen)
    except Exception:
        found = []
    if found:
        extra.extend(found)
        sources.append("distribution CA files")
    return extra, _pem_issuers(extra[:MAX_SAMPLED_ISSUERS]), sources


def _add_pem(blocks: list[str], seen: set[str], pem: str) -> None:
    """Append `pem` unless its body is empty or already collected."""
    body = _pem_body(pem)
    if body and body not in seen:
        seen.add(body)
        blocks.append(pem)


def _keychain_pems(seen: set[str]) -> list[str]:
    """Certificates from the macOS system keychains, as PEM (empty off macOS).

    ``security find-certificate -a -p`` is the supported, read-only way to get them;
    ``-a`` means every certificate and ``-p`` means PEM.  Nothing is written and no
    password is requested.
    """
    if sys.platform != "darwin":
        return []
    found: list[str] = []
    for path in KEYCHAIN_PATHS:
        if not os.path.exists(path):
            continue
        try:
            completed = subprocess.run(
                [SECURITY_BIN, "find-certificate", "-a", "-p", path],
                capture_output=True,
                text=True,
                timeout=KEYCHAIN_TIMEOUT_S,
                check=False,
            )
        except Exception:
            continue
        if completed.returncode != 0 or not completed.stdout:
            continue
        for pem in _split_pem(completed.stdout):
            _add_pem(found, seen, pem)
    return found


def _distro_ca_pems(seen: set[str]) -> list[str]:
    """Certificates from the distribution's CA bundle files, as PEM (empty off Linux).

    A backstop for the ``ssl`` reader: on most distributions that one already has these,
    which is why this usually adds nothing and costs one ``os.path.exists`` per path.
    Where it does fire -- a sandboxed QGIS, or a Python built without OpenSSL default
    paths -- it is the difference between "no trusted roots" and a working merge.
    """
    if not sys.platform.startswith("linux"):
        return []
    found: list[str] = []
    for path in DISTRO_CA_FILES:
        try:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except Exception:
            continue  # unreadable is not an error: another path may still work
        for pem in _split_pem(text):
            _add_pem(found, seen, pem)
    return found


def _pem_issuers(pems: list[str]) -> list[str]:
    """Organisation/common names for a few certificates, for the log line only.

    A bare SSLContext loaded with ``cadata`` reports exactly the certificates given
    to it, so this needs no temp files and no assumptions about enumeration order.
    """
    if not pems:
        return []
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata="".join(pems))
        names = []
        for info in context.get_ca_certs():
            name = _rdn_name(info.get("issuer")) or _rdn_name(info.get("subject"))
            if name and name not in names:
                names.append(name)
        return names
    except Exception:
        return []


def _rdn_name(rdns: Any) -> str:
    """Pull an organisation (or common) name out of a decoded RDN sequence."""
    try:
        entries = [pair for rdn in rdns or () for pair in rdn]
    except Exception:
        return ""
    for wanted in ("organizationName", "commonName"):
        for name, value in entries:
            if name == wanted and value:
                return str(value)
    return ""


def _pem_body(pem: str) -> str:
    """Normalise a PEM block so duplicates compare equal."""
    return "".join(line.strip() for line in pem.splitlines() if "-----" not in line)


def _bundle_dir() -> str:
    """Directory for the merged bundle: a writable per-user cache location."""
    override = os.environ.get("RS_CA_BUNDLE_DIR")
    if override:
        return override
    try:
        from qgis.PyQt.QtCore import QStandardPaths

        from ..compat import CACHE_LOCATION

        path = QStandardPaths.writableLocation(CACHE_LOCATION)
        if isinstance(path, str) and path:
            return os.path.join(path, "RiverscapesViewer")
    except Exception:
        pass
    return os.path.join(tempfile.gettempdir(), "RiverscapesViewer")


def _write_bundle(pems: list[str]) -> str:
    """Write the merged bundle atomically and return its path."""
    directory = _bundle_dir()
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, BUNDLE_FILENAME)
    text = "".join(pems)
    if len(text.encode("utf-8")) > MAX_BUNDLE_BYTES:
        raise ValueError(f"merged CA bundle would be {len(text)} bytes, refusing to write it")
    # Write beside the target then rename, so a half-written bundle can never be used.
    handle = tempfile.NamedTemporaryFile("w", suffix=".tmp", dir=directory, delete=False, encoding="utf-8")
    try:
        handle.write(text)
        handle.close()
        try:
            os.chmod(handle.name, 0o600)
        except Exception:
            pass
        shutil.move(handle.name, path)
    except Exception:
        try:
            os.unlink(handle.name)
        except Exception:
            pass
        raise
    return path


# ---------------------------------------------------------------------------
# Explaining TLS failures to a human (shared by the API layer and diagnostics)
# ---------------------------------------------------------------------------

CERT_VERIFY_MARKERS = (
    "certificate verify failed",
    "CERTIFICATE_VERIFY_FAILED",
    "self-signed certificate",
    "unable to get local issuer certificate",
    "certificate has expired",  # also deterministic: retrying cannot help
)


def is_cert_verification_error(exc: BaseException | str) -> bool:
    """True when `exc` (or something it wraps) is a deterministic trust failure.

    Retrying these is pointless: the same certificate will be presented every time.
    Accepts a string as well, because the diagnostics report carries error text
    rather than live exception objects.
    """
    if isinstance(exc, str):
        return any(marker in exc for marker in CERT_VERIFY_MARKERS)
    for candidate in _exception_chain(exc):
        if isinstance(candidate, ssl.SSLCertVerificationError):
            return True
        text = str(candidate)
        if any(marker in text for marker in CERT_VERIFY_MARKERS):
            return True
    return False


def describe_tls_failure(exc: BaseException | str) -> str:
    """Return an actionable explanation of a TLS error, or "" when it is not one.

    The wording is shared by the plugin log, the upload dialog and the diagnostics
    report so a client sees the same story everywhere.
    """
    if not is_cert_verification_error(exc):
        return ""
    observed = _first_line(str(exc))
    return (
        f"TLS certificate verification failed: {observed}\n"
        "This Python cannot verify the certificate the network presented. On a corporate network that is\n"
        "usually a TLS-inspecting proxy whose CA is in the operating system trust store but not in Python's\n"
        f"bundled CA list ({MERGE_ENV_VAR} points Python at the list it uses).\n"
        "Run Tools -> 'Diagnose Connection to Data Exchange...' for the full report, which names the CA and\n"
        "says whether the plugin's operating-system trust merge is in effect."
    )


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """The exception plus everything it wraps, without looping forever."""
    chain = []
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        nxt = current.__cause__ or current.__context__
        if nxt is None:
            # Plenty of wrappers hand the original error to the constructor -- e.g.
            # ``requests``-style "Caused by ..." strings and the CLI's own error
            # classes -- rather than chaining it, so look in the arguments too.
            nxt = next((arg for arg in getattr(current, "args", ()) if isinstance(arg, BaseException)), None)
        current = nxt
    return chain


def _first_line(text: str) -> str:
    """First non-empty line, trimmed, so the message stays readable in a log."""
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:400]
    return ""


def _info_level() -> Any:
    """Qgis.Info without importing QGIS (falls back to a plain string)."""
    try:
        from qgis.core import Qgis

        return Qgis.Info
    except Exception:
        return "INFO"


def _warning_level() -> Any:
    """Qgis.Warning without importing QGIS (falls back to a plain string)."""
    try:
        from qgis.core import Qgis

        return Qgis.Warning
    except Exception:
        return "WARNING"
