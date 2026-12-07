"""Small HTTP client that keeps credentials out of error messages."""
from decimal import Decimal
import gzip
import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .model import HedgeError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(label, url, headers=None, body=None, expect_json=True):
    request = Request(url, data=None if body is None else json.dumps(body).encode(), headers={
        "Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "metric-hedger/0.1",
        **({"Content-Type": "application/json"} if body is not None else {}),
        **(headers or {}),
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            if not expect_json:
                return None
            if response.headers.get("Content-Encoding") == "gzip":
                with gzip.GzipFile(fileobj=response) as stream:
                    payload = stream.read(8_000_000)
            else:
                payload = response.read(8_000_000)
            return json.loads(payload, parse_float=Decimal)
    except HTTPError as error:
        raise HedgeError(f"{label} returned HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise HedgeError(f"{label} unavailable or returned invalid JSON") from None


def get_json(label, url, headers=None, body=None):
    return request(label, url, headers, body)


def send_signal(label, url, body=None):
    request(label, url, body=body, expect_json=False)
