"""Outbound HTTPS client for the central server. Standard library only; TLS verification is never disabled."""
import json
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

from benchcore import protocol

from . import AGENT_VERSION


class ApiError(Exception):
    def __init__(self, status, detail, body=None):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail
        self.body = body or {}


class Unreachable(Exception):
    pass


def tls_context(ca_file=None):
    ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, server, ca_file=None, agent_id=None, secret=None):
        u = urllib.parse.urlparse(server)
        if u.scheme != "https" or not u.hostname:
            raise ValueError("server must be an https:// URL")
        self.base = f"https://{u.netloc}"
        self.ctx = tls_context(ca_file)
        self.opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                                   urllib.request.HTTPSHandler(context=self.ctx))
                       if sys.platform == "darwin" else None)
        self.agent_id = agent_id
        self.secret = secret

    def request(self, method, path, payload=None, timeout=30, signed=True):
        body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b""
        headers = {"User-Agent": f"rizobench-agent/{AGENT_VERSION}", "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if signed:
            headers["Authorization"] = protocol.header(self.agent_id, self.secret, method, path, body)
        req = urllib.request.Request(self.base + path, data=body if method != "GET" else None, method=method, headers=headers)
        try:
            response = (self.opener.open(req, timeout=timeout) if self.opener
                        else urllib.request.urlopen(req, timeout=timeout, context=self.ctx))
            with response as r:
                raw = r.read(8 * 1048576)
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read(65536) or b"{}")
            except ValueError:
                j = {}
            d = j.get("detail") if isinstance(j, dict) else None
            raise ApiError(e.code, d if isinstance(d, str) else e.reason, j if isinstance(j, dict) else {})
        except ssl.SSLCertVerificationError as e:
            raise Unreachable(f"TLS certificate verification failed for {self.base}: {e.verify_message}. "
                              "Check that the BenchLab CA certificate is installed (see /etc/rizobench-agent/ca.pem).")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise Unreachable(f"cannot reach {self.base}: {getattr(e, 'reason', e)}")
