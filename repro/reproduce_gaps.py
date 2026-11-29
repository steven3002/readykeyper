"""Reproduce the four gaps that a keyper's /health does not show, on a local set of three
keypers and a coordinator from Shutter's voting suite (see committee.py).

    python repro/reproduce_gaps.py             # all four
    python repro/reproduce_gaps.py <gap> ...   # some of them, by name

Each reproduction stands up a fresh committee with fresh test keys, in a temporary folder
that is removed at the end, and prints what it did and what it saw. The output holds no
key, port or path, so a run can be compared line by line with the saved logs in
repro/logs/. The exit code is 0 when every gap asked for was reproduced, 1 when one was
not, and 2 when the run could not start.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import contextlib  # noqa: E402 — after the line above on purpose
import ipaddress  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import pathlib  # noqa: E402
import re  # noqa: E402
import socket  # noqa: E402
import tempfile  # noqa: E402

# The suite commit this reproduction was checked against (requirements.txt pins it).
SUITE_COMMIT = "d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac"
HERE = pathlib.Path(__file__).resolve().parent
COMMAND = "python repro/reproduce_gaps.py"


# -- no outside network ------------------------------------------------------- #

def _loopback_only(event: str, args: tuple) -> None:
    """Refuse any connection that does not go to this machine. Everything in the set
    talks over 127.0.0.1, so a connection anywhere else is a fault in the run."""
    if event != "socket.connect":
        return
    address = args[1]
    host = address[0] if isinstance(address, tuple) else None
    try:
        allowed = host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        allowed = False
    if not allowed:
        raise ConnectionRefusedError(f"the reproduction connects only to 127.0.0.1, not to {address!r}")


def _no_proxy_for_loopback() -> None:
    """The suite's HTTP client follows the proxy variables, which would send the calls
    between the keypers and the coordinator through a proxy. They stay on this machine."""
    for name in ("no_proxy", "NO_PROXY"):
        os.environ[name] = "127.0.0.1,localhost"


# -- output ------------------------------------------------------------------- #

class Seen(logging.Handler):
    """Keeps every warning and error that the suite's keypers and coordinator log."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())

    def since(self, mark: int) -> list[str]:
        """The distinct messages logged after ``mark``, in the order first seen, with each
        port and election id written the same way in every run."""
        out = []
        for message in self.messages[mark:]:
            message = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:<port>", message)
            message = re.sub(r"\bport=\d+", "port=<port>", message)
            message = re.sub(r"\b[0-9a-f]{64}\b", lambda m: f"<election {int(m.group(0), 16)}>", message)
            if message not in out:
                out.append(message)
        return out


SEEN = Seen()


def show(label: str, value) -> None:
    print(f"  {label + ':' if label else '':<28} {value}")


def show_logged(mark: int) -> None:
    messages = SEEN.since(mark)
    if not messages:
        show("warnings and errors logged", "none")
    for n, message in enumerate(messages):
        show("warnings and errors logged" if n == 0 else "", message)


def verdict(reproduced: bool, what: str) -> bool:
    print(f"  {'REPRODUCED' if reproduced else 'NOT REPRODUCED'}: {what}")
    return reproduced


def keyper_line(c, i: int) -> str:
    code, body = c.health(i)
    status = c.status(i)
    return (f"/health {code} {json.dumps(body)}, /status bootstrapped={status['bootstrapped']} "
            f"elections={len(status['elections'])}")


@contextlib.contextmanager
def committee():
    from committee import Committee

    with tempfile.TemporaryDirectory(prefix="readykeyper-repro-") as workdir:
        c = Committee(pathlib.Path(workdir))
        try:
            yield c
        finally:
            c.shutdown()


def counted(c, eid: bytes) -> tuple[str, list[int] | None, int]:
    outcome = c.tally(eid)
    return outcome, c.totals(eid), c.decryption_shares(eid)


