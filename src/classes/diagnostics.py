"""Connectivity diagnostics for the Riverscapes Data Exchange (support tool).

Uploading a project to the Data Exchange uses **three** different network paths
over **two** different HTTP stacks, and each can fail independently in ways that
look identical to the user ("upload failed", or worse, a five-minute silence):

1. GraphQL + OAuth polling -> ``requests`` (Python).  This stack uses its own CA
   bundle (``certifi``) and only honours ``HTTP_PROXY``/``HTTPS_PROXY`` environment
   variables -- it does **not** read the QGIS proxy settings or the OS trust store.
2. The file bytes -> ``QNetworkAccessManager`` (Qt), which *does* honour the QGIS
   proxy settings and Qt's CA handling.
3. The bytes themselves go straight to an S3 bucket via presigned URLs, a host
   that is completely different from the API host and is often blocked by
   corporate URL filtering ("cloud storage" category).

This module runs a series of independent, mostly read-only probes and turns them
into a plain-text report that a support engineer (or the user) can paste into an
email.  Everything is best-effort: a probe that raises is reported as a failed
check, never as a crashed tool.

The report is intentionally verbose about *environment* (QGIS build, plugin
version, Python, CA bundle, proxy configuration) because the majority of these
failures are environment-specific and reproducible from the header alone.

The module is importable without a running Qt event loop: the one probe that
needs Qt (the QGIS network stack comparison) is injected by the caller via
``qt_probe`` so that it can be executed on the GUI thread.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import os
import platform
import socket
import ssl
import sys
import traceback
from typing import Any, Callable
import urllib.parse

import requests

from .settings import CONSTANTS

# ── Check statuses ────────────────────────────────────────────────────────────
PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"
INFO = "INFO"
SKIP = "SKIP"

# Bumped whenever the report layout changes in a way that changes what a reader
# should expect from a given report.
REPORT_VERSION = 1

# Per-probe network timeout.  Short on purpose: this tool runs while the user waits.
REQUEST_TIMEOUT = 10

# A CA list older than this is worth flagging in the report: busy CAs rotate their
# intermediates, and a bundle published before the rotation cannot verify the result.
CA_BUNDLE_STALE_MONTHS = 24

API_URI = (CONSTANTS.get("DE_API_URL") or "https://api.data.riverscapes.net").rstrip("/")
AUTH_DOMAIN = CONSTANTS["DE_API_AUTH"]["domain"]
WAREHOUSE_URL = CONSTANTS["warehouseUrl"]

# Hosts that must be reachable for an upload to work, and why we care about each.
HOST_PURPOSE = {
    urllib.parse.urlparse(API_URI).hostname: "Data Exchange GraphQL API + OAuth callback/poll",
    AUTH_DOMAIN: "Auth0 login (the browser hits this too)",
    urllib.parse.urlparse(WAREHOUSE_URL).hostname: "Data Exchange web app (project pages)",
}

# S3 hosts that presigned uploads are sent to.  We cannot know the exact bucket
# from here (it is only revealed in a presigned URL), so we probe the regional
# endpoints -- if an org blocks *.amazonaws.com, this is where the bytes die.
S3_HOSTS = ("s3.us-west-2.amazonaws.com",)

# Certificate issuers we consider "public/normal".  Anything else in the chain is
# *not* proof of interception (plenty of enterprises run their own CA legitimately),
# but combined with a Python-side trust failure it is the signature of a
# TLS-inspecting proxy.
PUBLIC_ISSUER_HINTS = (
    "amazon",
    "digicert",
    "let's encrypt",
    "lets encrypt",
    "globalsign",
    "sectigo",
    "comodo",
    "google trust",
    "cloudflare",
    "isrg",
    "entrust",
    "godaddy",
    "microsoft",
    "usertrust",
    "certum",
    "ssl.com",
    "buypass",
)


@dataclass
class Check:
    """The result of a single probe.

    Attributes:
        name: short human-readable name, shown in the summary table.
        status: one of PASS / FAIL / WARN / INFO / SKIP.
        detail: one-line human-readable outcome.
        evidence: raw lines (headers, bodies, addresses) shown in the detail section.
        duration_ms: how long the probe took, when meaningful.
        advice: what to do about a non-PASS result; collected into the report's
            "what it likely means" section.
    """

    name: str
    status: str
    detail: str = ""
    evidence: list[str] = field(default_factory=list)
    duration_ms: int | None = None
    advice: str = ""


@dataclass
class QtProbeResult:
    """Result of a request made through the Qt/QGIS network stack.

    Attributes:
        status: HTTP status code, or None if the request never produced a response.
        error: Qt's ``errorString()`` (empty string means no error).
        body: response body, truncated by the probe.
        elapsed_ms: wall-clock duration of the request.
    """

    status: int | None = None
    error: str = ""
    body: str = ""
    elapsed_ms: int | None = None


@dataclass
class DiagnosticsReport:
    """A completed run: environment header + checks, rendered as plain text."""

    environment: list[tuple[str, str]] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    started: datetime.datetime = field(default_factory=datetime.datetime.now)
    finished: datetime.datetime | None = None
    extra_url: str = ""

    def counts(self) -> dict[str, int]:
        """Return the number of checks in each status."""
        out = {PASS: 0, FAIL: 0, WARN: 0, INFO: 0, SKIP: 0}
        for check in self.checks:
            out[check.status] = out.get(check.status, 0) + 1
        return out

    def headline(self) -> str:
        """One-line verdict, suitable for a dialog label or an email subject."""
        counts = self.counts()
        problems = counts[FAIL] + counts[WARN]
        if counts[FAIL]:
            return f"{counts[FAIL]} check(s) FAILED, {counts[WARN]} warning(s) -- see the report below."
        if problems:
            return f"No hard failures, but {counts[WARN]} warning(s) -- see the report below."
        return f"All {counts[PASS]} connection check(s) passed."

    def text(self, width: int = 100) -> str:
        """Render the whole report as plain text (email/paste friendly).

        Args:
            width: rough line width for the banner rules; the body is not wrapped
                because most of it is better left un-wrapped for copying.

        Returns:
            The report as a single string ending in a newline.
        """
        rule = "=" * width
        lines: list[str] = [rule, "Riverscapes Viewer - Data Exchange Connectivity Report", rule]
        lines.append(f"Generated : {self.started.strftime('%Y-%m-%d %H:%M:%S')} (local time)")
        lines.append(f"Format    : {REPORT_VERSION}")
        if self.finished is not None:
            lines.append(f"Duration  : {(self.finished - self.started).total_seconds():.1f}s")
        lines.append("")

        lines.append("-- ENVIRONMENT " + "-" * max(0, width - 14))
        key_width = max([len(k) for k, _ in self.environment] + [12]) + 1
        for key, value in self.environment:
            lines.append(f"{key:<{key_width}}: {value}")
        lines.append("")

        lines.append("-- SUMMARY " + "-" * max(0, width - 10))
        for check in self.checks:
            timing = f"  [{check.duration_ms}ms]" if check.duration_ms is not None else ""
            lines.append(f"[{check.status:<4}] {check.name}{timing}")
            if check.detail:
                lines.append(f"       {check.detail}")
        counts = self.counts()
        lines.append("")
        lines.append(f"{counts[PASS]} passed, {counts[FAIL]} failed, {counts[WARN]} warning(s), {counts[INFO]} info, {counts[SKIP]} skipped")
        lines.append("")

        lines.append("-- DETAIL " + "-" * max(0, width - 9))
        for idx, check in enumerate(self.checks, start=1):
            lines.append(f"{idx}. {check.name} [{check.status}]")
            if check.detail:
                lines.append(f"   {check.detail}")
            for ev_line in check.evidence:
                for part in str(ev_line).splitlines() or [""]:
                    lines.append(f"   | {part}")
            lines.append("")

        advice = [(c.name, c.advice) for c in self.checks if c.advice and c.status in (FAIL, WARN)]
        if advice:
            lines.append("-- WHAT IT LIKELY MEANS " + "-" * max(0, width - 22))
            for name, text in advice:
                lines.append(f"[{name}]")
                for part in text.splitlines():
                    lines.append(f"   {part}" if part else "")
                lines.append("")

        if self.extra_url:
            lines.append("-- EXTRA URL TESTED " + "-" * max(0, width - 19))
            lines.append(self.extra_url)
            lines.append("")

        lines.append(rule)
        return "\n".join(lines) + "\n"


class DiagnosticsRunner:
    """Runs the probes and collects them into a :class:`DiagnosticsReport`.

    Args:
        on_check: called (from the calling thread) after each check completes, so
            a UI can stream results as they arrive.
        extra_url: an optional user-supplied URL to probe (typically a presigned
            upload URL copied out of the plugin log).
        qt_probe: callable ``(url, timeout_ms) -> QtProbeResult`` used for the
            QGIS/Qt network stack comparison.  Must be safe to call from the
            thread running the diagnostics -- i.e. the dialog supplies one that
            marshals the call onto the GUI thread.  When omitted, that check is
            reported as SKIP.
        log: optional ``(message, level)`` sink for the QGIS message log.
        cancel_check: returns True when the caller wants the run aborted.
    """

    def __init__(
        self,
        on_check: Callable[[Check], None] | None = None,
        extra_url: str = "",
        qt_probe: Callable[[str, int], QtProbeResult] | None = None,
        log: Callable[[str, Any], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        self.on_check = on_check
        self.extra_url = (extra_url or "").strip()
        self.qt_probe = qt_probe
        self.log = log
        self.cancel_check = cancel_check or (lambda: False)
        self.checks: list[Check] = []
        self._environment: list[tuple[str, str]] = []

    # ── plumbing ─────────────────────────────────────────────────────────────
    def _emit(self, check: Check) -> Check:
        """Record a check, notify the caller and return it."""
        self.checks.append(check)
        if self.log is not None:
            try:
                self.log(f"Diagnostics: [{check.status}] {check.name} -- {check.detail}", _log_level(check.status))
            except Exception:  # pragma: no cover - logging must never break the run
                pass
        if self.on_check is not None:
            try:
                self.on_check(check)
            except Exception:  # pragma: no cover
                pass
        return check

    def _guard(self, name: str, fn: Callable[[], Check], advice: str = "") -> Check:
        """Run one probe, converting any exception into a FAIL check.

        A diagnostics tool that crashes on the broken machine is useless, so every
        probe is isolated here.
        """
        if self.cancel_check():
            return self._emit(Check(name, SKIP, "Skipped (cancelled)"))
        started = datetime.datetime.now()
        try:
            check = fn()
        except Exception as exc:  # deliberately broad: never crash the tool
            check = Check(
                name,
                FAIL,
                f"{type(exc).__name__}: {exc}",
                evidence=traceback.format_exc().splitlines()[-6:],
                advice=advice,
            )
        if check.duration_ms is None:
            check.duration_ms = int((datetime.datetime.now() - started).total_seconds() * 1000)
        return self._emit(check)

    # ── probes ───────────────────────────────────────────────────────────────
    def environment_check(self) -> Check:
        """Report versions and the pieces of configuration that decide the outcome."""
        from qgis.core import Qgis
        from qgis.PyQt.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

        # The plugin version is read from the plugin root's __version__.py (see
        # _plugin_version): the relative import depth depends on how QGIS packaged
        # the plugin, and the version is the one fact the report must not be missing.
        plugin_version = _plugin_version()

        env = self._environment_lines(Qgis, QT_VERSION_STR, PYQT_VERSION_STR, plugin_version)
        # Prepend: the QGIS/plugin versions are the first thing support needs to see.
        self._environment[:0] = env

        qgis_ver = str(getattr(Qgis, "QGIS_VERSION", "unknown"))
        python_ver = platform.python_version()
        return Check(
            "Versions and environment",
            INFO,
            f"QGIS {qgis_ver} | plugin {plugin_version} | Python {python_ver} | Qt {QT_VERSION_STR} | {platform.platform()}",
            evidence=[f"{k} = {v}" for k, v in env],
        )

    def _environment_lines(self, Qgis: Any, qt_version: str, pyqt_version: str, plugin_version: str) -> list[tuple[str, str]]:
        """Build the QGIS/plugin part of the report's environment header.

        The Python/OS/CA/proxy part is added by :meth:`_base_environment_lines`, which
        needs no QGIS import -- so the report still carries the useful environment
        facts even when the QGIS import itself is what is broken.
        """
        lines: list[tuple[str, str]] = [
            ("QGIS version", f"{getattr(Qgis, 'QGIS_VERSION', 'unknown')} (build {getattr(Qgis, 'QGIS_VERSION_INT', '?')}, release {getattr(Qgis, 'QGIS_RELEASE_NAME', '?')})"),
            ("Plugin version", f"Riverscapes Viewer {plugin_version}"),
            ("Qt / PyQt", f"Qt {qt_version} / PyQt {pyqt_version}"),
        ]
        return lines

    def _base_environment_lines(self) -> list[tuple[str, str]]:
        """Environment facts that do not need QGIS to be importable."""
        lines: list[tuple[str, str]] = [
            ("Python", f"{platform.python_version()} ({platform.python_implementation()})"),
            ("Python executable", sys.executable),
            ("Operating system", f"{platform.platform()} [{platform.machine()}]"),
            ("Data Exchange API", API_URI + ("  (STAGING -- RS_STAGING is set)" if os.environ.get("RS_STAGING", "").lower() == "true" else "")),
            ("Data Exchange web app", WAREHOUSE_URL),
            ("Auth0 domain", AUTH_DOMAIN),
        ]
        try:
            import urllib3

            lines.append(("requests / urllib3", f"{requests.__version__} / {urllib3.__version__}"))
        except Exception as exc:
            lines.append(("requests / urllib3", f"{getattr(requests, '__version__', '?')} / (urllib3 version unavailable: {exc})"))
        lines.append(("CA bundle (requests)", _certifi_line()))
        for var in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
            lines.append((var, os.environ.get(var) or "(not set)"))
        return lines

    def ca_bundle_check(self) -> Check:
        """Report whether the CA list `requests` verifies against is recent enough.

        QGIS bundles its own (sometimes years-old) certifi inside the application
        bundle.  A stale CA list is a classic cause of "certificate verify failed"
        on an otherwise healthy network: the CA that signed the server certificate
        rotated in after that list was published.
        """
        name = "CA bundle freshness"
        age = _certifi_age_months()
        bundle = _certifi_line()
        overrides = {var: os.environ.get(var) for var in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE") if os.environ.get(var)}
        evidence = [bundle, f"age = {age:.0f} months ({age / 12:.1f} years)" if age is not None else "age = unknown"]
        evidence += [f"{var} = {value}" for var, value in overrides.items()]
        if age is None:
            return Check(name, SKIP, "Could not determine the CA bundle's age (the certifi version is not date-based)", evidence=evidence)
        if overrides:
            configured = ", ".join(f"{var}={value}" for var, value in overrides.items())
            return Check(name, PASS, f"An override is configured ({configured}), so requests does not use the bundled list", evidence=evidence)
        if age > CA_BUNDLE_STALE_MONTHS:
            return Check(
                name,
                WARN,
                f"The CA list requests verifies against is {age:.0f} months old ({bundle.split(' -> ')[0]})",
                evidence=evidence,
                advice=(
                    "Not a fault by itself, but if any TLS check above reports 'certificate verify failed' this is\n"
                    "the likely cause: a certificate authority that signed the Data Exchange certificate after this\n"
                    "list was published is not trusted by it. QGIS ships its own certifi inside its application\n"
                    "bundle, so updating QGIS is one fix. Alternatively point requests at a newer list by setting\n"
                    "REQUESTS_CA_BUNDLE to a current cacert.pem before launching QGIS. Note that SSL_CERT_FILE and\n"
                    "SSL_CERT_DIR -- which QGIS sets for its own use -- are IGNORED by requests/certifi, so setting\n"
                    "those is not a workaround here."
                ),
            )
        return Check(name, PASS, f"The CA list is {age:.0f} months old", evidence=evidence)

    def proxy_check(self) -> Check:
        """Report the proxy configuration the two HTTP stacks will actually use.

        This is the single most common cause of "works for me, not for them": the
        browser and Qt use the OS/QGIS proxy, ``requests`` only uses env vars.
        """
        env_lines = []
        found_env = []
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
            value = os.environ.get(var)
            if value:
                found_env.append(f"{var}={value}")
            env_lines.append(f"{var} = {value or '(not set)'}")

        qgis_lines = self._qgis_proxy_lines()
        status = WARN if (found_env or any("enabled = True" in line for line in qgis_lines)) else INFO
        detail = "; ".join(found_env) if found_env else "No proxy environment variables set"
        if not found_env:
            detail += "; QGIS proxy settings below"
        return Check(
            "Proxy configuration",
            status,
            detail,
            evidence=["Environment variables:"] + [f"  {line}" for line in env_lines] + ["QGIS settings:"] + [f"  {line}" for line in qgis_lines],
            advice=(
                "A proxy is configured. The Python `requests` calls (login, profile, validate, finalize) only honour\n"
                "the HTTP_PROXY/HTTPS_PROXY environment variables -- they do NOT use the QGIS proxy settings or the\n"
                "operating system's settings that your browser uses. If the browser can reach the Data Exchange but the\n"
                "plugin cannot, an authenticated (NTLM/Kerberos) or TLS-inspecting proxy is the usual reason."
            )
            if status == WARN
            else "",
        )

    def _qgis_proxy_lines(self) -> list[str]:
        """Read the QGIS proxy configuration from QgsSettings (never raises)."""
        try:
            from qgis.core import QgsSettings

            settings = QgsSettings()
            keys = {
                "proxyEnabled": "proxy/proxyEnabled",
                "proxyType": "proxy/proxyType",
                "proxyHost": "proxy/proxyHost",
                "proxyPort": "proxy/proxyPort",
                "proxyUser": "proxy/proxyUser",
                "excludedUrls": "proxy/proxyExcludedUrls",
            }
            out = []
            for label, key in keys.items():
                try:
                    out.append(f"{label} = {settings.value(key, '')}")
                except Exception:
                    out.append(f"{label} = (unreadable)")
            return out
        except Exception as exc:
            return [f"(QGIS proxy settings unavailable: {exc})"]

    def dns_check(self, host: str) -> Check:
        """Resolve one host and report every address returned."""
        started = datetime.datetime.now()
        try:
            infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            addresses = sorted({info[4][0] for info in infos})
        except Exception as exc:
            return Check(
                f"DNS: {host}",
                FAIL,
                f"Could not resolve {host}: {exc}",
                advice=(f"DNS resolution for {host} failed. That is usually a VPN/proxy that is down, or a DNS filter\nthat blocks the domain outright. Check that the browser can open the same host."),
            )
        elapsed = int((datetime.datetime.now() - started).total_seconds() * 1000)
        return Check(f"DNS: {host}", PASS, f"{host} -> {', '.join(addresses)}", duration_ms=elapsed)

    def tls_check(self, host: str) -> Check:
        """Hand-shake with the host and report the certificate chain's issuer.

        Python's own TLS stack with the platform trust store disabled is used here
        (``create_default_context``) so that a verification failure shows up as
        itself rather than being hidden.
        """
        started = datetime.datetime.now()
        context = ssl.create_default_context()
        try:
            with socket.create_connection((host, 443), timeout=REQUEST_TIMEOUT) as raw:
                with context.wrap_socket(raw, server_hostname=host) as tls:
                    cert = tls.getpeercert() or {}
                    protocol = tls.version()
                    cipher = tls.cipher()[0] if tls.cipher() else "?"
        except ssl.SSLError as exc:
            return Check(
                f"TLS: {host}",
                FAIL,
                f"TLS handshake/verification failed: {exc}",
                advice=(
                    "Python could not verify the certificate chain presented by the server. On a corporate network\n"
                    "this is almost always TLS interception (Zscaler/Netskope/Palo Alto re-signing traffic) or a\n"
                    "missing internal root CA. Browsers and QGIS can be configured to accept it; the plugin's\n"
                    "`requests` calls use the bundled `certifi` list and cannot. This alone will break login, the\n"
                    "profile lookup, validation and finalize."
                ),
            )
        except Exception as exc:
            return Check(f"TLS: {host}", FAIL, f"Could not connect to {host}:443 -- {exc}")

        issuer = _rdn_to_dict(cert.get("issuer"))
        subject = _rdn_to_dict(cert.get("subject"))
        issuer_name = issuer.get("organizationName") or issuer.get("commonName") or "?"
        issuer_cn = issuer.get("commonName") or "?"
        evidence = [
            f"protocol = {protocol}, cipher = {cipher}",
            f"subject  = {subject.get('commonName', '?')}",
            f"issuer   = {issuer_name} / {issuer_cn}",
            f"valid    = {cert.get('notBefore', '?')} .. {cert.get('notAfter', '?')}",
            f"altNames = {', '.join(sorted({n for kind, n in cert.get('subjectAltName', ()) if kind == 'DNS'}))[:200]}",
        ]
        intercepted = not any(hint in issuer_name.lower() or hint in issuer_cn.lower() for hint in PUBLIC_ISSUER_HINTS)
        elapsed = int((datetime.datetime.now() - started).total_seconds() * 1000)
        if intercepted:
            evidence.append("NOTE: the issuer is not a well-known public CA -- if this machine is on a corporate network, TLS interception is likely.")
            return Check(
                f"TLS: {host}",
                WARN,
                f"Connected ({protocol}) but the chain is issued by '{issuer_name} / {issuer_cn}', which is not a public CA",
                evidence=evidence,
                duration_ms=elapsed,
                advice=(
                    "The certificate is signed by something other than a public CA, which is the signature of a\n"
                    "TLS-inspecting proxy. Python's `requests` (used for every plugin API call) trusts only the\n"
                    "bundled `certifi` list, so anything the proxy re-signs will fail with 'certificate verify failed'."
                ),
            )
        return Check(f"TLS: {host}", PASS, f"TLS {protocol}, chain issued by '{issuer_name} / {issuer_cn}'", evidence=evidence, duration_ms=elapsed)

    def _http(
        self,
        method: str,
        url: str,
        json_body: dict | None = None,
        headers: dict | None = None,
        data: dict | None = None,
        allow_redirects: bool = False,
    ) -> tuple[requests.Response | None, str]:
        """Perform one HTTP request, returning (response, error-string)."""
        try:
            response = requests.request(
                method,
                url,
                json=json_body,
                headers=headers,
                data=data,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=allow_redirects,
            )
            return response, ""
        except Exception as exc:  # the whole point is to report these
            return None, f"{type(exc).__name__}: {exc}"

    def graphql_check(self) -> Check:
        """Probe the GraphQL endpoint unauthenticated, proving basic reachability.

        ``{__typename}`` needs no permissions and no token, so a 200 here means
        DNS, TCP, TLS, the proxy AND the WAF all allow this machine to talk to the
        Data Exchange API.  Anything else localises the problem to the network.
        """
        payload = {"query": "{__typename}"}
        response, error = self._http("POST", API_URI, json_body=payload)
        if response is None:
            return Check(
                "GraphQL API reachable",
                FAIL,
                f"Could not POST to {API_URI} -- {error}",
                advice=(
                    "The plugin cannot reach the Data Exchange GraphQL API at all. Compare the 'Qt / QGIS network\n"
                    "stack' check: if Qt succeeds where Python fails, the cause is TLS interception or the proxy\n"
                    "configuration (see the proxy check). If both fail, the host is blocked or the network is down."
                ),
            )
        body = response.text[:300]
        evidence = [f"POST {API_URI}", f"status = {response.status_code}", f"body = {body}"]
        if response.status_code == 200:
            try:
                parsed = response.json()
            except ValueError:
                parsed = {}
            if parsed.get("data", {}).get("__typename") == "Query":
                return Check("GraphQL API reachable", PASS, f"HTTP 200, GraphQL responded ({response.elapsed.total_seconds() * 1000:.0f}ms)", evidence=evidence)
            return Check("GraphQL API reachable", FAIL, f"HTTP 200 but unexpected GraphQL payload: {body}", evidence=evidence)
        return Check(
            "GraphQL API reachable",
            FAIL,
            f"HTTP {response.status_code} from the GraphQL endpoint",
            evidence=evidence,
            advice=("The endpoint answered, but not with a GraphQL response. A 403 here usually means a WAF, proxy or\negress filter is intercepting the request rather than the API rejecting it."),
        )

    def qt_stack_check(self, url: str) -> Check:
        """Compare the QGIS/Qt network stack with Python's against the same URL.

        This is the decisive check: Qt honours the QGIS proxy configuration and the
        platform trust store, Python does not.  A pass/fail split between the two
        localises the fault precisely.
        """
        name = "Qt / QGIS network stack"
        if self.qt_probe is None:
            return Check(name, SKIP, "Not available in this build")
        result = self.qt_probe(url, REQUEST_TIMEOUT * 1000)
        if result is None:
            return Check(name, SKIP, "Qt probe did not return (timed out waiting for the GUI thread)")
        evidence = [
            f"GET {url}",
            f"status = {result.status}",
            f"qt error = {result.error or '(none)'}",
            f"body = {result.body[:200]}",
        ]
        if result.status is not None:
            # An HTTP status means the request/response exchange completed, so the Qt
            # stack DID reach the server.  Qt also fills errorString() for any 4xx/5xx
            # ("server replied: Not Found"), which is not a transport failure --
            # treating it as one reported a working network as broken.
            detail = f"HTTP {result.status} via the QGIS/Qt stack ({result.elapsed_ms}ms)"
            if result.error:
                detail += f" -- Qt calls this an error ('{result.error}') because it reports 4xx/5xx that way"
            return Check(name, PASS, detail, evidence=evidence)
        return Check(
            name,
            FAIL,
            f"Qt request failed: {result.error or 'no response'}",
            evidence=evidence,
            advice=("Even Qt could not complete the request. That points at the network path itself (proxy settings in\nQGIS, VPN, firewall) rather than at Python-specific trust configuration."),
        )

    def oauth_callback_check(self) -> Check:
        """Check the server-side OAuth callback route exists and answers.

        Hitting it without a nonce/code must produce a 400 from the Data Exchange,
        which proves the route is deployed and reachable.  A 403 'Missing
        Authentication Token' means an egress filter is rewriting the path.
        """
        url = f"{API_URI}/auth/callback?nonce=AAAAAAAAAAAAAAAAAAAAAAAA"
        response, error = self._http("GET", url)
        if response is None:
            return Check("OAuth callback route", FAIL, f"Could not reach {url} -- {error}")
        evidence = [f"GET {url}", f"status = {response.status_code}", f"body = {response.text[:200]}"]
        if response.status_code == 400 and "authorization code" in response.text:
            return Check("OAuth callback route", PASS, "HTTP 400 (expected: no authorization code supplied)")
        if response.status_code == 403 and "Missing Authentication Token" in response.text:
            return Check(
                "OAuth callback route",
                FAIL,
                "HTTP 403 'Missing Authentication Token' -- the route is not visible from this network",
                evidence=evidence,
                advice=(
                    "The API gateway does not recognise the /auth/callback route from this network, which usually means\n"
                    "a filtering proxy is blocking or rewriting the path. The browser login will appear to succeed and\n"
                    "the plugin will never receive the code."
                ),
            )
        return Check("OAuth callback route", WARN, f"Unexpected HTTP {response.status_code}", evidence=evidence)

    def oauth_poll_check(self) -> Check:
        """Probe the OAuth poll route twice and look for caching of the 404.

        The plugin polls the SAME url every 2 seconds for up to 5 minutes.  The
        server's 'not parked yet' answer is a 404 with no cache headers, and 404 is
        heuristically cacheable -- so a caching intermediary can pin that 404 for
        the whole window and the plugin never sees the code even though the login
        worked.
        """
        nonce = "A" * 24
        url = f"{API_URI}/auth/poll/{nonce}"
        first, error = self._http("GET", url)
        if first is None:
            return Check("OAuth poll route", FAIL, f"Could not reach {url} -- {error}")
        second, _ = self._http("GET", url)

        first_body = first.text[:120]
        second_body = second.text[:120] if second is not None else "(no second response)"
        headers = {k.lower(): v for k, v in first.headers.items()}
        cache_headers = {k: v for k, v in headers.items() if k in ("cache-control", "expires", "pragma", "age", "via", "x-cache", "etag", "date")}
        evidence = [
            f"GET {url} (twice, identical)",
            f"status = {first.status_code} (first) / {second.status_code if second else '?'} (second)",
            f"body   = {first_body}  |  {second_body}",
            "cache/age headers:",
        ] + [f"  {k} = {v}" for k, v in sorted(cache_headers.items())]

        if first.status_code == 403 and "Missing Authentication Token" in first.text:
            return Check(
                "OAuth poll route",
                FAIL,
                "HTTP 403 -- the poll route is not visible from this network",
                evidence=evidence,
                advice=("Every poll request is being blocked before it reaches the Data Exchange. The browser login can\nsucceed while the plugin waits forever, then times out after 5 minutes."),
            )
        if first.status_code == 200:
            return Check("OAuth poll route", WARN, f"HTTP 200 for an unbound nonce (unexpected): {first_body}", evidence=evidence)
        if first.status_code != 404:
            return Check("OAuth poll route", WARN, f"Unexpected HTTP {first.status_code}", evidence=evidence)

        advice = ""
        status = PASS
        detail = "HTTP 404 'not_found' as expected (nothing parked for this test nonce)"
        if "cache-control" not in headers:
            status = WARN
            # Deliberately a WARNING, not a failure: nothing is provably broken.  The
            # wording says so, so a reader does not go chasing a red herring.
            detail = "HTTP 404 as expected, but the response carries no Cache-Control/no-store header (latent caching risk, NOT a detected failure)"
            x_cache = headers.get("x-cache", "")
            if x_cache:
                detail += f"; the CDN reported x-cache: '{x_cache}'"
            advice = (
                "This is a latent risk, not a fault. The 404 'not parked yet' answer has no Cache-Control/no-store\n"
                "header, and 404 is cacheable by default -- so a proxy or security appliance between the user and\n"
                "the Data Exchange COULD cache that 404, in which case the plugin polls for the full 5 minutes and\n"
                "never sees the authorization code even though the login succeeded. If you are reading this because\n"
                "login repeatedly times out, ask the user to open the poll URL from the plugin log in their browser\n"
                "right after logging in: if the server still says not_found while the web app shows them logged in,\n"
                "that is the cause. Server-side fix: add Cache-Control: no-store to /auth/poll responses."
            )
        if second is not None and (second.status_code != first.status_code or second.text != first.text):
            status = WARN
            detail += "; the second identical request returned a DIFFERENT response (caching/proxy interference)"
        return Check("OAuth poll route", status, detail, evidence=evidence, advice=advice)

    def auth0_authorize_check(self) -> Check:
        """Confirm Auth0 still accepts the plugin's redirect_uri.

        Auth0 answers "Callback URL mismatch" when the registered redirect URI does
        not match, which would make every login fail no matter how good the
        network is.
        """
        nonce = "A" * 24
        redirect_uri = f"{API_URI}/auth/callback?nonce={nonce}"
        params = {
            "client_id": CONSTANTS["DE_API_AUTH"]["clientId"],
            "response_type": "code",
            "scope": CONSTANTS["DE_API_AUTH"]["scope"],
            "state": "diagnostics",
            "audience": CONSTANTS["DE_API_AUTH"]["audience"],
            "redirect_uri": redirect_uri,
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
        }
        url = f"https://{AUTH_DOMAIN}/authorize?" + urllib.parse.urlencode(params)
        response, error = self._http("GET", url)
        if response is None:
            return Check(
                "Auth0 authorize endpoint",
                FAIL,
                f"Could not reach {AUTH_DOMAIN} -- {error}",
                advice=("The browser will not be able to open the login page either. Check that auth.riverscapes.net is\nallowed by the proxy/firewall."),
            )
        body = response.text
        evidence = [f"GET https://{AUTH_DOMAIN}/authorize?...", f"status = {response.status_code}", f"redirect_uri = {redirect_uri}"]
        if "Callback URL mismatch" in body:
            return Check(
                "Auth0 authorize endpoint",
                FAIL,
                "Auth0 rejected the redirect_uri: 'Callback URL mismatch'",
                evidence=evidence,
                advice=(
                    "This is a server-side configuration problem, not a network problem: the callback URL is missing\n"
                    "from the Auth0 application's Allowed Callback URLs. No user will be able to log in until it is\n"
                    "added (see rs-web-monorepo docs/oauth-callback-flow.md)."
                ),
            )
        if response.status_code in (200, 302, 400, 403) and "access_denied" not in body:
            return Check("Auth0 authorize endpoint", PASS, f"Auth0 accepted the redirect_uri (HTTP {response.status_code})", evidence=evidence)
        return Check("Auth0 authorize endpoint", WARN, f"Unexpected response from Auth0 (HTTP {response.status_code})", evidence=evidence)

    def token_endpoint_check(self) -> Check:
        """Confirm the Auth0 token endpoint is reachable (it is called with POST)."""
        url = f"https://{AUTH_DOMAIN}/oauth/token"
        data = {
            "grant_type": "authorization_code",
            "client_id": CONSTANTS["DE_API_AUTH"]["clientId"],
            "code": "diagnostics-invalid-code",
            "code_verifier": "diagnostics",
            "redirect_uri": f"{API_URI}/auth/callback",
        }
        response, error = self._http("POST", url, data=data, headers={"content-type": "application/x-www-form-urlencoded"})
        if response is None:
            return Check(
                "Auth0 token endpoint",
                FAIL,
                f"Could not POST to {url} -- {error}",
                advice=("The plugin exchanges the authorization code at this endpoint. If the browser login works but this\nPOST is blocked, the plugin logs 'Authentication timed out' or an HTTP error and no token is ever\nissued."),
            )
        evidence = [f"POST {url}", f"status = {response.status_code}", f"body = {response.text[:300]}"]
        # Any JSON error means the endpoint is alive and reachable; we sent a deliberately bad code.
        if response.status_code < 500 and response.text.strip().startswith("{"):
            return Check("Auth0 token endpoint", PASS, f"HTTP {response.status_code} with a JSON error response (expected: the code is invalid)", evidence=evidence)
        return Check(
            "Auth0 token endpoint",
            WARN,
            f"Unexpected HTTP {response.status_code} (expected a JSON error for the invalid code)",
            evidence=evidence,
            advice="The token endpoint did not answer with the JSON error we expect. An HTML body or a 5xx here points at an intercepting proxy.",
        )

    def authenticated_check(self) -> Check:
        """If the plugin already holds a token, verify the API accepts it.

        Distinguishes 'the network is fine but this user/token is not authorised'
        from 'nothing can talk to the API'.
        """
        name = "Authenticated API access"
        try:
            from .GraphQLAPI import GraphQLAPI
        except Exception as exc:
            return Check(name, SKIP, f"Could not import GraphQLAPI: {exc}")

        token = getattr(GraphQLAPI, "_shared_access_token", None)
        expires = getattr(GraphQLAPI, "_shared_token_expires", None)
        if not token:
            return Check(name, SKIP, "No login token in this QGIS session -- open the upload dialog and log in, then re-run")
        masked = f"{token[:6]}...{token[-4:]} ({len(token)} chars)"
        expires_in = int(float(expires) - _now()) if expires else None
        payload = {"query": "{ profile { id name } }"}
        response, error = self._http("POST", API_URI, json_body=payload, headers={"authorization": f"Bearer {token}"})
        evidence = [
            f"token = {masked}",
            f"expires in = {expires_in}s" if expires_in is not None else "expires in = unknown",
        ]
        if response is None:
            return Check(name, FAIL, f"Could not use the existing token: {error}", evidence=evidence)
        evidence += [f"status = {response.status_code}", f"body = {response.text[:400]}"]
        if response.status_code == 200:
            parsed = response.json()
            errors = parsed.get("errors") or []
            if errors:
                messages = "; ".join(err.get("message", "?") for err in errors)
                advice = ""
                if any("authenticated" in str(err.get("message", "")).lower() for err in errors):
                    advice = (
                        "The API rejected the token as expired or invalid. The plugin should refresh it automatically;\n"
                        "if this keeps happening during long uploads the token is expiring mid-upload and the browser\n"
                        "login popup is being missed."
                    )
                return Check(name, FAIL, f"GraphQL error: {messages}", evidence=evidence, advice=advice)
            profile = (parsed.get("data") or {}).get("profile") or {}
            return Check(name, PASS, f"Token accepted; profile = {profile.get('name', '?')} ({profile.get('id', '?')})", evidence=evidence)
        return Check(
            name,
            FAIL,
            f"HTTP {response.status_code} with the existing token",
            evidence=evidence,
            advice="The API answered but not with profile data. A 401/403 here means the token or the account/permissions are the problem, not the network.",
        )

    def s3_egress_check(self, host: str) -> Check:
        """Check egress to the S3 host that presigned uploads are sent to.

        The file bytes never touch ``api.data.riverscapes.net``: they are PUT
        directly to an S3 bucket.  Organisations that allow the API but block
        "cloud storage" categories fail exactly here -- after a successful login,
        mid-upload.
        """
        started = datetime.datetime.now()
        try:
            context = ssl.create_default_context()
            with socket.create_connection((host, 443), timeout=REQUEST_TIMEOUT) as raw:
                with context.wrap_socket(raw, server_hostname=host) as tls:
                    protocol = tls.version()
        except Exception as exc:
            return Check(
                f"S3 / upload host: {host}",
                WARN,
                f"Not reachable: {exc}",
                advice=(
                    "If the API checks pass but this fails, uploads will log in fine and then fail while transferring\n"
                    "the actual files. Ask the network team to allow the S3 bucket host(s) that appear in the upload\n"
                    "URLs. If the exact bucket is known, paste one of its presigned URLs into the 'extra URL' box and\n"
                    "re-run."
                ),
            )
        elapsed = int((datetime.datetime.now() - started).total_seconds() * 1000)
        # A GET on the bare host returns an S3 XML error, which still proves routing.
        response, error = self._http("GET", f"https://{host}/")
        evidence = [f"TLS {protocol} to {host}:443"]
        if response is not None:
            evidence += [f"GET https://{host}/ -> {response.status_code}", f"body = {response.text[:160]}"]
            return Check(f"S3 / upload host: {host}", PASS, f"Reachable (TLS {protocol}, HTTP {response.status_code})", evidence=evidence, duration_ms=elapsed)
        evidence.append(f"GET https://{host}/ -> {error}")
        return Check(f"S3 / upload host: {host}", WARN, f"TLS connected but HTTP failed: {error}", evidence=evidence, duration_ms=elapsed)

    def extra_url_check(self, url: str) -> Check:
        """Probe a user-supplied URL (typically a presigned upload URL from the log).

        Only DNS/TCP/TLS + a GET are performed -- never a PUT -- so a real upload
        URL is not disturbed.
        """
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname
        name = "Extra URL"
        if not host:
            return Check(name, WARN, f"Could not parse a host out of {url!r}")
        started = datetime.datetime.now()
        try:
            addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
        except Exception as exc:
            return Check(name, FAIL, f"Could not resolve {host}: {exc}")
        try:
            context = ssl.create_default_context()
            with socket.create_connection((host, 443), timeout=REQUEST_TIMEOUT) as raw:
                with context.wrap_socket(raw, server_hostname=host) as tls:
                    protocol = tls.version()
                    issuer = _rdn_to_dict(tls.getpeercert().get("issuer"))
            issuer_name = issuer.get("organizationName") or issuer.get("commonName") or "?"
        except Exception as exc:
            return Check(
                name,
                FAIL,
                f"{host} resolved to {', '.join(addresses)} but the TLS handshake failed: {exc}",
                advice="This host is reachable but its certificate is not trusted -- the same TLS-interception problem, on the upload path.",
            )
        elapsed = int((datetime.datetime.now() - started).total_seconds() * 1000)
        evidence = [
            f"url = {url.split('?')[0]} (query string omitted)",
            f"{host} -> {', '.join(addresses)}",
            f"protocol = {protocol}, chain issued by '{issuer_name}'",
        ]
        return Check(name, PASS, f"{host} reachable (TLS {protocol}, issuer '{issuer_name}')", evidence=evidence, duration_ms=elapsed)

    # ── orchestration ────────────────────────────────────────────────────────
    def run(self) -> DiagnosticsReport:
        """Run every probe and return the assembled report."""
        report = DiagnosticsReport(started=datetime.datetime.now(), extra_url=self.extra_url)
        self._environment.extend(self._base_environment_lines())
        self._guard("Versions and environment", self.environment_check)
        self._guard("CA bundle freshness", self.ca_bundle_check)
        self._guard("Proxy configuration", self.proxy_check)

        for host in HOST_PURPOSE:
            if host:
                self._guard(f"DNS: {host}", lambda h=host: self.dns_check(h))
        for host in HOST_PURPOSE:
            if host:
                self._guard(f"TLS: {host}", lambda h=host: self.tls_check(h))

        self._guard("GraphQL API reachable", self.graphql_check)
        self._guard("Qt / QGIS network stack", lambda: self.qt_stack_check(f"{API_URI}/auth/poll/{'A' * 24}"))
        self._guard("OAuth callback route", self.oauth_callback_check)
        self._guard("OAuth poll route", self.oauth_poll_check)
        self._guard("Auth0 authorize endpoint", self.auth0_authorize_check)
        self._guard("Auth0 token endpoint", self.token_endpoint_check)
        self._guard("Authenticated API access", self.authenticated_check)

        for host in S3_HOSTS:
            self._guard(f"S3 / upload host: {host}", lambda h=host: self.s3_egress_check(h))
        if self.extra_url:
            self._guard("Extra URL", lambda: self.extra_url_check(self.extra_url))

        report.checks = self.checks
        report.environment = self._environment
        report.finished = datetime.datetime.now()
        return report


def _plugin_version() -> str:
    """Return the Riverscapes Viewer plugin version reported in the header.

    Read from the plugin root's ``__version__.py`` rather than by importing it: the
    relative-import depth depends on how the host QGIS packaged the plugin, and the
    version is the one fact the report must never be missing.
    """
    import re

    # <plugin root>/src/classes/diagnostics.py -> <plugin root>/__version__.py
    version_file = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "__version__.py")
    try:
        with open(version_file, encoding="utf-8") as handle:
            match = re.search(r"__version__\s*=\s*[\"']([^\"']+)[\"']", handle.read())
        if match:
            return match.group(1)
    except OSError:
        pass
    for depth in ("...", ".."):
        try:
            module = __import__(f"{depth}__version__", globals(), locals(), ["__version__"], 0)
            return str(module.__version__)
        except Exception:  # deliberately broad: any import failure just means 'try the next one'
            continue
    return "unknown"


def _rdn_to_dict(rdns) -> dict:
    """Flatten the ``ssl`` module's issuer/subject structure into a plain dict.

    ``SSLSocket.getpeercert()`` returns a distinguished name as a tuple of RDNs,
    each of which is itself a tuple of one or more ``(key, value)`` pairs -- e.g.
    ``((('countryName', 'US'),), (('organizationName', "Let's Encrypt"),), ...)``.
    Iterating it as flat pairs raises IndexError, so flatten it here.
    """
    out: dict = {}
    for rdn in rdns or ():
        for pair in rdn or ():
            if isinstance(pair, (tuple, list)) and len(pair) == 2:
                out[str(pair[0])] = str(pair[1])
    return out


def _now() -> float:
    """Current unix time (isolated so tests can patch it if needed)."""
    import time

    return time.time()


def _certifi_line() -> str:
    """Describe the CA bundle `requests` will use."""
    try:
        import certifi

        path = certifi.where()
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                count = handle.read().count("BEGIN CERTIFICATE")
        except Exception:
            count = -1
        size = os.path.getsize(path) if os.path.exists(path) else -1
        return f"certifi {certifi.__version__} -> {path} ({count} roots, {size} bytes)"
    except Exception as exc:
        return f"(could not load certifi: {exc})"


def _certifi_age_months() -> float | None:
    """Age of the installed certifi bundle in months, from its date-based version.

    certifi versions are release dates (``2020.04.05.1``), so the age of the CA list
    can be read without any network access.  Returns ``None`` when the version is
    not parseable.
    """
    try:
        import re

        import certifi

        match = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", certifi.__version__)
        if not match:
            return None
        released = datetime.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return (datetime.date.today() - released).days / 30.44
    except Exception:
        return None


def _log_level(status: str) -> Any:
    """Map a check status onto a QGIS message level."""
    try:
        from qgis.core import Qgis

        if status == FAIL:
            return Qgis.Critical
        if status == WARN:
            return Qgis.Warning
        return Qgis.Info
    except Exception:
        return 0


def build_report_text(extra_url: str = "", qt_probe: Callable[[str, int], QtProbeResult] | None = None, log: Callable[[str, Any], None] | None = None, on_check: Callable[[Check], None] | None = None) -> str:
    """Convenience wrapper: run the diagnostics and return the report text."""
    runner = DiagnosticsRunner(extra_url=extra_url, qt_probe=qt_probe, log=log, on_check=on_check)
    return runner.run().text()


__all__ = [
    "FAIL",
    "INFO",
    "PASS",
    "REPORT_VERSION",
    "SKIP",
    "WARN",
    "Check",
    "DiagnosticsReport",
    "DiagnosticsRunner",
    "QtProbeResult",
    "build_report_text",
]
