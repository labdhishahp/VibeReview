import subprocess

from vibereview import context
from vibereview.context import caller_context, changed_symbols
from vibereview.diff import parse

DIFF = """diff --git a/billing.py b/billing.py
--- a/billing.py
+++ b/billing.py
@@ -1,3 +1,3 @@ import os
-def charge(user, amount, currency):
+def charge(user, amount):
     return gateway.pay(user, amount)
"""


def test_changed_symbols_come_from_definitions_in_the_diff():
    (f,) = parse(DIFF)
    assert changed_symbols(f) == ["charge"]


def test_usages_in_other_files_become_context(tmp_path):
    (tmp_path / "billing.py").write_text("def charge(user, amount):\n    pass\n")
    (tmp_path / "api.py").write_text('import billing\nbilling.charge(u, 100, "INR")\ndischarge()\n')
    ctx = caller_context(str(tmp_path), parse(DIFF))
    assert ctx == {"billing.py": '[charge] api.py:2:billing.charge(u, 100, "INR")'}  # whole word, own file excluded


def test_checkout_keeps_the_token_out_of_the_url(monkeypatch, tmp_path):
    cmds = []
    monkeypatch.setattr(context.subprocess, "run", lambda cmd, **kw: cmds.append(cmd))
    context.checkout("o/r", "abc", "ghs_secret", str(tmp_path))
    fetch = next(c for c in cmds if "fetch" in c)
    assert "https://github.com/o/r.git" in fetch and not any("ghs_secret" in part for part in fetch)
