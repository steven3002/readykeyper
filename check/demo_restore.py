"""Run the restore test against M1's local set of three keypers: keyper 2 is killed and
restored, once from a good backup and three times from a bad one, and the deep check and
the vote count show which restores hold the share the count needs.

    python check/demo_restore.py               # all of them
    python check/demo_restore.py <restore> ...  # some of them, by name

The set is the one check/demo.py and check/demo_deep.py use: repro/committee.py,
unchanged, with the public API's read surface over the same data layer, fresh test keys,
and a temporary folder that is removed at the end. Each restore runs on its own set and
election: the key is generated and two ballots are cast, whose totals are [6, 15, 0].

Keyper 2 is then killed, and comes back on a restored state folder with its own signing
key, as a container restored onto a new volume does. Keyper 3 is down, so the count needs
keyper 2's share: any 2 of the 3 keypers can decrypt. The deep check runs against keyper 2
as check/demo_deep.py runs it, with keyper 2's environment and the restored folder, before
the count. After each run the demo makes sure the output holds neither the signing key nor
a saved share.

The output holds no key, port or path, so a run can be compared line by line with the
saved logs in check/logs/. The exit code is 0 when every restore gave the result written
next to it, 1 when one did not, and 2 when the run could not start.
"""

from __future__ import annotations

import sys

# The run writes nothing outside its temporary folder, bytecode caches included.
sys.dont_write_bytecode = True

import logging  # noqa: E402 — after the line above on purpose
import os  # noqa: E402
import shutil  # noqa: E402

import demo  # noqa: E402 — check/demo.py, beside this file
import demo_deep  # noqa: E402 — check/demo_deep.py, beside this file

COMMAND = "python check/demo_restore.py"


# -- the restores --------------------------------------------------------------- #

def _copy(c, name: str):
    """A copy of keyper 2's state folder as it is now, beside it in the set's folder."""
    return shutil.copytree(c.state_dirs[2], c.state_dirs[2].parent / name)


def _good(c, early):
    return _copy(c, "backup")


def _empty_folder(c, early):
    folder = c.state_dirs[2].parent / "empty"
    folder.mkdir()
    return folder


def _before_key_generation(c, early):
    return early


def _without_secrets_file(c, early):
    folder = _copy(c, "without-secrets")
    (folder / "dkg_secrets.enc").unlink()
    return folder


# Each restore: what it is, the folder keyper 2 comes back on, how that folder is made,
# and whether it holds the share.
RESTORES = {
    "good-restore": ("A good restore", "a backup of its folder taken after the key generation", _good, True),
    "empty-folder": ("A bad restore: an empty folder", "an empty folder, as on a new or wiped volume",
                     _empty_folder, False),
    "backup-before-key-generation": ("A bad restore: a backup from before key generation",
                                     "a backup of its folder taken before the election was registered",
                                     _before_key_generation, False),
    "without-secrets-file": ("A bad restore: a folder without the secrets file",
                             "a backup taken after the key generation, without dkg_secrets.enc",
                             _without_secrets_file, False),
}

# What the deep check and the count make of each restore, as printed in the summary.
SUMMARY = {
    "good-restore": "ready, exit code 0; the count is tallied, [6, 15, 0]",
    "empty-folder": "'elections' FAILED, exit code 1; the count is abandoned",
    "backup-before-key-generation": "'elections' FAILED, exit code 1; the count is abandoned",
    "without-secrets-file": "'elections' FAILED, exit code 1; the count is abandoned",
}


def run_restore(name: str) -> bool:
    _, what, make, good = RESTORES[name]
    with demo.keyper_set() as c:
        names = {c.coordinator.identity: "<coordinator address>"}
        early = _copy(c, "before-key-generation")
        eid = demo.elected(c)
        # Taken from keyper 2's own folder before the restore, so the share it lost is
        # looked for in the output too.
        secrets = demo_deep.saved_secrets(c, 2)
        folder = make(c, early)
        files = sorted(p.name for p in folder.iterdir())
        print(f"  election {int.from_bytes(eid, 'big')} registered, key generated, two ballots cast")
        print("  keyper 2 is killed; keyper 3 is down, so the count needs keyper 2's share")
        print(f"  keyper 2 comes back on {what}")
        print(f"  the restored folder holds: {', '.join(files) or 'nothing'}")
        c.stop(2)
        c.stop(3)
        c.state_dirs[2] = folder
        c.start(2)
        code, verdicts = demo_deep.run_deep(c, 2, "keyper 2, the deep check, after the restore:",
                                            trusted=c.coordinator.identity, given=c.coordinator.identity,
                                            names=names, secrets=secrets)
        outcome = c.tally(eid)
        totals, shares = c.totals(eid), c.decryption_shares(eid)
        print(f"  count (coordinator): {outcome}, totals {totals}, on {shares} decryption share(s)")
        if good:
            return demo.expect(code == 0 and verdicts == dict.fromkeys(demo_deep.DEEP, "ok")
                               and outcome == "tallied" and totals == [6, 15, 0] and shares == 2,
                               "the deep check reports ready (exit code 0), and the count is tallied on"
                               " the shares of keypers 1 and 2, [6, 15, 0]")
        return demo.expect(code == 1 and verdicts == {**dict.fromkeys(demo_deep.DEEP, "ok"), "elections": "FAILED"}
                           and outcome == "tally_abandoned" and totals is None,
                           "the deep check fails 'elections' (exit code 1), naming the share keyper 2"
                           " does not hold, and the count is abandoned with no result")


# -- the run ------------------------------------------------------------------ #

def main(argv: list[str]) -> int:
    wanted = argv or list(RESTORES)
    unknown = [name for name in wanted if name not in RESTORES]
    if unknown:
        print(f"unknown restore: {', '.join(unknown)}. Choose from: {', '.join(RESTORES)}", file=sys.stderr)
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

    print("The restore test against M1's local set of three keypers and a coordinator")
    print("each set is the suite's own keyper and coordinator code in one process, over 127.0.0.1,")
    print("with fresh test keys; nothing connects outside this machine. Keyper 2 is killed and")
    print("restored, and the deep check runs as its own process with keyper 2's environment and")
    print("restored folder, as it would in keyper 2's container, before the vote count")
    results = {}
    for name in wanted:
        title = RESTORES[name][0]
        print()
        print(f"== {title}")
        print(f"  command: {COMMAND} {name}")
        results[name] = run_restore(name)
    print()
    for name in wanted:
        print(f"{'AS EXPECTED' if results[name] else 'NOT AS EXPECTED':<16} {name:<29} {SUMMARY[name]}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
