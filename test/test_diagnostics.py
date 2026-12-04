"""Unit tests for the Data Exchange diagnostics tool and the two upload-path bugs.

Two subjects live in this file because they were diagnosed together and share the
same QGIS-stubbing harness:

1. ``src/classes/diagnostics.py`` -- the report generator behind
   *Tools -> Diagnose Connection to Data Exchange*: the version header, every
   probe's PASS/FAIL/WARN decision, and the plain-text rendering a support
   engineer reads.
2. The two upload bugs that tool exists to catch:
   * **Bug A** -- a failed file used to be filed as "cancelled" and the queue
     emitted ``complete_signal`` anyway, so the dialog finalized (and the server
     ingested) a project with missing files.  The queue must report failure and
     the dialog must not finalize.
   * **Bug B** -- finalize only *starts* a server-side copy job; the dialog used to
     declare "Upload Timed-Out after 300 seconnds (5min)" at the 5-minute mark even
     though every file had already uploaded successfully.

These tests run WITHOUT QGIS: the whole ``qgis`` import chain is stubbed in
``sys.modules`` before any source import.  Unlike the minimal stub set in
``test_graphql_api.py``, dummy *classes* are minted per module attribute (so
``class PartialFile(QFile)`` and ``class ProjectUploadDialog(QDialog, Ui_Dialog)``
are subclassable) and ``pyqtSignal``/``pyqtSlot`` are real enough to connect to
and emit.

Notes on running:
- ``python3 test/test_diagnostics.py``                     -- standalone
- ``python3 -m unittest discover -s test -t test -p test_diagnostics.py -v``
- Running through the ``test`` *package* executes ``test/__init__.py``, which does
  a hard ``import qgis``, so those invocations need a real QGIS installation.
"""

from contextlib import ExitStack
import datetime
import os
import socket
import ssl
import sys
import tempfile
import types
import unittest
from unittest import mock

import requests

# Make `import src...` resolve when this file is executed directly
# (``python3 test/test_diagnostics.py``):
_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TEST_DIR)

# The trust-store merge writes a CA bundle somewhere; send it to a throwaway
# directory so a test run neither touches nor depends on the real user cache.
os.environ.setdefault("RS_CA_BUNDLE_DIR", os.path.join(tempfile.gettempdir(), "qrave-diagnostics-test-ca"))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


# ---------------------------------------------------------------------------
# QGIS stubs -- installed in sys.modules BEFORE any source import.
# ---------------------------------------------------------------------------


class _Dummy:
    """Generic stand-in for any QGIS / PyQt object.

    Attribute access, calls, indexing and iteration all succeed and return further
    dummies.  ``__mro_entries__`` also lets a dummy stand in as a *base class*
    (``class PartialFile(QFile)``), which the uploader needs.
    """

    def __init__(self, *args, **kwargs):
        pass

    def __or__(self, other):
        """Qt enum flags support ``|`` (e.g. ``QgsTask.CanCancel | QgsTask.Silent``)."""
        return self

    def __ror__(self, other):
        return self

    def __call__(self, *args, **kwargs):
        return _Dummy()

    def __getattr__(self, name):
        return _Dummy()

    def __getitem__(self, key):
        return _Dummy()

    def __iter__(self):
        return iter(())

    def __bool__(self):
        return False

    def __mro_entries__(self, bases):
        return (object,)


class _DummyMeta(type):
    """Metaclass so dummy *classes* also resolve attribute access to dummies."""

    def __getattr__(cls, name):
        return _Dummy()


class _DummyModule(types.ModuleType):
    """Module stub that mints (and caches) a dummy class per attribute name."""

    def __getattr__(self, name):
        if name.startswith("__"):
            return _Dummy()
        cls = _DummyMeta(name, (_Dummy,), {})
        setattr(self, name, cls)
        return cls


class _BoundSignal:
    """A ``pyqtSignal`` instance bound to one object: records callbacks."""

    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def disconnect(self, callback=None):
        self.callbacks = []

    def emit(self, *args):
        for callback in list(self.callbacks):
            callback(*args)


class _Signal:
    """Descriptor stand-in for ``pyqtSignal`` (per-instance callback lists)."""

    def __init__(self, *types_):
        self.name = None

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        return obj.__dict__.setdefault("_signals", {}).setdefault(self.name, _BoundSignal())


def _pyqt_signal(*args, **kwargs):
    return _Signal()


def _pyqt_slot(*args, **kwargs):
    """``pyqtSlot`` used as a decorator must return the function unchanged."""

    def decorator(fn):
        return fn

    return decorator


_QGIS_MODULE_NAMES = [
    "qgis",
    "qgis.core",
    "qgis.PyQt",
    "qgis.PyQt.QtCore",
    "qgis.PyQt.QtGui",
    "qgis.PyQt.QtWidgets",
    "qgis.PyQt.QtNetwork",
]


def _install_qgis_stubs():
    """Register dummy ``qgis`` modules in ``sys.modules``."""
    qgis = _DummyModule("qgis")
    core = _DummyModule("qgis.core")
    pyqt = _DummyModule("qgis.PyQt")
    qtcore = _DummyModule("qgis.PyQt.QtCore")
    qtgui = _DummyModule("qgis.PyQt.QtGui")
    qtwidgets = _DummyModule("qgis.PyQt.QtWidgets")
    qtnetwork = _DummyModule("qgis.PyQt.QtNetwork")
    qgis.core = core
    qgis.PyQt = pyqt
    pyqt.QtCore = qtcore
    pyqt.QtGui = qtgui
    pyqt.QtWidgets = qtwidgets
    pyqt.QtNetwork = qtnetwork
    # None of the qgis.PyQt namespaces reached through ``sys.modules`` above are
    # resolved by _DummyModule.__getattr__ for the *submodule* attributes, so wire
    # them by hand.

    class QObject(_Dummy, metaclass=_DummyMeta):
        """Stand-in base class (``class UploadQueue(QObject)``)."""

    class QgsTask(_Dummy, metaclass=_DummyMeta):
        """Stand-in base class for the QgsTask subclasses in the uploader."""

    core.QObject = QObject
    core.QgsTask = QgsTask
    core.Qgis = _Dummy()
    core.QgsMessageLog = _Dummy()
    qtcore.QObject = QObject
    qtcore.pyqtSignal = _pyqt_signal
    qtcore.pyqtSlot = _pyqt_slot
    qtcore.QT_VERSION_STR = "5.15.11"
    qtcore.PYQT_VERSION_STR = "5.15.10"

    for name, module in [
        ("qgis", qgis),
        ("qgis.core", core),
        ("qgis.PyQt", pyqt),
        ("qgis.PyQt.QtCore", qtcore),
        ("qgis.PyQt.QtGui", qtgui),
        ("qgis.PyQt.QtWidgets", qtwidgets),
        ("qgis.PyQt.QtNetwork", qtnetwork),
    ]:
        sys.modules[name] = module


_saved_qgis_modules = {name: sys.modules.get(name) for name in _QGIS_MODULE_NAMES}
_install_qgis_stubs()


def _restore_qgis_modules():
    for name, module in _saved_qgis_modules.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


unittest.addModuleCleanup(_restore_qgis_modules)

import src.project_upload_dialog as pud  # noqa: I001
from src.classes.data_exchange.uploader import NET_OP_CANCELED_ERROR, UploadQueue
from src.classes.diagnostics import (
    FAIL,
    INFO,
    PASS,
    REPORT_VERSION,
    SKIP,
    WARN,
    Check,
    DiagnosticsReport,
    DiagnosticsRunner,
    QtProbeResult,
    _plugin_version,
)
import src.classes.diagnostics as diagnostics_module
from src.classes.GraphQLAPI import GraphQLAPI
from src.project_upload_dialog import (
    SERVER_JOB_POLL_MS,
    SERVER_JOB_SOFT_WARN_S,
    SERVER_JOB_TIMEOUT_S,
    ProjectUploadDialog,
    ProjectUploadDialogStateFlow,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeTask:
    """Stand-in for an upload task (and the uploader's ``UploadMultiPartFileTask``)."""

    def __init__(self, rel_path="a.json", error=None, total_size=1024):
        self.rel_path = rel_path
        self.error = error
        self.total_size = total_size
        self.uploaded_size = 0


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code=200, text="", json_body=None, headers=None):
        self.status_code = status_code
        self.text = text
        self._json = json_body
        self.headers = headers or {}
        self.elapsed = datetime.timedelta(milliseconds=12)

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


