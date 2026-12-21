"""Reproduce issue #8 on the voting suite's own code, and show readykeyper catching it.

A keyper that comes back holding its decryption share but without its bootstrap tokens
(a backup that was missing only ``bootstrap_tokens.enc``) reports ``bootstrapped=false`` and
answers a coordinator call with ``503``. On the pre-fix suite the coordinator re-installs a
keyper's token only on ``401``, never on ``503``, so it never re-admits this keyper, and a
count that needs its share is abandoned with no warning: the keyper still answers ``/health``
with ``200``. readykeyper's deep check is the thing that surfaces this before the count — it
reports the share present (``shares: ok``) yet ``WARN not bootstrapped`` (exit code 2).

    python repro/reproduce_issue8.py            # the full run
    python repro/reproduce_issue8.py --summary  # one line (used by compare_issue8.sh)

The scenario runs on a local set of three keypers and a coordinator built from the suite's
own code (see committee.py), with fresh test keys, over 127.0.0.1:

  1. an election is held: the key is generated and two ballots are cast, totals [6, 15, 0];
  2. keyper 2 is restored from a backup missing only bootstrap_tokens.enc, so it still holds
     its share but reports bootstrapped=false; keyper 3 is down, so the count needs keyper 2;
  3. readykeyper's deep check is run against keyper 2, as its operator would after a restore;
  4. the coordinator runs the count.

What it shows depends on which suite commit is installed, which the script detects:

  - pre-fix  (d3fadc5, requirements.txt): the deep check reports the share present but
    WARNs "not bootstrapped" (exit 2); a stale-token call gets 503; the count is ABANDONED.
    This is the fault readykeyper surfaced and issue #8 reported.
  - fixed     (a612db8, repro/requirements-issue8-fixed.txt): the deep check still surfaces
    the not-bootstrapped state before the count; the coordinator now re-installs the keyper's
    token and the count COMPLETES with totals [6, 15, 0]. The fault is resolved.

The output holds no key, port or path, so a run can be compared line by line.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import contextlib  # noqa: E402 — after the line above on purpose
import io  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import pathlib  # noqa: E402
import shutil  # noqa: E402

import requests  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent  # repro/
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "check"))  # demo.py and demo_deep.py live here
import demo  # noqa: E402
import demo_deep  # noqa: E402

sys.path.insert(0, str(demo.REPRO))  # committee.py, which demo.keyper_set imports

# The two suite commits this reproduction knows; the install pins one of them.
PRE_FIX = "d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac"  # before the fix (requirements.txt)
FIXED = "a612db8c4ded1ec998603de50ca988fe745a906c"  # after the #8 fix: PR #7 + #9
COMMAND = "python repro/reproduce_issue8.py"


def installed_commit() -> str | None:
    """The suite commit pip installed, from its PEP 610 record (requirements.txt installs it
    from a commit archive), or the raw source, or None if it is not installed as a package."""
    from importlib import metadata

    try:
        direct = json.loads(
            metadata.distribution("shutter-governance-protocol").read_text("direct_url.json") or "{}")
    except metadata.PackageNotFoundError:
        return None
    url = direct.get("url", "")
    for commit in (PRE_FIX, FIXED):
        if commit in url:
            return commit
    return url or "an unknown source"


def commit_desc(commit: str | None) -> str:
    if commit == PRE_FIX:
        return f"commit {PRE_FIX[:12]} (before the #8 fix)"
    if commit == FIXED:
        return f"commit {FIXED[:12]} (after the #8 fix: PR #7 + #9)"
    if commit:
        return f"{commit} (not a commit this reproduction pins; results may differ)"
    return "not installed from a pinned commit (results may differ)"


def _stale_token_call(c, eid: bytes) -> int:
    """A coordinator-style call to keyper 2 carrying a stale bearer token, as the coordinator
    makes during a count. A bootstrapped keyper rejects the stale token with 401; a keyper
    with no tokens answers 503 'keyper not bootstrapped' before it looks at the token."""
    r = requests.post(c.urls[2] + "/aggregate", json={"electionId": eid.hex()},
                      headers={"Authorization": "Bearer stale"}, timeout=10)
    return r.status_code


def run_case(variant: str, *, quiet: bool) -> dict:
    """Hold an election, restore keyper 2 from a backup (``variant`` decides which files it
    keeps) with keyper 3 down, run the deep check against keyper 2, make a stale-token call,
    and run the count. Prints what it did unless ``quiet``. Returns what it saw."""
    with contextlib.redirect_stdout(io.StringIO()) if quiet else contextlib.nullcontext():
        with demo.keyper_set() as c:
            eid = demo.elected(c)
            backup = shutil.copytree(c.state_dirs[2], c.state_dirs[2].parent / "restore")
            if variant == "without-tokens":
                (backup / "bootstrap_tokens.enc").unlink()
            files = sorted(p.name for p in backup.iterdir())
            c.stop(2)
            c.stop(3)
            c.state_dirs[2] = backup
            c.start(2)
            before = bool(c.status(2)["bootstrapped"])
            code, _ = c.health(2)
            print(f"  restored folder holds: {files}")
            print(f"  keyper 2 after the restore: /health {code}, /status bootstrapped={before}")
            names = {c.coordinator.identity: "<coordinator address>"}
            deep_exit, verdicts = demo_deep.run_deep(
                c, 2, "keyper 2, the deep check after the restore:",
                trusted=c.coordinator.identity, given=c.coordinator.identity, names=names,
                secrets=demo_deep.saved_secrets(c, 2))
            stale = _stale_token_call(c, eid)
            print(f"  a coordinator-style call with a stale token: HTTP {stale}")
            count = c.tally(eid)
            totals = c.totals(eid)
            shares = c.decryption_shares(eid)
            after = bool(c.status(2)["bootstrapped"])
            print(f"  count: {count}, totals {totals}, on {shares} decryption share(s)")
            print(f"  keyper 2 after the count: bootstrapped={after}")
            return {"variant": variant, "files": files, "bootstrapped_before": before,
                    "health": code, "deep_exit": deep_exit, "elections": verdicts.get("elections"),
                    "shares_check": verdicts.get("shares"), "stale_http": stale, "count": count,
                    "totals": totals, "shares": shares, "bootstrapped_after": after}


def fault_flagged(case: dict) -> bool:
    """readykeyper's deep check surfaced the dangerous state: the keyper holds its share
    (shares ok) but is not bootstrapped (elections WARN), a not-ready result (exit code 2)."""
    return case["elections"] == "WARN" and case["shares_check"] == "ok" and case["deep_exit"] == 2


def summary_line(commit: str | None, case: dict) -> str:
    where = {PRE_FIX: "d3fadc5 (pre-fix)", FIXED: "a612db8 (fixed)"}.get(commit, str(commit))
    flagged = ("WARN not-bootstrapped, share present, exit 2" if fault_flagged(case)
               else "NOT flagged (unexpected)")
    return (f"suite={where} | readykeyper deep check: {flagged} | stale-token HTTP {case['stale_http']} | "
            f"count={case['count']} totals={case['totals']} shares={case['shares']} | "
            f"keyper bootstrapped after: {case['bootstrapped_after']}")


def verdict(commit: str | None, control: dict, case: dict) -> tuple[bool, str]:
    if not (control["deep_exit"] == 0 and control["count"] == "tallied" and control["totals"] == [6, 15, 0]):
        return False, "the control (a complete restore) did not behave as a healthy set should; the run is suspect"
    if commit == PRE_FIX:
        ok = (fault_flagged(case) and case["count"] == "tally_abandoned" and case["totals"] is None
              and case["shares"] == 0 and not case["bootstrapped_after"])
        return ok, ("readykeyper flagged the keyper that still holds its share but is not bootstrapped (exit 2), "
                    "and the count was abandoned with no result: the issue #8 fault is present and detected."
                    if ok else "the issue #8 fault did not reproduce as expected on the pre-fix suite.")
    if commit == FIXED:
        ok = (fault_flagged(case) and case["count"] == "tallied" and case["totals"] == [6, 15, 0]
              and case["bootstrapped_after"])
        return ok, ("readykeyper still surfaced the not-bootstrapped state before the count (exit 2); the "
                    "coordinator now re-installs the keyper's token and the count completes: the fault is fixed."
                    if ok else "the fix did not behave as expected on the fixed suite.")
    return True, "the installed suite is not one of the pinned commits; reported the observed behaviour only."


def main(argv: list[str]) -> int:
    summary = "--summary" in argv
    try:
        import shutter_governance_protocol  # noqa: F401
    except ImportError:
        print("Shutter's voting suite is not installed. Run: pip install -r requirements.txt", file=sys.stderr)
        return 2

    sys.addaudithook(demo._loopback_only)
    # The suite's HTTP client follows the proxy variables; the set stays on this machine.
    for name in ("no_proxy", "NO_PROXY"):
        os.environ[name] = "127.0.0.1,localhost"
    # The keypers' and the coordinator's own logs are not this reproduction's subject.
    logging.getLogger().addHandler(logging.NullHandler())

    commit = installed_commit()
    if not summary:
        print("Reproducing issue #8 on a local set of three keypers and a coordinator")
        print(f"suite: shutter-governance-protocol, {commit_desc(commit)}")
        print("each set is the suite's own keyper and coordinator code in one process, over 127.0.0.1,")
        print("with fresh test keys; the deep check runs as its own process; nothing connects outside this machine")
        print()
        print("== control: keyper 2 restored from a complete backup (it keeps its tokens)")
        control = run_case("all-files", quiet=False)
        print()
        print("== issue #8: keyper 2 restored from a backup missing only bootstrap_tokens.enc")
        print("   (it still holds its share; keyper 3 is down, so the count needs keyper 2's share)")
        case = run_case("without-tokens", quiet=False)
        print()
    else:
        control = run_case("all-files", quiet=True)
        case = run_case("without-tokens", quiet=True)
        print(summary_line(commit, case))

    ok, why = verdict(commit, control, case)
    if not summary:
        print(f"{'REPRODUCED' if ok else 'NOT REPRODUCED'}: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
