"""Live field contract - does the backend still return what the UI reads?

WHY THIS EXISTS
---------------
The recurring failure in this project is not a missing endpoint. It is an
endpoint that EXISTS, returns 200, and no longer carries the field the UI
renders. Every instance was silent - a blank cell, a "-", or worse, a success
toast for an operation that failed:

  receipts.undo returns {ok, reason}      the UI checked r.error   -> "restored" on failure
  api_backfill dropped eta_seconds        the UI read bf.eta_seconds -> permanent "-"
  slimmers dropped `version`              V1 printed "sealed vundefined"
  api_cards renamed fields                mapper produced [object Object]

Static analysis cannot catch these: both sides are individually valid. Only
comparing the live response against the keys the UI actually reads will.

SCOPE
  Read-only GETs only. No POST is issued - several rewrite transcripts, and a
  test suite must never mutate a user's vault.

SKIPS, LOUDLY
  Requires a running server. If none is up the tests skip rather than fail, so
  the offline suite stays green - but a skip is not a pass, and this file is
  worthless if it is always skipping.
"""
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# Repo-relative, NOT an absolute path. Three tests opened
# /Users/anoopgrover/... directly, so they could only ever pass on one laptop -
# CI failed on FileNotFoundError from 2026-07-30 onward while the same tests
# were green locally, which is the worst shape for a check to have.
DC = (Path(__file__).resolve().parent.parent / "fable" / "ui" /
      "Fable Recall Modular.dc.html")

BASE = "http://127.0.0.1:8765"

# endpoint -> keys the dashboard actually reads off the response.
# Sourced from fable-api.js mappers and the DC's renderVals, not invented.
CONTRACT = {
    "/api/stats": ["records", "threads", "sessions", "cards", "vault_bytes"],
    "/api/projects": ["__list__", "project", "sessions"],
    "/api/tasks": ["tasks", "stats", "lanes"],
    "/api/backfill": ["jobs", "running", "queued_count", "live"],
    "/api/cards/health": ["by"],
    "/api/settings": ["openrouter_model", "storage", "providers"],
    # proxy_on, not "on" - verified against px.proxy_on in the DC
    "/api/proxy": ["proxy_on", "port", "daemon_running", "shortcircuit_monitor",
                   "proxy_auto"],
    "/api/benchmark": ["recall_at_1", "recall_at_5", "mrr", "n"],
    "/api/activity": ["by_day", "sessions"],
    "/api/costs": ["total_usd", "by_project", "by_model", "daily",
                   "daily_by_project"],
    # "links", not "edges" - verified against d.links in fable-api.js
    "/api/graph": ["nodes", "links"],
    "/api/rules": ["__list_or_rules__"],
    "/api/skills": ["candidates"],
    "/api/receipts": ["receipts"],
    "/api/models/free": ["models"],
    "/api/logs": ["events", "ops", "attempts"],
    "/api/timeline": ["__any__"],
    "/api/tags": ["by_family"],
}


def _get(path, timeout=60):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read())


def _server_up():
    try:
        _get("/api/stats", timeout=8)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _server_up(),
    reason="fable serve is not running - start it to check live field contracts")


@pytest.mark.parametrize("path,keys", sorted(CONTRACT.items()))
def test_endpoint_returns_the_fields_the_ui_reads(path, keys):
    try:
        data = _get(path)
    except urllib.error.HTTPError as e:
        pytest.fail("%s returned HTTP %s - the UI calls this" % (path, e.code))
    except Exception as e:
        pytest.fail("%s unreachable: %s" % (path, type(e).__name__))

    # sentinels for endpoints whose top level is a bare list
    if "__list__" in keys:
        assert isinstance(data, list), "%s should return a list, got %s" % (
            path, type(data).__name__)
        keys = [k for k in keys if not k.startswith("__")]
        if not data:
            pytest.skip("%s is empty on this corpus - nothing to check" % path)
        data = data[0]
    elif "__list_or_rules__" in keys:
        assert isinstance(data, (list, dict))
        return
    elif "__any__" in keys:
        assert data is not None
        return

    assert isinstance(data, dict), "%s: expected an object" % path
    missing = [k for k in keys if k not in data]
    assert not missing, (
        "%s no longer returns %s - the UI reads these and will render blanks.\n"
        "present: %s" % (path, missing, sorted(data)[:14]))


def test_undo_contract_is_ok_not_error():
    """Guards the exact bug that shipped: the UI checked r.error, but undo
    signals refusal with {ok: false, reason}. Reading the wrong key turned a
    refused undo into a success toast."""
    import inspect
    from fable import receipts
    src = inspect.getsource(receipts.undo)
    assert '"ok"' in src, "receipts.undo no longer returns an 'ok' field"
    assert '"reason"' in src, "receipts.undo no longer returns a 'reason' field"
    ui = open(DC, encoding="utf-8").read()
    assert "x.ok!==true" in ui.replace(" ", ""), (
        "the undo handler must test ok, not error - "
        "checking r.error shows success for a refused undo")