def _make_runner(**kwargs):
    """Build a runner with every probe's network access under the caller's control."""
    return DiagnosticsRunner(**kwargs)


def _run_full(**kwargs):
    """Run a complete diagnostics run with every socket under the caller's control.

    The tests that care about a whole report (the trust check's position, the
    diagnosis block) need a run that neither hangs nor depends on the network.
    """
    response = FakeResponse(200, '{"data":{"__typename":"Query"}}', {"data": {"__typename": "Query"}})
    infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))]
    with ExitStack() as stack:
        stack.enter_context(mock.patch("src.classes.diagnostics.requests.request", return_value=response))
        stack.enter_context(mock.patch("src.classes.diagnostics.socket.getaddrinfo", return_value=infos))
        _patch_tls(stack)
        return _make_runner(**kwargs).run()


def _trust(**kwargs):
    """Build a TrustStatus, so tests do not depend on this machine's real trust store.

    ``trust.install()`` caches its result in a module global, which makes the real
    status both process-wide and machine-specific -- exactly what a test must not
    assert against.
    """
    from src.classes.trust import TrustStatus

    return TrustStatus(**kwargs)


def _log_text(dialog) -> str:
    """Flatten every ``upload_log`` call made on a dialog into one searchable string."""
    parts = []
    for call in dialog.upload_log.call_args_list:
        parts.extend(str(arg) for arg in call.args)
        parts.extend(str(v) for v in call.kwargs.values())
    return "\n".join(parts)


def _make_bare_dialog(failed_tasks=None, completed_tasks=None):
    """Build a ProjectUploadDialog without running Qt's __init__ or building widgets.

    Only the attributes the upload-completion handlers touch are populated; the
    real ``upload_log``/``recalc_state`` (which need widgets) are replaced by
    mocks.  ``dataExchangeAPI`` is a strict mock so any unexpected finalize call
    fails the test loudly.
    """
    dialog = object.__new__(ProjectUploadDialog)
    dialog.first_upload_check = None
    dialog.last_upload_check = None
    dialog.new_project_id = "f0f0f0f0-0000-0000-0000-000000000000"
    dialog._server_job_warned = False
    dialog.error = None
    dialog.flow_state = None
    dialog.upload_log_path = os.path.join(_TEST_DIR, "does-not-exist.log")
    dialog.upload_digest = types.SimpleNamespace(token="digest-token")
    dialog.queue = types.SimpleNamespace(failed_tasks=list(failed_tasks or []), completed_tasks=list(completed_tasks or []))
    dialog.dataExchangeAPI = mock.MagicMock()
    dialog.upload_log = mock.MagicMock()
    dialog.recalc_state = mock.MagicMock()
    dialog.progressBar = _Dummy()
    dialog.progressSubLabel = _Dummy()
    return dialog


# ---------------------------------------------------------------------------
# Report + version header
# ---------------------------------------------------------------------------


class TestPluginVersion(unittest.TestCase):
    """The header must name the plugin version -- support's first question."""

    def test_reads_version_from_plugin_root(self):
        expected = None
        with open(os.path.join(_REPO_ROOT, "__version__.py"), encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("__version__"):
                    expected = line.split("=", 1)[1].strip().strip("\"'")
        self.assertIsNotNone(expected, "__version__.py must define __version__")
        self.assertEqual(_plugin_version(), expected)

    def test_never_returns_unknown_for_this_checkout(self):
        # The relative-import depth depends on how QGIS packaged the plugin, which
        # is exactly why the version is read from the file instead.
        self.assertNotEqual(_plugin_version(), "unknown")


class TestReportText(unittest.TestCase):
    """The rendered report is the product: it must be complete and pasteable."""

    def _report(self):
        report = DiagnosticsReport(started=datetime.datetime(2026, 1, 2, 3, 4, 5))
        report.environment = [("QGIS version", "3.34.1"), ("Plugin version", "Riverscapes Viewer 2.0.7")]
        report.checks = [
            Check("Versions and environment", INFO, "QGIS 3.34.1 | plugin 2.0.7", duration_ms=1),
            Check("GraphQL API reachable", PASS, "HTTP 200", duration_ms=70),
            Check("TLS: api.data.riverscapes.net", FAIL, "certificate verify failed", evidence=["issuer = Acme Proxy CA"], advice="Install the root CA or tell us about the proxy."),
        ]
        report.finished = datetime.datetime(2026, 1, 2, 3, 4, 10)
        return report

    def test_contains_every_section(self):
        text = self._report().text()
        for marker in ("Riverscapes Viewer - Data Exchange Connectivity Report", "Generated :", f"Format    : {REPORT_VERSION}", "ENVIRONMENT", "SUMMARY", "DETAIL", "WHAT IT LIKELY MEANS"):
            self.assertIn(marker, text)

    def test_environment_pairs_are_rendered(self):
        text = self._report().text()
        self.assertIn("QGIS version", text)
        self.assertIn("3.34.1", text)

    def test_advice_only_for_problems(self):
        text = self._report().text()
        self.assertIn("Install the root CA", text)
        # The PASS check has no advice, so its name must not appear in the advice section.
        advice = text.split("WHAT IT LIKELY MEANS")[1]
        self.assertNotIn("GraphQL API reachable", advice)

    def test_counts_and_headline(self):
        report = self._report()
        self.assertEqual(report.counts()[FAIL], 1)
        self.assertEqual(report.counts()[PASS], 1)
        self.assertIn("1 check(s) FAILED", report.headline())

    def test_headline_when_only_warnings(self):
        report = DiagnosticsReport()
        report.checks = [Check("OAuth poll route", WARN, "no cache headers")]
        self.assertIn("No hard failures", report.headline())

    def test_headline_when_all_pass(self):
        report = DiagnosticsReport()
        report.checks = [Check("DNS", PASS, "ok"), Check("TLS", PASS, "ok")]
        self.assertEqual(report.headline(), "All 2 connection check(s) passed.")

    def test_empty_report_still_renders(self):
        self.assertIn("SUMMARY", DiagnosticsReport().text())


# ---------------------------------------------------------------------------
# Individual probes
# ---------------------------------------------------------------------------


class TestGraphqlProbe(unittest.TestCase):
    """`{__typename}` proves DNS+TCP+TLS+proxy+WAF all allow this machine."""

    def test_pass_on_typename_query(self):
        response = FakeResponse(200, '{"data":{"__typename":"Query"}}', {"data": {"__typename": "Query"}})
        with mock.patch("src.classes.diagnostics.requests.request", return_value=response) as request:
            check = _make_runner().graphql_check()
        self.assertEqual(check.status, PASS)
        self.assertEqual(request.call_args[0][0], "POST")

    def test_fail_when_unreachable(self):
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=requests.ConnectionError("boom")):
            check = _make_runner().graphql_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("ConnectionError", check.detail)
        self.assertIn("proxy", check.advice)

    def test_fail_on_waf_status(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(403, "Forbidden")):
            check = _make_runner().graphql_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("403", check.detail)

    def test_fail_on_unexpected_payload(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(200, '{"data":{}}', {"data": {}})):
            check = _make_runner().graphql_check()
        self.assertEqual(check.status, FAIL)


class TestOauthCallbackProbe(unittest.TestCase):
    """A 403 'Missing Authentication Token' means an egress filter ate the route."""

    def test_pass_on_400_missing_code(self):
        body = '{"error":"invalid_request","error_description":"Missing authorization code"}'
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(400, body)):
            check = _make_runner().oauth_callback_check()
        self.assertEqual(check.status, PASS)

    def test_fail_on_api_gateway_403(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(403, '{"message":"Missing Authentication Token"}')):
            check = _make_runner().oauth_callback_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("not visible from this network", check.detail)

    def test_fail_when_unreachable(self):
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=requests.Timeout("slow")):
            check = _make_runner().oauth_callback_check()
        self.assertEqual(check.status, FAIL)


