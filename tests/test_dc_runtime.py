"""Run the dashboard's logic class, do not merely parse it.

REGISTER ITEM #5. Every other UI test is static: it reads the DC as text and
matches strings. Two page-killing bugs walked through a green suite because a
parser cannot see either of them:

  ReferenceError: Cannot access 'gAt' before initialization
      A `const` used above its declaration. Valid syntax, throws at render,
      white page. Shipped in 98667d2 and reached the user.

  <div sc-for="r in {{ rcRows }}">
      Attribute-form loop the runtime never binds, so the receipts list -
      every prune/slim/surgery with its undo button - rendered empty for its
      entire life. Nobody noticed until the console warning surfaced.

The harness (tests/dc_harness.js) mirrors support.js's evalDcLogic exactly and
drives build() + renderVals() across all 17 views. Verified against the real
faults: reintroducing the gAt ordering, dropping a token, or throwing inside
renderVals each turn it red.

Node is required. If it is missing the test SKIPS loudly rather than passing,
because a silent skip here would restore precisely the blindness it exists to
remove.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "dc_harness.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None,
    reason="node is not installed - the DC runtime check cannot run")


def _run():
    r = subprocess.run(["node", str(HARNESS)], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    try:
        return r.returncode, json.loads(r.stdout or "{}"), r.stderr
    except ValueError:
        return r.returncode, {}, (r.stdout + r.stderr)


def test_the_dashboard_renders_every_view_without_throwing():
    """The white-page guard. A throw anywhere in renderVals takes out the whole
    dashboard, not just the view that caused it."""
    code, out, err = _run()
    if not out:
        pytest.fail("the harness itself failed to run:\n%s" % err[-1500:])
    failures = out.get("failures", [])
    assert not failures, (
        "renderVals failed on %d view/token(s):\n%s"
        % (len(failures), "\n".join("  %-10s %s" % (v, m)
                                    for v, m in failures[:12])))
    assert code == 0


def test_every_view_is_actually_exercised():
    """A harness that quietly stops covering views is worse than none - it
    reports green over an ever-smaller slice."""
    _, out, _ = _run()
    assert out.get("views", 0) >= 17, (
        "only %s views exercised; the dashboard has 17" % out.get("views"))


def test_render_produces_the_full_token_set():
    """556 tokens on the current dashboard. A large drop means renderVals is
    bailing early - which is how a view silently loses its data."""
    _, out, _ = _run()
    assert out.get("tokens", 0) >= 400, (
        "renderVals returned only %s tokens; it is likely returning early"
        % out.get("tokens"))
