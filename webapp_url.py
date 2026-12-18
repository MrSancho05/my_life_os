from __future__ import annotations

"""Where the Mini App lives right now, read fresh on every call (the Cloudflare quick-tunnel URL can change).

Priority of the base URL:
  1. data/webapp_url.txt   (written by scripts/sync_tunnel_url.sh when the tunnel URL changes)
  2. WEBAPP_URL            (environment / .env)
  3. PUBLIC_URL            (environment / .env)
  4. DEFAULT_PUBLIC_URL

build_webapp_url() adds a cache-busting version and the webhook secret:
  <base>/webapp?v=<version>&secret=<WEBHOOK_SECRET>
where <version> is data/app_version.txt, else the mtime of webapp/index.html.
"""

import os
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
WEBAPP_URL_FILE = os.path.join(DATA_DIR, "webapp_url.txt")
APP_VERSION_FILE = os.path.join(DATA_DIR, "app_version.txt")
WEBAPP_HTML = os.path.join(HERE, "webapp", "index.html")
DEFAULT_PUBLIC_URL = "http://130.192.48.190:8085"


def _read_first_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def _clean_base(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.lower().endswith("/webapp"):
        url = url[: -len("/webapp")].rstrip("/")
    return url


def get_active_webapp_url() -> str:
    """Base URL (no trailing slash, no /webapp) of the server that serves the Mini App."""
    for candidate in (
        _read_first_line(WEBAPP_URL_FILE),
        os.getenv("WEBAPP_URL", ""),
        os.getenv("PUBLIC_URL", ""),
        DEFAULT_PUBLIC_URL,
    ):
        base = _clean_base(candidate)
        if base.lower().startswith(("http://", "https://")):
            return base
    return DEFAULT_PUBLIC_URL


def get_app_version() -> str:
    """Cache-busting version: data/app_version.txt, else webapp/index.html mtime (seconds), else "0"."""
    explicit = _read_first_line(APP_VERSION_FILE)
    if explicit:
        return quote(explicit, safe="")
    try:
        return str(int(os.path.getmtime(WEBAPP_HTML)))
    except OSError:
        return "0"


def build_webapp_url() -> str:
    """The URL for every Mini App button and for set_chat_menu_button."""
    url = "%s/webapp?v=%s" % (get_active_webapp_url(), get_app_version())
    secret = os.getenv("WEBHOOK_SECRET", "")
    if secret:
        url += "&secret=" + quote(secret, safe="")
    return url