class TestOauthPollProbe(unittest.TestCase):
    """The plugin polls one identical URL every 2s: a cached 404 breaks login."""

    NOT_FOUND = '{"error":"not_found"}'

    def test_warn_when_404_is_cacheable(self):
        responses = [FakeResponse(404, self.NOT_FOUND, {"error": "not_found"}, {"via": "1.1 abc.cloudfront.net (CloudFront)", "x-cache": "Error from cloudfront"}) for _ in range(2)]
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=responses):
            check = _make_runner().oauth_poll_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("no Cache-Control/no-store header", check.detail)
        self.assertIn("NOT a detected failure", check.detail)
        self.assertIn("x-cache", check.detail)
        self.assertIn("Cache-Control: no-store", check.advice)

    def test_pass_when_404_is_explicitly_uncacheable(self):
        responses = [FakeResponse(404, self.NOT_FOUND, {"error": "not_found"}, {"cache-control": "no-store"}) for _ in range(2)]
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=responses):
            check = _make_runner().oauth_poll_check()
        self.assertEqual(check.status, PASS)

    def test_warn_when_two_identical_requests_differ(self):
        responses = [
            FakeResponse(404, self.NOT_FOUND, {"error": "not_found"}, {}),
            FakeResponse(200, '{"code":"abc"}', {"code": "abc"}, {}),
        ]
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=responses):
            check = _make_runner().oauth_poll_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("DIFFERENT", check.detail)

    def test_fail_on_403(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(403, '{"message":"Missing Authentication Token"}')):
            check = _make_runner().oauth_poll_check()
        self.assertEqual(check.status, FAIL)


class TestAuth0Probes(unittest.TestCase):
    """A server-side redirect_uri mismatch is nobody's network problem."""

    def test_authorize_pass_on_redirect(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(302, "")):
            check = _make_runner().auth0_authorize_check()
        self.assertEqual(check.status, PASS)

    def test_authorize_fail_on_callback_url_mismatch(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(403, "<h1>Callback URL mismatch</h1>")):
            check = _make_runner().auth0_authorize_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("Auth0 application", check.advice)

    def test_token_endpoint_pass_on_json_error(self):
        body = '{"error":"invalid_grant","error_description":"Invalid authorization code"}'
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(403, body)):
            check = _make_runner().token_endpoint_check()
        self.assertEqual(check.status, PASS)

    def test_token_endpoint_warn_on_html(self):
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(502, "<html>Proxy error</html>")):
            check = _make_runner().token_endpoint_check()
        self.assertEqual(check.status, WARN)

    def test_token_endpoint_fail_when_unreachable(self):
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=requests.exceptions.SSLError("certificate verify failed")):
            check = _make_runner().token_endpoint_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("browser login works", check.advice)


class TestAuthenticatedProbe(unittest.TestCase):
    """Separates 'network is fine but the token is rejected' from 'nothing works'."""

    def setUp(self):
        self._token = getattr(GraphQLAPI, "_shared_access_token", None)
        self._expires = getattr(GraphQLAPI, "_shared_token_expires", None)
        GraphQLAPI._shared_access_token = None
        GraphQLAPI._shared_token_expires = None

    def tearDown(self):
        GraphQLAPI._shared_access_token = self._token
        GraphQLAPI._shared_token_expires = self._expires

    def test_skip_without_a_token(self):
        check = _make_runner().authenticated_check()
        self.assertEqual(check.status, SKIP)

    def test_pass_with_a_valid_token(self):
        GraphQLAPI._shared_access_token = "header.payload.signature"
        body = '{"data":{"profile":{"id":7,"name":"BLM User"}}}'
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(200, body, {"data": {"profile": {"id": 7, "name": "BLM User"}}})) as request:
            check = _make_runner().authenticated_check()
        self.assertEqual(check.status, PASS)
        self.assertIn("BLM User", check.detail)
        self.assertEqual(request.call_args.kwargs["headers"]["authorization"], "Bearer header.payload.signature")

    def test_fail_on_graphql_auth_error(self):
        GraphQLAPI._shared_access_token = "expired.token.here"
        body = '{"errors":[{"message":"Not authenticated"}]}'
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(200, body, {"errors": [{"message": "Not authenticated"}]})):
            check = _make_runner().authenticated_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("Not authenticated", check.detail)

    def test_token_is_masked_in_the_report(self):
        GraphQLAPI._shared_access_token = "supersecretpayloadvalue"
        with mock.patch("src.classes.diagnostics.requests.request", return_value=FakeResponse(401, "nope")):
            check = _make_runner().authenticated_check()
        self.assertNotIn("supersecretpayloadvalue", "\n".join(check.evidence))

    def test_fail_when_unreachable(self):
        GraphQLAPI._shared_access_token = "tok"
        with mock.patch("src.classes.diagnostics.requests.request", side_effect=requests.ConnectionError("reset")):
            check = _make_runner().authenticated_check()
        self.assertEqual(check.status, FAIL)


class TestQtStackProbe(unittest.TestCase):
    """The decisive check: Qt honours the QGIS proxy, `requests` does not."""

    def test_skip_without_a_probe(self):
        self.assertEqual(_make_runner().qt_stack_check("https://example.test/").status, SKIP)

    def test_skip_when_the_probe_is_unavailable(self):
        self.assertEqual(_make_runner(qt_probe=lambda url, ms: None).qt_stack_check("https://example.test/").status, SKIP)

    def test_404_is_a_pass_because_the_exchange_completed(self):
        """Regression: Qt reports 4xx through errorString(), which is NOT a failure.

        The poll URL the tool probes always answers 404, and Qt sets both a status of
        404 and an errorString of "server replied: Not Found".  Reading the latter as
        a transport failure marked a perfectly working network as FAIL.
        """
        error = "Error transferring https://api.test/auth/poll/x - server replied: Not Found"
        runner = _make_runner(qt_probe=lambda url, ms: QtProbeResult(status=404, error=error, body='{"error":"not_found"}', elapsed_ms=25))
        check = runner.qt_stack_check("https://api.test/auth/poll/x")
        self.assertEqual(check.status, PASS)
        self.assertIn("404", check.detail)
        self.assertIn(error, "\n".join(check.evidence))
        self.assertEqual(check.advice, "")

    def test_pass_when_qt_succeeds(self):
        runner = _make_runner(qt_probe=lambda url, ms: QtProbeResult(status=200, error="", body="ok", elapsed_ms=25))
        check = runner.qt_stack_check("https://api.test/health")
        self.assertEqual(check.status, PASS)
        self.assertIn("200", check.detail)

    def test_fail_when_qt_also_fails(self):
        runner = _make_runner(qt_probe=lambda url, ms: QtProbeResult(status=None, error="Host not found"))
        check = runner.qt_stack_check("https://api.test/auth/poll/x")
        self.assertEqual(check.status, FAIL)
        self.assertIn("Host not found", check.detail)
        self.assertIn("proxy settings", check.advice)


# The exact structure CPython returns: a tuple of RDNs, each a tuple of pairs.
AMAZON_CERT = {
    "subject": ((("commonName", "*.riverscapes.net"),),),
    "issuer": ((("countryName", "US"),), (("organizationName", "Amazon"),), (("commonName", "Amazon RSA 2048 S25"),)),
    "notBefore": "Jan  1 00:00:00 2026 GMT",
    "notAfter": "Jan  1 00:00:00 2027 GMT",
    "subjectAltName": (("DNS", "*.riverscapes.net"),),
}


def _tls_mocks(cert):
    """Context/connection mocks that complete a TLS handshake with ``cert``."""
    fake_tls = mock.MagicMock()
    fake_tls.version.return_value = "TLSv1.3"
    fake_tls.cipher.return_value = ("TLS_AES_128_GCM_SHA256", "TLSv1.3", 128)
    fake_tls.getpeercert.return_value = cert
    fake_tls.__enter__ = mock.MagicMock(return_value=fake_tls)
    fake_tls.__exit__ = mock.MagicMock(return_value=False)
    context = mock.MagicMock()
    context.wrap_socket.return_value = fake_tls
    connection = mock.MagicMock()
    connection.__enter__ = mock.MagicMock(return_value=connection)
    connection.__exit__ = mock.MagicMock(return_value=False)
    return context, connection