def elected(c) -> bytes:
    """Register an election, generate its key and cast two ballots."""
    eid = c.register()
    outcomes = c.run_dkg(eid)
    if outcomes[-1] != "finalized" or not c.key_finalized(eid):
        raise RuntimeError(f"the key generation did not finish on a healthy set: {outcomes}")
    c.vote(eid)
    return eid


SETUP = "three keypers (any 2 of 3 can decrypt), key generated, two ballots cast, expected totals [6, 15, 0]"


# -- the four gaps ------------------------------------------------------------ #

def restart_without_share() -> bool:
    """A keyper restarted without its key share still answers /health with 200, and the
    vote count is abandoned when the count needs that keyper."""
    with committee() as c:
        eid = elected(c)
        print(f"  setup: {SETUP}")
        print("  step: keyper 2 restarts on an empty state folder, so its key share is gone;")
        print("        keyper 3 is down at count time, so the count needs keyper 2")
        c.restart(2, empty=True)
        c.stop(3)
        code, _ = c.health(2)
        show("keyper 2", keyper_line(c, 2))
        mark = len(SEEN.messages)
        outcome, totals, shares = counted(c, eid)
        show("count (coordinator)", outcome)
        show("result published", totals if totals is not None else "none")
        show("decryption shares published", shares)
        show_logged(mark)
        return verdict(code == 200 and outcome == "tally_abandoned" and totals is None,
                       "/health answered 200 on a keyper without its share, and the vote count was abandoned")


def lost_share_of_three() -> bool:
    """One keyper of three loses its share, and the vote still counts on the two shares
    left, while that keyper's /health answers 200 and does not flag the lost spare."""
    with committee() as c:
        eid = elected(c)
        print(f"  setup: {SETUP}")
        print("  first, for comparison, the same set with no keyper changed:")
        mark = len(SEEN.messages)
        outcome, totals, shares = counted(c, eid)
        show("count (coordinator)", outcome)
        show("result published", totals)
        show("decryption shares published", shares)
        show_logged(mark)
        baseline = (outcome, totals, shares)
    with committee() as c:
        eid = elected(c)
        print("  then a fresh set, the same steps, and keyper 2 restarts on an empty state folder:")
        c.restart(2, empty=True)
        code, _ = c.health(2)
        show("keyper 2", keyper_line(c, 2))
        mark = len(SEEN.messages)
        outcome, totals, shares = counted(c, eid)
        show("count (coordinator)", outcome)
        show("result published", totals)
        show("decryption shares published", shares)
        show_logged(mark)
        return verdict(code == 200 and baseline[0] == outcome == "tallied" and totals == baseline[1] == [6, 15, 0]
                       and shares == baseline[2] - 1,
                       "the count still tallied, on the two shares left instead of three, and keyper 2's "
                       "/health answered 200; the lost redundancy is not flagged by /health")


def wrong_coordinator_identity() -> bool:
    """A keyper that trusts the wrong coordinator identity answers /health with 200, and
    the key generation fails."""
    from shutter_governance_protocol.core.authz import Signer

    with committee() as c:
        print("  setup: three keypers; keyper 2 restarts trusting another coordinator's address,")
        print("         as with a wrong COORDINATOR_IDENTITY; then an election is registered")
        c.restart(2, coordinator_identity=Signer.generate().identity)
        code, _ = c.health(2)
        show("keyper 2", keyper_line(c, 2))
        eid = c.register()
        mark = len(SEEN.messages)
        outcomes = c.run_dkg(eid)
        show("key generation scans", " -> ".join(outcomes))
        show("key finalized", c.key_finalized(eid))
        show("keyper 2 after", keyper_line(c, 2))
        show_logged(mark)
        return verdict(code == 200 and outcomes[-1] == "dkg_failed" and not c.key_finalized(eid),
                       "/health answered 200, and the key generation failed")


