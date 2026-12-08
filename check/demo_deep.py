"""Run the deep check against M1's local set of three keypers: a ready keyper, a keyper
that trusts the wrong coordinator, and a keyper whose saved state is damaged on disk while
it keeps running.

    python check/demo_deep.py              # all of them
    python check/demo_deep.py <state> ...  # some of them, by name

The set is the one check/demo.py runs the default check against: repro/committee.py,
unchanged, with the public API's read surface over the same data layer, fresh test keys,
and a temporary folder that is removed at the end.

The deep check runs where the keyper's environment and state are, which in a deployment
is the keyper's container. Here the keypers run in this process, so the check is given the
variables a keyper's container has (KEYPER_SIGNING_KEY, COORDINATOR_IDENTITY,
SHUTTER_GOVERNANCE_PROTOCOL_API_URL, KEYPER_STATE_DIR) and keyper 2's state folder. It runs
as its own process and reads the check from standard input, as the README's command for
the container does. It reads the signing key and the state; after each run the demo makes
sure the output holds neither the signing key nor a saved share.

The output holds no key, port or path, so a run can be compared line by line with the
saved logs in check/logs/. The exit code is 0 when every state gave the result written
next to it, 1 when one did not, and 2 when the run could not start.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import json  # noqa: E402 — after the line above on purpose
import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402

import demo  # noqa: E402 — check/demo.py, beside this file

COMMAND = "python check/demo_deep.py"


# -- running the checks ----------------------------------------------------------- #

def keyper_environment(c, i: int, trusted: bytes) -> dict:
    """The variables keyper ``i``'s container has, as the suite's docker-compose.keyper.yml
    sets them, on top of this process's own."""
    env = dict(os.environ)
    env.update(KEYPER_SIGNING_KEY="0x" + c.signers[i].private_key.to_bytes(32, "big").hex(),
               COORDINATOR_IDENTITY="0x" + trusted.hex(),
               SHUTTER_GOVERNANCE_PROTOCOL_API_URL=c.api_url,
               KEYPER_STATE_DIR=str(c.state_dirs[i]), KEYPER_PORT=str(c.ports[i]))
    return env


def saved_secrets(c, i: int) -> list[str]:
    """Keyper ``i``'s signing key and every share in its saved state, in hex, to make sure
    the check's output holds none of them."""
    from shutter_governance_protocol.services.keyper.keyper_persistence import derive_fernet

    sk = c.signers[i].private_key
    found = [sk.to_bytes(32, "big").hex(), format(sk, "x")]
    path = c.state_dirs[i] / "dkg_secrets.enc"
    if path.exists():
        for row in json.loads(derive_fernet(sk).decrypt(path.read_bytes())).values():
            found.append(row["share"].lower().removeprefix("0x"))
    return found


def _plain(c, text: str, names: dict[bytes, str]) -> str:
    """demo._plain, and each coordinator address in ``names`` written by its name."""
    for address, name in names.items():
        text = re.sub("0x" + address.hex(), name, text, flags=re.IGNORECASE)
    return demo._plain(c, text)


def run_deep(c, i: int, label: str, *, trusted: bytes, given: bytes | None, names: dict[bytes, str],
             secrets: list[str]) -> tuple[int, dict[str, str]]:
    """Run the deep check of keyper ``i`` with its environment, and ``--coordinator given``
    when given. Print what it printed. Returns its exit code and the verdict of each check."""
    args = ["--deep", "--url", c.urls[i]]
    if given is not None:
        args += ["--coordinator", "0x" + given.hex()]
    with open(demo.CHECK, "rb") as script:
        proc = subprocess.run([sys.executable, "-", *args], stdin=script, capture_output=True,
                              env=keyper_environment(c, i, trusted), timeout=120, check=False)
    out, err = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")
    print(f"  {label}")
    print("  $ " + _plain(c, f"python - {' '.join(args)} < check/check_keyper.py", names))
    for line in _plain(c, out, names).splitlines():
        print(f"    {line}")
    if err:
        print("    stderr: " + _plain(c, err.strip(), names))
    print(f"    exit code {proc.returncode}")
    shown = [s for s in secrets if s and s in (out + err).lower()]
    print(f"    output holds the signing key or a saved share: {'YES' if shown else 'no'}")
    verdicts = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ok", "FAILED", "skipped", "WARN") and verdicts.get(parts[1]) != "FAILED":
            verdicts[parts[1]] = parts[0]
    return (99 if shown else proc.returncode), verdicts


def health(c, i: int) -> int:
    code, _ = c.health(i)
    print(f"  keyper {i} GET /health: {code}")
    return code


DEEP = ["status", "pubkey-sig", "address", "clock", "elections",
        "coordinator", "state-key", "state-elections", "state-tokens", "shares"]


# -- the states ----------------------------------------------------------------- #