def _patch_tls(stack, cert=None):
    """Stop the TLS probes touching the network, inside an ``ExitStack``.

    The orchestration tests patch ``getaddrinfo`` to answer with a synthetic
    address, so without this the probes' ``connect()`` hangs for the full timeout on
    every host.
    """
    context, connection = _tls_mocks(AMAZON_CERT if cert is None else cert)
    stack.enter_context(mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context))
    stack.enter_context(mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection))
    return context, connection


class TestDnsAndTlsProbes(unittest.TestCase):
    """DNS/TLS probes must survive the real ``ssl`` certificate structure."""

    def test_dns_fail_on_resolution_error(self):
        with mock.patch("src.classes.diagnostics.socket.getaddrinfo", side_effect=socket.gaierror("nodename nor servname provided")):
            check = _make_runner().dns_check("api.data.riverscapes.net")
        self.assertEqual(check.status, FAIL)
        self.assertIn("Could not resolve", check.detail)

    def test_dns_pass_lists_addresses(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))]
        with mock.patch("src.classes.diagnostics.socket.getaddrinfo", return_value=infos):
            check = _make_runner().dns_check("api.test")
        self.assertEqual(check.status, PASS)
        self.assertIn("1.2.3.4", check.detail)

    def _patch_tls(self, cert):
        """Patch the TLS handshake to return ``cert`` from ``getpeercert()``."""
        return _tls_mocks(cert)

    def test_tls_pass_on_public_issuer(self):
        context, connection = self._patch_tls(AMAZON_CERT)
        with mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context), mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection):
            check = _make_runner().tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, PASS)
        self.assertIn("Amazon", check.detail)

    def test_tls_warn_on_enterprise_issuer(self):
        cert = dict(AMAZON_CERT)
        cert["issuer"] = ((("organizationName", "Zscaler Inc."),), (("commonName", "Zscaler Intermediate Root CA"),))
        context, connection = self._patch_tls(cert)
        with mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context), mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection):
            check = _make_runner().tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, WARN)
        self.assertIn("Zscaler", check.detail)
        self.assertIn("certifi", check.advice)

    def test_tls_fail_on_verification_error(self):
        context = mock.MagicMock()
        context.wrap_socket.return_value.__enter__.side_effect = ssl.SSLCertVerificationError("certificate verify failed: unable to get local issuer certificate")
        connection = mock.MagicMock()
        connection.__enter__ = mock.MagicMock(return_value=connection)
        connection.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context), mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection):
            check = _make_runner().tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, FAIL)
        # The advice must name the cause, not just restate the exception.
        self.assertIn("certificate verification failed", check.advice)
        self.assertIn("trust store", check.advice)


class TestTlsCheckTestsTheListRequestsUses(unittest.TestCase):
    """A bare ``create_default_context()`` is NOT "the operating system trust store".

    Measured on macOS: under QGIS 3.42's own Python 3.9 it adds 0 roots to certifi's
    138, because macOS keeps its roots in the Keychain rather than in OpenSSL's default
    paths -- the same call under Homebrew's Python 3.11 adds 75. A TLS check that used
    it unconditionally would report "verification failed even with the operating system
    trust store" for hosts the plugin can actually reach, sending the reader after the
    wrong problem, and would never notice a merge that failed to include the CA.
    """

    def test_the_merged_bundle_is_what_the_handshake_verifies_with(self):
        sentinel = mock.MagicMock()
        with (
            mock.patch("src.classes.trust.merged_cafile", return_value="/tmp/rs-ca.pem"),
            mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=sentinel) as make,
        ):
            context, described = diagnostics_module._requests_context()
        self.assertIs(context, sentinel)
        make.assert_called_once_with(cafile="/tmp/rs-ca.pem")
        self.assertIn("/tmp/rs-ca.pem", described)

    def test_without_a_merge_it_verifies_with_certifi(self):
        # requests ignores the OS store; with no merge its list IS certifi, so the
        # hand-shake has to use certifi rather than a context that reads another store.
        with mock.patch("src.classes.trust.merged_cafile", return_value=""), mock.patch("src.classes.diagnostics.ssl.create_default_context") as make:
            _context, described = diagnostics_module._requests_context()
        self.assertIn("certifi", described)
        self.assertEqual(make.call_args.kwargs.get("cafile"), __import__("certifi").where())

    def test_an_unreadable_override_is_not_reported_as_a_certifi_fallback(self):
        """requests does not fall back from a broken override -- it raises.

        Saying "requests falls back to certifi" next to five FAILing API checks would
        contradict the report's own evidence and hide a one-line configuration fix.
        """
        broken = _trust(
            source="preset",
            bundle_path="/tmp/not-there.pem",
            preset=True,
            preset_var="REQUESTS_CA_BUNDLE",
            preset_error="there is no such file",
        )
        with (
            mock.patch("src.classes.trust.merged_cafile", return_value="/tmp/not-there.pem"),
            mock.patch("src.classes.trust.status", return_value=broken),
            mock.patch("src.classes.diagnostics.ssl.create_default_context") as make,
        ):
            _context, described = diagnostics_module._requests_context()
        self.assertIn("NOT the list requests will use", described)
        self.assertIn("REQUESTS_CA_BUNDLE", described)
        self.assertNotEqual(make.call_args.kwargs.get("cafile"), "/tmp/not-there.pem")

    def test_a_valid_override_is_not_described_as_a_merged_bundle(self):
        """An env-supplied file was never merged by the plugin; say what it is."""
        preset = _trust(
            source="preset",
            bundle_path="/etc/cacert.pem",
            preset=True,
            preset_var="REQUESTS_CA_BUNDLE",
        )
        with (
            mock.patch("src.classes.trust.merged_cafile", return_value="/etc/cacert.pem"),
            mock.patch("src.classes.trust.status", return_value=preset),
            mock.patch("src.classes.diagnostics.ssl.create_default_context"),
        ):
            _context, described = diagnostics_module._requests_context()
        self.assertIn("REQUESTS_CA_BUNDLE points at", described)
        self.assertNotIn("merged", described)

    def test_a_verification_failure_never_claims_the_os_store_was_tried(self):
        runner = _make_runner()
        failure = ssl.SSLCertVerificationError("certificate verify failed: self-signed certificate in certificate chain")
        runner._handshake = lambda host, context: ({}, "?", "?", failure)
        check = runner.tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, FAIL)
        # Both contexts are named, and neither claim is made about a store that was not read.
        self.assertNotIn("even with the operating system trust store", check.detail)
        self.assertNotIn("even with the operating system trust store", check.advice)
        self.assertIn("keychain", check.advice.lower())

    def test_a_split_between_the_two_lists_is_the_finding(self):
        """The merge should have covered this: requests refuses, plain Python does not."""
        seen = []

        def handshake(host, context):
            seen.append(context)
            if len(seen) == 1:
                return {}, "?", "?", ssl.SSLCertVerificationError("certificate verify failed")
            return {}, "?", "?", None

        runner = _make_runner()
        runner._handshake = handshake
        check = runner.tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, FAIL)
        self.assertEqual(len(seen), 2)
        self.assertIsNot(seen[0], seen[1])
        self.assertIn("accepts it", check.detail)
        self.assertIn("REQUESTS_CA_BUNDLE", check.advice)

    def test_the_evidence_names_the_list_that_verified(self):
        cert = dict(AMAZON_CERT)
        context, connection = _tls_mocks(cert)
        with mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context), mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection):
            check = _make_runner().tls_check("api.data.riverscapes.net")
        self.assertTrue(any(line.startswith("verified with = ") for line in check.evidence), check.evidence)