def clock_skew() -> bool:
    """A keyper whose clock is about five minutes off answers /health with 200, but does
    not bootstrap, so the key generation cannot finish. The keyper refuses a bootstrap
    message more than 300 s from its own clock. The coordinator stamps the message in
    whole seconds, and it takes a moment to arrive, so right at 300 s the outcome depends
    on timing; the cases sit 5 s either side of it, with 295 s as the control."""
    ok = True
    # Each case: keyper 2's clock offset, and whether the keyper should still bootstrap.
    for offset, should_bootstrap in ((295, True), (305, False), (-305, False)):
        with committee() as c:
            print(f"  keyper 2's clock {offset:+d} s from the true time; then an election is registered")
            c.restart(2, clock_offset_s=offset)
            code, _ = c.health(2)
            eid = c.register()
            mark = len(SEEN.messages)
            outcomes = c.run_dkg(eid)
            show("key generation scans", " -> ".join(outcomes))
            show("key finalized", c.key_finalized(eid))
            show("keyper 2", keyper_line(c, 2))
            show("keypers bootstrapped", f"{sum(bool(c.status(i)['bootstrapped']) for i in (1, 2, 3))} of 3")
            show_logged(mark)
            bootstrapped = bool(c.status(2)["bootstrapped"])
            ok &= code == 200 and bootstrapped == should_bootstrap and c.key_finalized(eid) == should_bootstrap
    return verdict(ok, "at 305 s either way /health answered 200 and the keyper did not bootstrap; at 295 s it did")


GAPS = {
    "restart-without-share": ("A keyper restarted without its key share", restart_without_share),
    "lost-share-of-three": ("One keyper of three loses its share", lost_share_of_three),
    "wrong-coordinator-identity": ("A wrong coordinator identity", wrong_coordinator_identity),
    "clock-skew": ("A clock about five minutes off", clock_skew),
}


# -- the run ------------------------------------------------------------------ #

def suite_source() -> str:
    """Where the installed suite came from, as pip recorded it (PEP 610)."""
    from importlib import metadata

    try:
        direct = json.loads(metadata.distribution("shutter-governance-protocol").read_text("direct_url.json") or "{}")
    except metadata.PackageNotFoundError:
        return "not installed as a package (found on the path)"
    url = direct.get("url", "")
    if SUITE_COMMIT in url:
        return f"commit {SUITE_COMMIT}"
    return f"{url or 'an unknown source'} (not the pinned commit {SUITE_COMMIT}; results may differ)"


def main(argv: list[str]) -> int:
    wanted = argv or list(GAPS)
    unknown = [name for name in wanted if name not in GAPS]
    if unknown:
        print(f"unknown gap: {', '.join(unknown)}. Choose from: {', '.join(GAPS)}", file=sys.stderr)
        return 2
    try:
        import shutter_governance_protocol  # noqa: F401
    except ImportError:
        print("Shutter's voting suite is not installed. Run: pip install -r requirements.txt", file=sys.stderr)
        return 2

    sys.addaudithook(_loopback_only)
    _no_proxy_for_loopback()
    # The suite's warnings and errors are kept and shown in each reproduction's output.
    # werkzeug logs each request at INFO, and adds its own handler to print them unless
    # one at its level is already there; at WARNING it finds ours and prints nothing.
    logging.getLogger().addHandler(SEEN)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    sys.path.insert(0, str(HERE))

    print("Reproducing the gaps on a local set of three keypers and a coordinator")
    print(f"suite: shutter-governance-protocol, {suite_source()}")
    print("each set is the suite's own keyper and coordinator code in one process, over 127.0.0.1,")
    print("with fresh test keys; nothing connects outside this machine")
    results = {}
    for name in wanted:
        title, run = GAPS[name]
        print()
        print(f"== {title}")
        print(f"  command: {COMMAND} {name}")
        results[name] = run()
    print()
    for name in wanted:
        print(f"{'REPRODUCED' if results[name] else 'NOT REPRODUCED':<15} {name}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
