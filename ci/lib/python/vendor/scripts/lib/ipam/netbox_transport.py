"""Use a cancellable native HTTP transfer for time-limited deployment calls."""

import io
import json
import subprocess
import urllib.error
import urllib.request
from email.message import Message
from typing import Final
from urllib.response import addinfourl

from ..http_api import READ_METHODS, RESPONSE_LIMIT, HttpResponseTooLarge, HttpStream
from ..provider_timing import ProviderTimeout

CURL_TIMEOUT: Final = 28
CURL_FILESIZE_EXCEEDED: Final = 63


def bounded_open(request: urllib.request.Request, *, timeout: float) -> HttpStream:
    """Open one validated NetBox request with a total DNS-through-body timeout.

    The curl configuration and optional JSON body travel over stdin. Curl's
    stdout is the bounded response body. Its stderr contains only status and
    header JSON for the existing shared HTTP status classifier.
    """
    method = request.get_method()
    directives = ["url = " + json.dumps(request.full_url)]
    directives.extend(
        "header = " + json.dumps(name + ": " + value)
        for name, value in request.header_items()
    )
    if request.data is not None:
        directives.append("data-raw = " + json.dumps(request.data.decode("ascii")))
    try:
        response = subprocess.run(
            [
                "curl",
                "--disable",
                "--silent",
                "--proto",
                "=https",
                "--max-time",
                str(timeout),
                "--max-filesize",
                str(RESPONSE_LIMIT),
                "--request",
                method,
                "--config",
                "-",
                "--write-out",
                "%{stderr}%{response_code}\n%{header_json}",
            ],
            input="\n".join(directives).encode(),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProviderTimeout("NetBox transfer deadline expired") from None
    code, _, metadata = response.stderr.partition(b"\n")
    status = int(code) if code.isdigit() else 0
    headers = Message()
    if metadata:
        for name, values in json.loads(metadata).items():
            for value in values:
                headers[name] = value
    if status >= 300:
        raise urllib.error.HTTPError(request.full_url, status, "", headers, None)
    if response.returncode == CURL_TIMEOUT:
        raise ProviderTimeout("NetBox transfer deadline expired")
    if response.returncode == CURL_FILESIZE_EXCEEDED:
        raise HttpResponseTooLarge(
            "HTTP response exceeds the size limit", uncertain=method not in READ_METHODS
        )
    if response.returncode or status < 200:
        raise urllib.error.URLError("NetBox transfer failed")
    return addinfourl(io.BytesIO(response.stdout), headers, request.full_url, status)