class TestProxyAwareness(unittest.TestCase):
    """On a protected network the only route out is the proxy; raw sockets do not use it.

    The raw-socket checks connect straight out on purpose (that is what the plugin's TLS
    and upload paths do), so on a proxy-only network they fail while the plugin works.
    Every failure they report has to say so, or support reads it as "the network is down".
    """

    def test_a_failed_direct_check_names_the_proxy(self):
        runner = _make_runner()
        runner._handshake = lambda host, context: ({}, "?", "?", OSError("Connection refused"))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example:8080"}):
            check = runner.tls_check("api.data.riverscapes.net")
        self.assertEqual(check.status, FAIL)
        self.assertIn("proxy is configured", check.advice)
        self.assertIn("HTTPS_PROXY=http://proxy.corp.example:8080", check.advice)
        self.assertIn("through the configured proxy", check.advice)

    def test_a_qgis_configured_proxy_counts_too(self):
        # QGIS's own proxy settings are how most corporate Windows installs are set up.
        runner = _make_runner()
        runner._qgis_proxy_lines = lambda: ["proxyEnabled = True", "proxyType = 1", "proxyHost = proxy.corp.example", "proxyPort = 8080"]
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "", "https_proxy": "", "HTTP_PROXY": "", "http_proxy": ""}):
            self.assertEqual(runner._proxy_in_effect(), "QGIS proxy settings (proxy.corp.example:8080)")
            self.assertIn("proxy is configured", runner._direct_probe_note())

    def test_no_proxy_means_no_caveat(self):
        runner = _make_runner()
        runner._qgis_proxy_lines = lambda: ["proxyEnabled = False"]
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "", "https_proxy": "", "HTTP_PROXY": "", "http_proxy": ""}):
            self.assertEqual(runner._proxy_in_effect(), "")
            self.assertEqual(runner._direct_probe_note(), "")

    def test_a_407_is_named_on_every_affected_check(self):
        """An authenticated proxy answers 407 to everything, so name it everywhere."""
        runner = _make_runner()
        response = mock.MagicMock(status_code=407, text="Proxy Authentication Required", elapsed=mock.MagicMock(total_seconds=lambda: 0.1))
        with mock.patch("src.classes.diagnostics.requests.request", return_value=response):
            # Through _guard, exactly as run() runs every probe.
            first = runner._guard("GraphQL API reachable", runner.graphql_check)
            second = runner._guard("Something else entirely", lambda: Check("Something else entirely", FAIL, "boom"))
        self.assertEqual(runner._proxy_auth_body, "Proxy Authentication Required")
        for check in (first, second):
            self.assertIn("proxy answered 407", check.advice)
            self.assertIn("HTTPS_PROXY=http://", check.advice)

    def test_a_passing_check_is_not_saddled_with_the_proxy_advice(self):
        runner = _make_runner()
        runner._proxy_auth_body = "Proxy Authentication Required"
        check = runner._guard("Fine", lambda: Check("Fine", PASS, "all good"))
        self.assertEqual(check.advice, "")


class TestQtSystemCaCount(unittest.TestCase):
    """Qt reads the distribution's ca-certificates on Linux, requests reads certifi."""

    def test_reports_the_count(self):
        class FakeQSslSocket:
            @staticmethod
            def systemCaCertificates():
                return [1, 2, 3]

        with mock.patch.dict(sys.modules["qgis.PyQt.QtNetwork"].__dict__, {"QSslSocket": FakeQSslSocket}):
            self.assertEqual(diagnostics_module._qt_system_ca_count(), 3)

    def test_unreadable_is_none_not_an_exception(self):
        class Exploding:
            @staticmethod
            def systemCaCertificates():
                raise RuntimeError("no TLS backend")

        with mock.patch.dict(sys.modules["qgis.PyQt.QtNetwork"].__dict__, {"QSslSocket": Exploding}):
            self.assertIsNone(diagnostics_module._qt_system_ca_count())

    def test_the_count_appears_in_the_qt_check_evidence(self):
        runner = _make_runner(qt_probe=lambda url, ms: QtProbeResult(status=200, error="", body="ok", elapsed_ms=5))
        with mock.patch.object(diagnostics_module, "_qt_system_ca_count", return_value=148):
            check = runner.qt_stack_check("https://api.test/health")
        self.assertTrue(any("148" in line for line in check.evidence), check.evidence)

    def test_the_count_is_reported_even_when_the_probe_is_unavailable(self):
        with mock.patch.object(diagnostics_module, "_qt_system_ca_count", return_value=7):
            check = _make_runner().qt_stack_check("https://api.test/")
        self.assertEqual(check.status, SKIP)
        self.assertTrue(any("7 certificate(s)" in line for line in check.evidence), check.evidence)


class TestCaBundleProbe(unittest.TestCase):
    """A QGIS-bundled CA list can be years old; that is a real failure cause."""

    def test_warn_on_a_stale_bundle(self):
        with (
            mock.patch("src.classes.diagnostics._certifi_age_months", return_value=79.0),
            mock.patch("src.classes.diagnostics.trust_status", return_value=_trust(source="certifi-only", certifi_roots=136)),
            mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""}),
        ):
            check = _make_runner().ca_bundle_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("79 months old", check.detail)
        self.assertIn("REQUESTS_CA_BUNDLE", check.advice)
        # SSL_CERT_FILE is set by QGIS but ignored by requests -- say so.
        self.assertIn("SSL_CERT_FILE", check.advice)

    def test_pass_on_a_current_bundle(self):
        with (
            mock.patch("src.classes.diagnostics._certifi_age_months", return_value=3.0),
            mock.patch("src.classes.diagnostics.trust_status", return_value=_trust(source="certifi-only", certifi_roots=136)),
            mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""}),
        ):
            check = _make_runner().ca_bundle_check()
        self.assertEqual(check.status, PASS)

    def test_an_override_means_the_bundled_list_is_not_used(self):
        with (
            mock.patch("src.classes.diagnostics._certifi_age_months", return_value=79.0),
            mock.patch("src.classes.diagnostics.trust_status", return_value=_trust(source="preset", bundle_path="/etc/cacert.pem", preset=True)),
            mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "/etc/cacert.pem"}),
        ):
            check = _make_runner().ca_bundle_check()
        self.assertEqual(check.status, PASS)
        self.assertIn("/etc/cacert.pem", check.detail)

    def test_an_unreadable_bundle_is_not_shown_as_a_root_count(self):
        """A "-1 roots, -1 bytes" line left the reader to guess whether that mattered."""
        with mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "/tmp/not-there.pem"}):
            line = diagnostics_module._certifi_line()
        self.assertIn("UNREADABLE", line)
        self.assertIn("/tmp/not-there.pem", line)
        self.assertNotIn("-1 roots", line)

    def test_unknown_age_is_a_skip_not_a_false_alarm(self):
        with mock.patch("src.classes.diagnostics._certifi_age_months", return_value=None):
            self.assertEqual(_make_runner().ca_bundle_check().status, SKIP)

    def test_a_merged_bundle_compensates_for_a_stale_certifi(self):
        # The plugin's own merge is certifi PLUS the OS store, so a stale certifi is
        # still worth reporting -- it must not be mistaken for an IT override that
        # makes the bundled list irrelevant.  But it is no longer a warning: the merge
        # is the fix for exactly this problem, and a WARN on a configuration that
        # already compensates sends the reader after a solved problem.
        with (
            mock.patch("src.classes.diagnostics._certifi_age_months", return_value=79.0),
            mock.patch(
                "src.classes.diagnostics.trust_status",
                return_value=_trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=136, os_roots_added=4, env_var_set=True),
            ),
            mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "/tmp/rs-ca.pem", "CURL_CA_BUNDLE": ""}),
        ):
            check = _make_runner().ca_bundle_check()
        self.assertEqual(check.status, INFO)
        self.assertIn("79 months old", check.detail)
        self.assertIn("adds 4 current operating-system CA(s)", check.detail)
        self.assertTrue(any("/tmp/rs-ca.pem" in line for line in check.evidence), check.evidence)
        self.assertIn("neither list", check.advice)

    def test_a_stale_certifi_that_is_not_merged_is_still_a_warning(self):
        # QGIS 3.42 ships certifi 2020.04.05.1 (~80 months) on every platform; with no
        # merge to cover for it that is a genuine, documented failure cause.
        with (
            mock.patch("src.classes.diagnostics._certifi_age_months", return_value=80.0),
            mock.patch("src.classes.diagnostics.trust_status", return_value=_trust(source="certifi-only", certifi_roots=138)),
            mock.patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": ""}),
        ):
            check = _make_runner().ca_bundle_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("80 months old", check.detail)

    def test_age_is_read_from_the_date_based_version(self):
        from src.classes.diagnostics import _certifi_age_months

        # certifi versions are release dates, so no network access is needed.
        self.assertIsInstance(_certifi_age_months(), float)


