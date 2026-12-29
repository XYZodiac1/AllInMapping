# -*- coding: utf-8 -*-
"""Shared constants."""
from java.awt import Color
import time


# Bumped manually on every edit - printed on load so a reload can be
# confirmed from Burp's Output tab (see registerExtenderCallbacks).
EXTENSION_BUILD_STAMP = "2026-12-29-02-status-policy"


BURP_ORANGE = Color(229, 106, 37)


# ---- large-map / memory bounds -------------------------------------------
# Payload samples are kept in memory so a node can be previewed and re-sent
# to Repeater, but maps with 10k+ endpoints cannot retain every full response.
# Stored request/response bytes are capped per message and in total; once the
# total response budget is exceeded the oldest response bodies are dropped
# (the request bytes are always kept so "Send to Repeater/Intruder" still
# works with the exact original request).
MAX_STORED_REQUEST_BYTES = 2 * 1024 * 1024          # 2 MB per request
MAX_STORED_RESPONSE_BYTES = 256 * 1024              # 256 KB per response
MAX_TOTAL_STORED_RESPONSE_BYTES = 64 * 1024 * 1024  # 64 MB of responses total
UNDO_STACK_DEPTH = 10

# ---- noisy 404 (wildcard / soft-404) control -----------------------------
# 404 metadata is kept (hidden by the default view filter), but fuzzers can
# produce thousands of identical wildcard-404 paths. Per host+response
# signature keep the first N distinct paths; also cap the total number of
# new 404-only nodes created per host.
WILDCARD_404_KEEP_PER_HOST = 25
MAX_404_NODES_PER_HOST = 500


def current_timestamp():
    """Local date/time stamp stored when an item is marked as Tested."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime())


def java_bool(val):
    """Truthiness helper that also handles java.lang.Boolean correctly.

    In Jython, bool(java.lang.Boolean.FALSE) is True because java.lang.Boolean
    is a Java object without a Python __nonzero__ method. Cell editors and
    renderers can hand us Java Boolean objects, so explicitly call
    booleanValue() when present.
    """
    if val is None:
        return False
    if hasattr(val, 'booleanValue'):
        try:
            return bool(val.booleanValue())
        except Exception:
            pass
    if isinstance(val, (str, unicode)):
        return val.strip().lower() in ("true", "1", "yes")
    return bool(val)
