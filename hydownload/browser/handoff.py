"""Single-owner handoff between the local HTTP listener and RPC worker."""

import re
from concurrent.futures import Future, TimeoutError
from urllib.parse import urlsplit
from uuid import uuid4


def options_for(data):
    options = {}
    if data.get("cookies"):
        cookies = str(data["cookies"]).replace("\r", "").replace("\n", "").strip()
        if cookies:
            options["header"] = "Cookie: " + cookies
    if data.get("referrer"):
        options["referer"] = str(data["referrer"]).replace("\r", "").replace("\n", "").strip()
    return options


def enqueue(submit, data, timeout=4):
    req = str(data.get("requestId") or uuid4())
    if not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", req):
        return False, "Invalid request identifier"
    url = data["url"].strip()
    if (data.get("cookies") or data.get("referrer")) and (
        urlsplit(url).scheme != "https" or data.get("allowCredentials") is not True
    ):
        return False, "Authentication requires HTTPS and explicit consent"
    future: Future[tuple[bool, str]] = Future()
    submit("browser", url, options_for(data), req, future)
    try:
        return future.result(timeout)
    except TimeoutError:
        if future.cancel():  # cancelled work cannot later claim ownership
            return False, "Busy. Continue in browser."
        # RPC worker already owns this item. Never report a negative ack while
        # it is committing. All engine requests have a bounded socket timeout.
        return future.result()