class TestTrustStoreProbe(unittest.TestCase):
    """The check that explains 'the browser works and the plugin does not'."""

    def test_reports_a_merged_bundle(self):
        status = _trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=136, os_roots_added=7, env_var_set=True, added_issuers=["Department of the Interior"])
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertEqual(check.status, PASS)
        self.assertIn("plus 7 from the operating system", check.detail)
        self.assertTrue(any("Department of the Interior" in line for line in check.evidence), check.evidence)

    def test_lists_only_the_first_few_added_issuers(self):
        status = _trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=1, os_roots_added=20, env_var_set=True, added_issuers=[f"CA {n}" for n in range(20)])
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertTrue(any("and 14 more" in line for line in check.evidence), check.evidence)

    def test_an_environment_override_is_respected_not_fought(self):
        status = _trust(source="preset", bundle_path="/etc/cacert.pem", preset=True, certifi_roots=136)
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertEqual(check.status, PASS)
        self.assertIn("already set by the environment", check.detail)

    def test_an_override_that_cannot_be_read_fails_the_check(self):
        """The one cause of this report's failures that the client can fix alone.

        A preset REQUESTS_CA_BUNDLE naming a missing file makes requests raise on every
        call while DNS and the raw TLS checks pass, so blaming the network would send
        the reader -- and their IT department -- after the wrong problem.
        """
        status = _trust(
            source="preset",
            bundle_path="/tmp/not-there.pem",
            preset=True,
            preset_var="REQUESTS_CA_BUNDLE",
            preset_error="there is no such file",
        )
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertEqual(check.status, FAIL)
        self.assertIn("REQUESTS_CA_BUNDLE", check.detail)
        self.assertIn("/tmp/not-there.pem", check.detail)
        self.assertIn("there is no such file", check.detail)
        self.assertIn("Could not find a suitable TLS CA certificate bundle", check.advice)
        self.assertIn("configuration fault, not a", check.advice)
        self.assertIn("remove it", check.advice)

    def test_certifi_only_and_public_issuers_is_merely_informational(self):
        # On a machine with no interception there is simply nothing to merge: that is
        # not a warning, and saying so would train the reader to ignore warnings.
        status = _trust(source="certifi-only", certifi_roots=136)
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertEqual(check.status, INFO)

    def test_certifi_only_plus_an_internal_issuer_is_a_warning(self):
        status = _trust(source="certifi-only", certifi_roots=136)
        runner = _make_runner()
        runner._non_public_issuers["api.data.riverscapes.net"] = "Department of the Interior / co_ssl.doi.net"
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = runner.trust_store_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("non-public CA", check.detail)
        # No OS reader contributed anything, so the report cannot claim the CA is
        # absent -- on macOS the Keychain is the store, not the OpenSSL paths.
        self.assertIn("not in certifi's list", check.advice)
        self.assertIn("REQUESTS_CA_BUNDLE", check.advice)

    def test_certifi_only_with_a_populated_os_store_is_definitive(self):
        # The OS store WAS read and still has nothing: the CA really is absent.
        status = _trust(source="certifi-only", certifi_roots=136, os_sources=["ssl default paths"])
        runner = _make_runner()
        runner._non_public_issuers["api.data.riverscapes.net"] = "Department of the Interior / co_ssl.doi.net"
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = runner.trust_store_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("NEITHER", check.advice)
        self.assertNotIn("REQUESTS_CA_BUNDLE", check.advice)

    def test_the_os_store_reader_is_named_in_the_evidence(self):
        status = _trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=136, os_roots_added=7, env_var_set=True, os_sources=["ssl default paths", "macOS system keychains"])
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertTrue(any("macOS system keychains" in line for line in check.evidence), check.evidence)

    def test_a_failed_merge_is_a_warning_that_quotes_the_error(self):
        status = _trust(source="unavailable", error="PermissionError: [Errno 13] Permission denied")
        with mock.patch("src.classes.diagnostics.trust_status", return_value=status):
            check = _make_runner().trust_store_check()
        self.assertEqual(check.status, WARN)
        self.assertIn("Permission denied", check.detail)

    def test_the_runner_installs_trust_before_any_probe(self):
        """The run must test the configuration the plugin actually uses at runtime."""
        status = _trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=136, os_roots_added=2, env_var_set=True)
        with mock.patch("src.classes.diagnostics.install_trust", return_value=status) as install:
            report = _run_full()
        install.assert_called_once()
        # ...and the trust check then reports THAT status rather than re-reading it.
        check = next(c for c in report.checks if c.name == "Python trust store")
        self.assertEqual(check.status, PASS)
        self.assertIn("plus 2 from the operating system", check.detail)


class TestDiagnosis(unittest.TestCase):
    """The report must draw the conclusion, not just present the evidence.

    A client cannot be expected to read sixteen checks and infer that their network
    is re-signing certificates; the report has to say it once, plainly.
    """

    def _intercepted(self, qt_reached=True, trust=None):
        report = DiagnosticsReport()
        report.diagnosis = ""
        runner = _make_runner()
        runner._non_public_issuers["api.data.riverscapes.net"] = "Department of the Interior / co_ssl.doi.net"
        runner._non_public_issuers["auth.riverscapes.net"] = "Department of the Interior / co_ssl.doi.net"
        runner._ssl_failures.append("POST https://api.data.riverscapes.net/: SSLError: certificate verify failed")
        runner._qt_reached_server = qt_reached
        runner.trust = trust if trust is not None else _trust(source="merged", bundle_path="/tmp/rs-ca.pem", certifi_roots=136, os_roots_added=7, env_var_set=True)
        return report, runner, runner._build_diagnosis()

    def test_the_headline_leads_with_the_conclusion(self):
        """In the dialog this one line is often all anybody reads."""
        report, _runner, text = self._intercepted()
        report.diagnosis = text
        report.checks = [Check("GraphQL API reachable", FAIL, "nope")]
        self.assertIn("TLS interception", report.headline())
        self.assertIn("Department of the Interior", report.headline())

    def test_names_the_interception_and_the_issuer(self):
        _, _, text = self._intercepted()
        self.assertIn("TLS interception", text)
        self.assertIn("Department of the Interior / co_ssl.doi.net", text)
        self.assertIn("api.data.riverscapes.net", text)

    def test_notes_that_qt_got_through_so_the_network_is_open(self):
        _, _, text = self._intercepted(qt_reached=True)
        self.assertIn("QGIS/Qt stack reached the same host", text)

    def test_says_the_merge_did_not_help_when_it_ran(self):
        _, _, text = self._intercepted()
        self.assertIn("merged 7 operating-system CA(s)", text)
        self.assertIn("in neither list", text)

    def test_says_so_when_the_merge_did_not_run(self):
        _, _, text = self._intercepted(trust=_trust(source="certifi-only", certifi_roots=136))
        self.assertIn("merge did not run (certifi-only)", text)

    def test_points_at_both_fixes(self):
        _, _, text = self._intercepted()
        self.assertIn("exempt *.riverscapes.net from TLS inspection", text)
        self.assertIn("install it in the machine's trust store", text)

    def test_is_silent_when_nothing_points_at_interception(self):
        runner = _make_runner()
        runner.trust = _trust(source="merged", bundle_path="/tmp/rs-ca.pem")
        self.assertEqual(runner._build_diagnosis(), "")

    def test_is_silent_when_the_issuer_is_public(self):
        runner = _make_runner()
        runner._ssl_failures.append("POST https://api.data.riverscapes.net/: SSLError: certificate verify failed")
        runner.trust = _trust(source="certifi-only", certifi_roots=136)
        self.assertEqual(runner._build_diagnosis(), "")

    def test_a_broken_override_is_named_as_the_likely_cause(self):
        """No interception involved: a preset that cannot be read breaks the API alone."""
        runner = _make_runner()
        runner.trust = _trust(
            source="preset",
            bundle_path="/tmp/not-there.pem",
            preset=True,
            preset_var="REQUESTS_CA_BUNDLE",
            preset_error="there is no such file",
        )
        text = runner._build_diagnosis()
        self.assertIn("REQUESTS_CA_BUNDLE", text)
        self.assertIn("/tmp/not-there.pem", text)
        self.assertNotIn("TLS interception", text)
        self.assertIn("correct REQUESTS_CA_BUNDLE", text)

    def test_the_broken_override_leads_the_headline(self):
        report = DiagnosticsReport()
        runner = _make_runner()
        runner.trust = _trust(source="preset", preset=True, preset_var="REQUESTS_CA_BUNDLE", bundle_path="/tmp/x.pem", preset_error="there is no such file")
        report.diagnosis = runner._build_diagnosis()
        report.checks = [Check("Python trust store", FAIL, "every request fails")]
        self.assertIn("REQUESTS_CA_BUNDLE", report.headline())

    def test_the_report_renders_it_above_the_environment(self):
        report, _, text = self._intercepted()
        report.diagnosis = text
        report.checks = [Check("GraphQL API reachable", FAIL, "nope")]
        body = report.text()
        self.assertIn("-- LIKELY CAUSE --", body)
        self.assertLess(body.index("LIKELY CAUSE"), body.index("-- ENVIRONMENT"))


