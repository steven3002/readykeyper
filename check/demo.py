"""Run the default check against M1's local set of three keypers: a ready keyper, then a
keyper in each of the four states that repro/reproduce_gaps.py builds.

    python check/demo.py              # all of them
    python check/demo.py <state> ...  # some of them, by name

The set is repro/committee.py, unchanged: the voting suite's own keyper and coordinator
code in one process, over 127.0.0.1, with fresh test keys in a temporary folder that is
removed at the end. On top of it this serves the public API's read surface over the same
data layer, as the suite's API service does, so the check can read the elections. The
check runs as its own process, exactly as an operator runs it.

The output holds no key, port or path, so a run can be compared line by line with the
saved logs in check/logs/. The exit code is 0 when every state gave the result written
next to it, 1 when one did not, and 2 when the run could not start.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import contextlib  # noqa: E402 — after the line above on purpose
import email.utils  # noqa: E402
import ipaddress  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import pathlib  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
CHECK = HERE / "check_keyper.py"
REPRO = HERE.parent / "repro"
COMMAND = "python check/demo.py"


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
        raise ConnectionRefusedError(f"the demo connects only to 127.0.0.1, not to {address!r}")


# -- a keyper's Date header ----------------------------------------------------- #

# Seconds to add to the Date header of the server on each port. A real keyper stamps its
# answers and checks the coordinator's bootstrap with the same clock, the process's
# time.time(). repro/committee.py shifts only the clock of the bootstrap check, which is
# all its reproduction needs, so the Date header still shows the true time. To show what
# the check sees on a host whose clock is off, the Date header is shifted here as well.
DATE_OFFSET_S: dict[int, int] = {}


def _install_date_offset() -> None:
    from werkzeug.serving import WSGIRequestHandler

    true_date = WSGIRequestHandler.date_time_string

    def date_time_string(self, timestamp=None):
        offset = DATE_OFFSET_S.get(self.server.server_port, 0)
        if timestamp is not None or not offset:
            return true_date(self, timestamp)
        return email.utils.formatdate(time.time() + offset, usegmt=True)

    WSGIRequestHandler.date_time_string = date_time_string


# -- the set ------------------------------------------------------------------ #

@contextlib.contextmanager
def keyper_set():
    """M1's committee, and the public API's read surface over its data layer."""
    from committee import Committee
    from flask import Flask
    from werkzeug.serving import make_server
    from shutter_governance_protocol.services.data_layer.data_layer import PORT_READ_PREFIX, port_read_blueprint

    with tempfile.TemporaryDirectory(prefix="readykeyper-demo-") as workdir:
        c = Committee(pathlib.Path(workdir))
        api = Flask("api")
        api.register_blueprint(port_read_blueprint(c.dl, url_prefix=PORT_READ_PREFIX))
        server = make_server("127.0.0.1", 0, api, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        c.api_url = f"http://127.0.0.1:{server.server_port}"
        try:
            yield c
        finally:
            c.shutdown()
            server.shutdown()
            server.server_close()
            DATE_OFFSET_S.clear()


def elected(c) -> bytes:
    """Register an election, generate its key and cast two ballots."""
    eid = c.register()
    outcomes = c.run_dkg(eid)
    if outcomes[-1] != "finalized" or not c.key_finalized(eid):
        raise RuntimeError(f"the key generation did not finish on a healthy set: {outcomes}")
    c.vote(eid)
    return eid


# -- running the check ---------------------------------------------------------- #

def _plain(c, text: str) -> str:
    """The text with each port, keyper address and election id written the same way in
    every run."""
    text = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:<port>", text)
    for i, signer in c.signers.items():
        text = re.sub("0x" + signer.identity.hex(), f"<keyper {i} address>", text, flags=re.IGNORECASE)
    return re.sub(r"0x([0-9a-f]{64})\b", lambda m: f"<election {int(m.group(1), 16)}>", text)


def run_check(c, i: int, label: str) -> tuple[int, dict[str, str]]:
    """Run the check against keyper ``i`` and print what it printed. Returns its exit code
    and the verdict of each check."""
    args = ["--url", c.urls[i], "--api-url", c.api_url, "--address", "0x" + c.signers[i].identity.hex()]
    proc = subprocess.run([sys.executable, str(CHECK), *args], capture_output=True, text=True,
                          timeout=120, check=False)
    print(f"  {label}")
    print("  $ " + _plain(c, f"python check/check_keyper.py {' '.join(args)}"))
    for line in _plain(c, proc.stdout).splitlines():
        print(f"    {line}")
    if proc.stderr:
        print("    stderr: " + _plain(c, proc.stderr.strip()))
    print(f"    exit code {proc.returncode}")
    verdicts = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ok", "FAILED", "skipped", "WARN") and verdicts.get(parts[1]) != "FAILED":
            verdicts[parts[1]] = parts[0]
    return proc.returncode, verdicts


def expect(ok: bool, what: str) -> bool:
    print(f"  {'AS EXPECTED' if ok else 'NOT AS EXPECTED'}: {what}")
    return ok


# -- the states ----------------------------------------------------------------- #

def ready() -> bool:
    with keyper_set() as c:
        print("  three keypers, no keyper changed")
        before, _ = run_check(c, 2, "keyper 2, before any election:")
        eid = elected(c)
        print(f"  election {int.from_bytes(eid, 'big')} registered, key generated, two ballots cast")
        after, _ = run_check(c, 2, "keyper 2, after the key generation:")
        return expect(before == after == 0, "ready, exit code 0, before and after the key generation")


def restart_without_share() -> bool:
    with keyper_set() as c:
        eid = elected(c)
        print("  election registered, key generated, two ballots cast; then keyper 2 restarts on an")
        print("  empty state folder, so its key share is gone, and keyper 3 is down")
        c.restart(2, empty=True)
        c.stop(3)
        code2, v2 = run_check(c, 2, "keyper 2, before the count:")
        code3, v3 = run_check(c, 3, "keyper 3, before the count:")
        print(f"  count (coordinator): {c.tally(eid)}")
        after, va = run_check(c, 2, "keyper 2, after the count:")
        return expect(code2 == code3 == after == 1 and v2.get("elections") == va.get("elections") == "FAILED"
                      and v3.get("status") == "FAILED",
                      "keyper 2 fails 'elections' before and after the abandoned count, and keyper 3"
                      " fails 'status'; exit code 1")


def lost_share_of_three() -> bool:
    with keyper_set() as c:
        eid = elected(c)
        print("  election registered, key generated, two ballots cast; then keyper 2 restarts on an")
        print("  empty state folder, so its key share is gone; keypers 1 and 3 keep theirs")
        c.restart(2, empty=True)
        before, vb = run_check(c, 2, "keyper 2, before the count:")
        outcome = c.tally(eid)
        print(f"  count (coordinator): {outcome}, totals {c.totals(eid)}, on {c.decryption_shares(eid)}"
              " decryption shares")
        after, _ = run_check(c, 2, "keyper 2, after the count (the result is published):")
        print("  once the result is published the API expects no share for the election, so the")
        print("  check has nothing to miss: it sees the lost share only until then")
        return expect(before == 1 and vb.get("elections") == "FAILED" and outcome == "tallied" and after == 0,
                      "keyper 2 fails 'elections' before the count (exit code 1), and is ready once the"
                      " result is published (exit code 0)")


def wrong_coordinator_identity() -> bool:
    from shutter_governance_protocol.core.authz import Signer

    with keyper_set() as c:
        print("  keyper 2 restarts trusting another coordinator's address, as with a wrong")
        print("  COORDINATOR_IDENTITY")
        c.restart(2, coordinator_identity=Signer.generate().identity)
        before, _ = run_check(c, 2, "keyper 2, before any election:")
        eid = c.register()
        print(f"  key generation scans: {' -> '.join(c.run_dkg(eid))}")
        after, _ = run_check(c, 2, "keyper 2, after the failed key generation:")
        print("  the coordinator identity is only in the keyper's own environment, which this check")
        print("  does not read, so it reports ready; the deep check (M3) is the one that reads it")
        return expect(before == after == 0,
                      "the default check does not see a wrong coordinator identity; exit code 0")


def clock_skew() -> bool:
    ok = True
    for offset, should_pass in ((295, True), (305, False), (-305, False)):
        with keyper_set() as c:
            print(f"  keyper 2's clock {offset:+d} s from the true time, its Date header too")
            c.restart(2, clock_offset_s=offset)
            DATE_OFFSET_S[c.ports[2]] = offset
            code, v = run_check(c, 2, "keyper 2:")
            ok &= (code == 0 and v.get("clock") == "ok") if should_pass else (code == 1 and v.get("clock") == "FAILED")
    with keyper_set() as c:
        print("  for comparison, keyper 2's clock +305 s as repro/committee.py shifts it: only the")
        print("  keyper's bootstrap check reads the shifted clock, and its Date header shows the true time")
        c.restart(2, clock_offset_s=305)
        code, v = run_check(c, 2, "keyper 2:")
        ok &= code == 0 and v.get("clock") == "ok"
    return expect(ok, "at 305 s either way 'clock' fails, exit code 1; at 295 s it passes. The check reads"
                      " the Date header, so a clock offset that does not reach the header is not seen")


STATES = {
    "ready": ("A ready keyper", ready),
    "restart-without-share": ("A keyper restarted without its key share", restart_without_share),
    "lost-share-of-three": ("One keyper of three loses its share", lost_share_of_three),
    "wrong-coordinator-identity": ("A wrong coordinator identity", wrong_coordinator_identity),
    "clock-skew": ("A clock about five minutes off", clock_skew),
}

# What the default check makes of each state, as printed in the summary.
SUMMARY = {
    "ready": "ready, exit code 0",
    "restart-without-share": "'elections' FAILED, exit code 1",
    "lost-share-of-three": "'elections' FAILED until the result is published, exit code 1",
    "wrong-coordinator-identity": "not seen: ready, exit code 0 (needs the deep check)",
    "clock-skew": "'clock' FAILED at 305 s either way, exit code 1",
}


# -- the run ------------------------------------------------------------------ #

def main(argv: list[str]) -> int:
    wanted = argv or list(STATES)
    unknown = [name for name in wanted if name not in STATES]
    if unknown:
        print(f"unknown state: {', '.join(unknown)}. Choose from: {', '.join(STATES)}", file=sys.stderr)
        return 2
    try:
        import shutter_governance_protocol  # noqa: F401
    except ImportError:
        print("Shutter's voting suite is not installed. Run: pip install -r requirements.txt", file=sys.stderr)
        return 2

    sys.addaudithook(_loopback_only)
    # The suite's HTTP client follows the proxy variables; the set stays on this machine.
    for name in ("no_proxy", "NO_PROXY"):
        os.environ[name] = "127.0.0.1,localhost"
    # The keypers' and the coordinator's own logs are M1's subject, not this demo's.
    logging.getLogger().addHandler(logging.NullHandler())
    _install_date_offset()
    sys.path.insert(0, str(REPRO))

    print("The default check against M1's local set of three keypers and a coordinator")
    print("each set is the suite's own keyper and coordinator code in one process, over 127.0.0.1,")
    print("with fresh test keys; the check runs as its own process; nothing connects outside this machine")
    results = {}
    for name in wanted:
        title, run = STATES[name]
        print()
        print(f"== {title}")
        print(f"  command: {COMMAND} {name}")
        results[name] = run()
    print()
    for name in wanted:
        print(f"{'AS EXPECTED' if results[name] else 'NOT AS EXPECTED':<16} {name:<27} {SUMMARY[name]}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