def ready() -> bool:
    with demo.keyper_set() as c:
        names = {c.coordinator.identity: "<coordinator address>"}
        print("  three keypers, no keyper changed; the check is given the coordinator address the")
        print("  admin gave out, with --coordinator")
        kw = dict(trusted=c.coordinator.identity, given=c.coordinator.identity, names=names)
        before, vb = run_deep(c, 2, "keyper 2, before any election:", secrets=saved_secrets(c, 2), **kw)
        eid = demo.elected(c)
        print(f"  election {int.from_bytes(eid, 'big')} registered, key generated, two ballots cast")
        after, va = run_deep(c, 2, "keyper 2, after the key generation:", secrets=saved_secrets(c, 2), **kw)
        every = dict.fromkeys(DEEP, "ok")
        return demo.expect(before == after == 0 and vb == va == every,
                           "every check ok, the five deep ones included; exit code 0, before and after the"
                           " key generation")


def wrong_coordinator_identity() -> bool:
    from shutter_governance_protocol.core.authz import Signer

    with demo.keyper_set() as c:
        other = Signer.generate().identity
        names = {c.coordinator.identity: "<coordinator address>", other: "<another address>"}
        print("  keyper 2 restarts trusting another coordinator's address, as with a wrong")
        print("  COORDINATOR_IDENTITY in its container")
        c.restart(2, coordinator_identity=other)
        default, _ = demo.run_check(c, 2, "keyper 2, the default check, from outside:")
        secrets = saved_secrets(c, 2)
        given, vg = run_deep(c, 2, "keyper 2, the deep check, given the address the admin gave out:",
                             trusted=other, given=c.coordinator.identity, names=names, secrets=secrets)
        alone, va = run_deep(c, 2, "keyper 2, the deep check without --coordinator:",
                             trusted=other, given=None, names=names, secrets=secrets)
        print("  without --coordinator the deep check can only show the address the keyper trusts,")
        print("  for the operator to compare with the one the admin gave out")
        return demo.expect(default == 0 and given == 1 and vg.get("coordinator") == "FAILED"
                           and alone == 0 and va.get("coordinator") == "ok",
                           "the default check reports ready (exit code 0); the deep check given the admin's"
                           " address fails 'coordinator' (exit code 1)")


# Each damaged file, and the deep check that names it.
DAMAGE = (("dkg_secrets.enc", "state-elections"),
          ("bootstrap_tokens.enc", "state-tokens"),
          ("encryption_key.enc", "state-key"))


def damaged_state() -> bool:
    ok = True
    for file, name in DAMAGE:
        with demo.keyper_set() as c:
            names = {c.coordinator.identity: "<coordinator address>"}
            demo.elected(c)
            secrets = saved_secrets(c, 2)
            path = c.state_dirs[2] / file
            path.write_bytes(path.read_bytes()[:20])
            print(f"  election registered, key generated, two ballots cast; then keyper 2's {file}")
            print("  is cut to its first 20 bytes on disk, while keyper 2 keeps running on what it")
            print("  loaded at start")
            code = health(c, 2)
            default, _ = demo.run_check(c, 2, "keyper 2, the default check, from outside:")
            deep, v = run_deep(c, 2, "keyper 2, the deep check:", trusted=c.coordinator.identity,
                               given=c.coordinator.identity, names=names, secrets=secrets)
            ok &= code == 200 and default == 0 and deep == 1 and v.get(name) == "FAILED"
            if file == "dkg_secrets.enc":
                c.restart(2)
                print("  keyper 2 restarts on the same folder: it cannot load its share")
                after, va = demo.run_check(c, 2, "keyper 2, the default check, after the restart:")
                ok &= after == 1 and va.get("elections") == "FAILED"
    return demo.expect(ok, "with /health 200 and the default check ready (exit code 0), the deep check fails"
                           " the damaged file's check (exit code 1); after a restart the share is gone and the"
                           " default check fails 'elections'")


STATES = {
    "ready": ("A ready keyper, checked from inside", ready),
    "wrong-coordinator-identity": ("A wrong coordinator identity", wrong_coordinator_identity),
    "damaged-state": ("A damaged state file under a running keyper", damaged_state),
}

# What the deep check makes of each state, as printed in the summary.
SUMMARY = {
    "ready": "ready, exit code 0",
    "wrong-coordinator-identity": "'coordinator' FAILED, exit code 1 (the default check: ready)",
    "damaged-state": "'state-*' FAILED, exit code 1 (/health 200, the default check: ready)",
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

    sys.addaudithook(demo._loopback_only)
    # The suite's HTTP client follows the proxy variables; the set stays on this machine.
    for name in ("no_proxy", "NO_PROXY"):
        os.environ[name] = "127.0.0.1,localhost"
    # The keypers' and the coordinator's own logs are M1's subject, not this demo's.
    logging.getLogger().addHandler(logging.NullHandler())
    sys.path.insert(0, str(demo.REPRO))

    print("The deep check against M1's local set of three keypers and a coordinator")
    print("each set is the suite's own keyper and coordinator code in one process, over 127.0.0.1,")
    print("with fresh test keys; nothing connects outside this machine. The deep check runs as its")
    print("own process with keyper 2's environment and state folder, as it would in keyper 2's")
    print("container: it reads the signing key and the state, and prints neither")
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