class TestS3AndExtraUrlProbes(unittest.TestCase):
    """The file bytes go to S3, not to the API host: that path needs its own check."""

    def test_s3_probe_warns_when_blocked(self):
        with mock.patch("src.classes.diagnostics.socket.create_connection", side_effect=OSError("connection refused")):
            check = _make_runner().s3_egress_check("s3.us-west-2.amazonaws.com")
        self.assertEqual(check.status, WARN)
        self.assertIn("upload", check.advice)

    def test_extra_url_fails_when_unresolvable(self):
        with mock.patch("src.classes.diagnostics.socket.getaddrinfo", side_effect=socket.gaierror("no such host")):
            check = _make_runner().extra_url_check("https://bucket.s3.amazonaws.com/key?X-Amz-Signature=secret")
        self.assertEqual(check.status, FAIL)

    def test_extra_url_omits_the_signed_query_string(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("5.6.7.8", 443))]
        fake_tls = mock.MagicMock()
        fake_tls.version.return_value = "TLSv1.3"
        fake_tls.getpeercert.return_value = {"issuer": ((("organizationName", "Amazon"),), (("commonName", "Amazon RSA 2048 S25"),))}
        fake_tls.__enter__ = mock.MagicMock(return_value=fake_tls)
        fake_tls.__exit__ = mock.MagicMock(return_value=False)
        context = mock.MagicMock()
        context.wrap_socket.return_value = fake_tls
        connection = mock.MagicMock()
        connection.__enter__ = mock.MagicMock(return_value=connection)
        connection.__exit__ = mock.MagicMock(return_value=False)
        with (
            mock.patch("src.classes.diagnostics.socket.getaddrinfo", return_value=infos),
            mock.patch("src.classes.diagnostics.ssl.create_default_context", return_value=context),
            mock.patch("src.classes.diagnostics.socket.create_connection", return_value=connection),
        ):
            check = _make_runner().extra_url_check("https://bucket.s3.amazonaws.com/key?X-Amz-Signature=secret")
        self.assertEqual(check.status, PASS)
        self.assertNotIn("secret", "\n".join(check.evidence))


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


class TestRunnerOrchestration(unittest.TestCase):
    """`run()` must always produce a report -- even when the machine is broken."""

    _run_with_network = staticmethod(_run_full)

    def test_produces_a_complete_report(self):
        seen = []
        report = self._run_with_network(on_check=seen.append)
        self.assertIsNotNone(report.finished)
        self.assertGreater(len(report.checks), 10)
        self.assertEqual(len(seen), len(report.checks))
        self.assertTrue(all(check.status in (PASS, FAIL, WARN, INFO, SKIP) for check in report.checks))
        self.assertIn("Riverscapes Viewer - Data Exchange Connectivity Report", report.text())

    def test_environment_header_is_filled_first(self):
        report = self._run_with_network()
        keys = [key for key, _ in report.environment]
        self.assertIn("Python", keys)
        self.assertIn("CA bundle (requests)", keys)
        # The version header must be the very first thing a reader sees.
        self.assertEqual(report.environment[0][0], "QGIS version")
        self.assertNotIn("unknown", report.environment[1][1])

    def test_every_probe_is_guarded_against_exceptions(self):
        """A probe that raises must not take the whole run down with it.

        The report is produced on a machine that is, by definition, misbehaving.
        """
        response = FakeResponse(200, '{"data":{"__typename":"Query"}}', {"data": {"__typename": "Query"}})
        runner = DiagnosticsRunner()

        def boom():
            raise RuntimeError("probe exploded")

        runner.graphql_check = boom
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))]
        with ExitStack() as stack:
            stack.enter_context(mock.patch("src.classes.diagnostics.requests.request", return_value=response))
            stack.enter_context(mock.patch("src.classes.diagnostics.socket.getaddrinfo", return_value=infos))
            _patch_tls(stack)
            report = runner.run()
        failed = [check for check in report.checks if check.name == "GraphQL API reachable"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].status, FAIL)
        self.assertIn("probe exploded", failed[0].detail)

    def test_cancellation_skips_the_remaining_probes(self):
        report = self._run_with_network(cancel_check=lambda: True)
        self.assertTrue(all(check.status == SKIP for check in report.checks))
        self.assertIn("Skipped (cancelled)", report.checks[0].detail)

    def test_extra_url_is_probed_and_shown(self):
        response = FakeResponse(200, '{"data":{"__typename":"Query"}}', {"data": {"__typename": "Query"}})
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))]
        with ExitStack() as stack:
            stack.enter_context(mock.patch("src.classes.diagnostics.requests.request", return_value=response))
            stack.enter_context(mock.patch("src.classes.diagnostics.socket.getaddrinfo", return_value=infos))
            _patch_tls(stack)
            report = _make_runner(extra_url="https://bucket.s3.amazonaws.com/key").run()
        self.assertEqual(len([c for c in report.checks if c.name == "Extra URL"]), 1)
        self.assertIn("EXTRA URL TESTED", report.text())


# ---------------------------------------------------------------------------
# Bug A -- a failed upload must never be finalized
# ---------------------------------------------------------------------------


class TestUploadQueueReportsFailure(unittest.TestCase):
    """`process_queue` used to emit complete_signal with failures on the books."""

    def _queue_with_signals(self):
        queue = UploadQueue()
        signals = {"complete": 0, "failed": 0, "cancelled": 0}
        queue.complete_signal.connect(lambda: signals.__setitem__("complete", signals["complete"] + 1))
        queue.failed_signal.connect(lambda: signals.__setitem__("failed", signals["failed"] + 1))
        queue.cancelled_signal.connect(lambda: signals.__setitem__("cancelled", signals["cancelled"] + 1))
        return queue, signals

    def test_failed_task_is_not_treated_as_cancelled(self):
        queue, _signals = self._queue_with_signals()
        task = FakeTask(error="SSL: certificate verify failed")
        queue.active_tasks.append(task)
        queue.task_finished(task)
        self.assertEqual(queue.failed_tasks, [task])
        self.assertEqual(queue.cancelled_tasks, [])
        self.assertEqual(queue.completed_tasks, [])

    def test_failure_emits_failed_not_complete(self):
        queue, signals = self._queue_with_signals()
        task = FakeTask(error="403 Forbidden")
        queue.active_tasks.append(task)
        queue.task_finished(task)
        self.assertEqual(signals["failed"], 1)
        self.assertEqual(signals["complete"], 0, "completing here is what made the plugin finalize a partial project")

    def test_success_still_emits_complete(self):
        queue, signals = self._queue_with_signals()
        task = FakeTask()
        queue.active_tasks.append(task)
        queue.task_finished(task)
        self.assertEqual(queue.completed_tasks, [task])
        self.assertEqual(signals["complete"], 1)
        self.assertEqual(signals["failed"], 0)

    def test_one_failure_among_successes_still_fails_the_queue(self):
        queue, signals = self._queue_with_signals()
        good, bad = FakeTask("good.json"), FakeTask("bad.json", error="connection reset by peer")
        queue.active_tasks.extend([good, bad])
        queue.task_finished(good)
        queue.task_finished(bad)
        self.assertEqual(signals["failed"], 1)
        self.assertEqual(signals["complete"], 0)

    def test_cancelled_queue_does_not_finalize(self):
        # cancel_all() sets active=False before cancelling; process_queue must then
        # not run at all, so a stop can never finalize either.
        queue, signals = self._queue_with_signals()
        queue.active = False
        task = FakeTask(error=NET_OP_CANCELED_ERROR)
        queue.active_tasks.append(task)
        queue.task_finished(task)
        self.assertEqual(queue.cancelled_tasks, [task])
        self.assertEqual(signals["complete"], 0)
        self.assertEqual(signals["failed"], 0)

    def test_reset_clears_failures_and_rearms_completion(self):
        queue, signals = self._queue_with_signals()
        bad = FakeTask("bad.json", error="boom")
        queue.active_tasks.append(bad)
        queue.task_finished(bad)
        self.assertTrue(queue.failed_tasks)

        queue.reset()
        self.assertEqual(queue.failed_tasks, [])
        self.assertEqual(queue.active, True)

        good = FakeTask("good.json")
        queue.active_tasks.append(good)
        queue.task_finished(good)
        self.assertEqual(signals["complete"], 1)
        self.assertEqual(signals["failed"], 1)


class TestDialogDoesNotFinalizeAfterFailure(unittest.TestCase):
    """The dialog's failure slot must stop the flow, not advance it."""

    def test_failure_slot_errors_and_never_finalizes(self):
        failed = FakeTask("missing.json", error="timed out", total_size=2048)
        dialog = _make_bare_dialog(failed_tasks=[failed])
        ProjectUploadDialog.handle_uploads_failed(dialog)
        self.assertEqual(dialog.flow_state, ProjectUploadDialogStateFlow.ERROR)
        self.assertIsNotNone(dialog.error)
        self.assertIn("1 file(s) failed to upload", dialog.error.summary)
        self.assertIn("missing.json", dialog.error.detail)
        self.assertIn("NOT finalized", dialog.error.detail)
        dialog.dataExchangeAPI.finalize_project_upload.assert_not_called()
        dialog.recalc_state.assert_called_once()

    def test_failure_log_names_every_file(self):
        tasks = [FakeTask(f"f{index}.tif", error="blocked by proxy", total_size=index) for index in range(3)]
        dialog = _make_bare_dialog(failed_tasks=tasks)
        ProjectUploadDialog.handle_uploads_failed(dialog)
        logged = _log_text(dialog)
        for task in tasks:
            self.assertIn(task.rel_path, logged)

    def test_long_failure_lists_are_truncated_in_the_dialog(self):
        tasks = [FakeTask(f"f{index}.tif", error="blocked", total_size=1) for index in range(25)]
        dialog = _make_bare_dialog(failed_tasks=tasks)
        ProjectUploadDialog.handle_uploads_failed(dialog)
        self.assertIn("25 file(s) failed", dialog.error.summary)
        self.assertIn("and 5 more file(s)", dialog.error.detail)

    def test_complete_slot_is_what_calls_finalize(self):
        # Guards the wiring: only handle_uploads_complete reaches finalize.
        dialog = _make_bare_dialog()
        ProjectUploadDialog.handle_uploads_complete(dialog)
        dialog.dataExchangeAPI.finalize_project_upload.assert_called_once()


# ---------------------------------------------------------------------------
# Bug B -- 5 minutes is not a failure
# ---------------------------------------------------------------------------


class TestCompletionDeadline(unittest.TestCase):
    """Finalize starts a server-side copy job: running long is not an upload failure."""

    def _reach_duration(self, dialog, seconds):
        """Pretend the poll loop has been running for ``seconds``."""
        now = datetime.datetime.now()
        dialog.last_upload_check = now
        dialog.first_upload_check = now - datetime.timedelta(seconds=seconds)

    def _call(self, dialog, status="PROCESSING", wait=600):
        """Run the completion handler with a non-terminal status."""
        with mock.patch.object(pud, "QTimer") as timer:
            ProjectUploadDialog.handle_wait_for_upload_completion(dialog, FakeTask(), {"status": status, "errors": []})
        return timer

    def test_five_minutes_is_no_longer_a_failure(self):
        dialog = _make_bare_dialog()
        self._reach_duration(dialog, 301)
        timer = self._call(dialog)
        self.assertIsNone(dialog.error, "301s of server-side copying is not an upload failure")
        self.assertEqual(dialog.flow_state, ProjectUploadDialogStateFlow.WAITING_FOR_COMPLETION)
        self.assertNotIn("Timed-Out", _log_text(dialog))
        timer.singleShot.assert_called_once()

    def test_soft_warning_is_logged_exactly_once(self):
        dialog = _make_bare_dialog()
        self._reach_duration(dialog, SERVER_JOB_SOFT_WARN_S + 30)
        self._call(dialog)
        self.assertTrue(dialog._server_job_warned)
        self._reach_duration(dialog, SERVER_JOB_SOFT_WARN_S + 90)
        self._call(dialog)
        logged = _log_text(dialog)
        self.assertEqual(logged.count("Server-side processing has been running"), 1)
        self.assertIsNone(dialog.error)

    def test_polling_continues_on_the_configured_interval(self):
        dialog = _make_bare_dialog()
        self._reach_duration(dialog, 60)
        timer = self._call(dialog)
        self.assertEqual(timer.singleShot.call_args[0][0], SERVER_JOB_POLL_MS)

    def test_hard_timeout_reports_processing_not_upload_failure(self):
        dialog = _make_bare_dialog()
        self._reach_duration(dialog, SERVER_JOB_TIMEOUT_S + 60)
        timer = self._call(dialog)
        self.assertEqual(dialog.flow_state, ProjectUploadDialogStateFlow.ERROR)
        self.assertEqual(dialog.error.summary, "Still processing server-side")
        self.assertIn("NOT an upload failure", dialog.error.detail)
        self.assertIn("https://data.riverscapes.net/p/", dialog.error.detail)
        timer.singleShot.assert_not_called()

    def test_timeout_constants_are_sane(self):
        self.assertGreaterEqual(SERVER_JOB_TIMEOUT_S, 30 * 60)
        self.assertLess(SERVER_JOB_SOFT_WARN_S, SERVER_JOB_TIMEOUT_S)

    def test_server_reported_failure_still_fails(self):
        dialog = _make_bare_dialog()
        ProjectUploadDialog.handle_wait_for_upload_completion(dialog, FakeTask(), {"status": "FAILED", "errors": ["copy failed"]})
        self.assertEqual(dialog.flow_state, ProjectUploadDialogStateFlow.ERROR)
        self.assertIn("copy failed", dialog.error.detail)

    def test_server_reported_failure_uses_server_message(self):
        dialog = _make_bare_dialog()
        ProjectUploadDialog.handle_wait_for_upload_completion(dialog, FakeTask(), {"status": "FAILED"})
        self.assertEqual(dialog.error.summary, "Upload failed")

    def test_missing_response_is_an_error(self):
        dialog = _make_bare_dialog()
        task = FakeTask(error="finalize blew up")
        ProjectUploadDialog.handle_wait_for_upload_completion(dialog, task, None)
        self.assertEqual(dialog.flow_state, ProjectUploadDialogStateFlow.ERROR)
        self.assertIn("finalize blew up", dialog.error.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
