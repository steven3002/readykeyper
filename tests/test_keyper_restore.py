"""The restore test: a keyper of three is killed and restored, and the vote count needs its
share.

Each test runs one election on its own committee (tests/keyper_committee.py): the key is
generated and two ballots are cast, whose totals are [6, 15, 0]. Then keyper 2 is killed
and brought back on a restored state folder, with its own signing key and on its own port,
as a container restored onto a new volume comes back. Keyper 3 is down, so the count needs
keyper 2's share: any 2 of the 3 keypers can decrypt, and keyper 1 is the only other one
left.

Before the count, the deep check runs against keyper 2 as its operator runs it after a
restore, inside the container, with keyper 2's environment and the restored folder. Every
run goes through run_check, so it is also checked that the check wrote nothing, connected
only to the keyper and the API, and printed or sent no key, share or token, the restored
folders' own included.

A good restore holds the share: the check reports ready and the count is tallied. Each of
three bad restores leaves keyper 2 without the share: the check reports not ready and names
the missing share, and the count is abandoned.
"""

from __future__ import annotations

import pytest

from keyper_committee import T, Committee, lines, run_check

DEEP = ["status", "pubkey-sig", "address", "clock", "elections",
        "coordinator", "state-key", "state-elections", "state-tokens", "shares"]


@pytest.fixture
def committee(tmp_path):
    c = Committee(tmp_path)
    try:
        yield c
    finally:
        c.shutdown()
    # Each run was searched as it ended; search them all again with the secrets as they
    # stand now, whatever the test's result.
    c.check_no_secret_left()


def elect(c: Committee) -> bytes:
    """Register the election, generate its key and cast the two ballots."""
    eid = c.register()
    c.run_dkg(eid)
    c.vote(eid)
    return eid


def restore(c: Committee, folder) -> None:
    """Kill keypers 2 and 3, and start keyper 2 again on ``folder`` with its own signing
    key. Keyper 3 stays down."""
    c.stop(2)
    c.stop(3)
    c.start(2, state_dir=folder)


def deep(c: Committee):
    """The deep check of keyper 2, with its container's environment: the state folder is
    the one keyper 2 now runs on."""
    return run_check("--deep", "--url", c.urls[2], "--coordinator", "0x" + c.coordinator.identity.hex(),
                     hidden=c.secrets(), env=c.container_env(2))


def test_good_restore_still_counts(committee):
    c = committee
    eid = elect(c)
    backup = c.copy_state(2, "backup")
    restore(c, backup)

    proc = deep(c)
    assert proc.returncode == 0, proc.stdout
    assert lines(proc) == dict.fromkeys(DEEP, "ok")
    assert "1 saved share(s) match the committee keys the API publishes" in proc.stdout

    assert c.tally(eid) == "tallied"
    assert c.totals(eid) == [6, 15, 0]
    # Keypers 1 and 2 are the only ones up, so the result rests on keyper 2's share.
    assert c.decryption_shares(eid) == T


def _empty_folder(c: Committee, early):
    folder = c.tmp / "empty"
    folder.mkdir()
    return folder


def _backup_from_before_key_generation(c: Committee, early):
    return early


def _without_the_secrets_file(c: Committee, early):
    folder = c.copy_state(2, "without-secrets")
    (folder / "dkg_secrets.enc").unlink()
    return folder


# Each bad restore, the files keyper 2 starts on, whether it is still bootstrapped, and how
# many decryption shares the abandoned count collected. Without tokens keyper 2 refuses the
# coordinator's aggregate call, so the count stops before any share is asked for; with its
# tokens but no share it takes part in the aggregate and then refuses to decrypt, and only
# keyper 1's share is published.
BAD_RESTORES = {
    "empty folder": (_empty_folder, [], False, 0),
    "backup from before key generation": (_backup_from_before_key_generation, ["encryption_key.enc"], False, 0),
    "without the secrets file": (_without_the_secrets_file, ["bootstrap_tokens.enc", "encryption_key.enc"],
                                 True, 1),
}


@pytest.mark.parametrize("bad", list(BAD_RESTORES))
def test_bad_restore_is_caught_and_the_count_is_abandoned(committee, bad):
    c = committee
    make, files, bootstrapped, shares = BAD_RESTORES[bad]
    # A backup taken after keyper 2 first started and before the election was registered.
    early = c.copy_state(2, "before-key-generation")
    eid = elect(c)
    folder = make(c, early)
    assert sorted(p.name for p in folder.iterdir()) == files
    restore(c, folder)

    proc = deep(c)
    assert proc.returncode == 1, proc.stdout
    # The keyper started on the restored folder, so the folder agrees with /status and the
    # state checks pass. What is wrong is that the share the API expects is not there.
    assert lines(proc) == {**dict.fromkeys(DEEP, "ok"), "elections": "FAILED"}
    assert f"FAILED   elections        MISSING 0x{eid.hex()}: the API expects a share this keyper" \
           " does not hold" in proc.stdout
    assert "dkg_secrets.enc holds the 0 election(s) /status lists" in proc.stdout
    assert f"bootstrapped={str(bootstrapped).lower()}" in proc.stdout
    assert "RESULT: NOT READY, 1 FAILED" in proc.stdout

    assert c.tally(eid) == "tally_abandoned"
    assert c.totals(eid) is None
    assert c.decryption_shares(eid) == shares


def test_issue8_tokens_only_loss_is_flagged_and_the_count_is_abandoned(committee):
    """Issue #8: a keyper restored from a backup missing only bootstrap_tokens.enc still holds
    its share but reports bootstrapped=false. This is distinct from the bad restores above,
    which lose the share: here the share is present, so the deep check WARNs "not bootstrapped"
    (exit code 2) rather than failing 'elections'. On the pre-fix suite the coordinator
    re-admits a keyper only on a 401, never on the 503 this keyper returns, so a count that
    needs its share is abandoned with no result, while /status still answers. See
    repro/reproduce_issue8.py for the same scenario run against the fixed suite as well."""
    c = committee
    eid = elect(c)
    folder = c.copy_state(2, "without-tokens")
    (folder / "bootstrap_tokens.enc").unlink()
    assert sorted(p.name for p in folder.iterdir()) == ["dkg_secrets.enc", "encryption_key.enc"]
    restore(c, folder)

    assert c.status(2)["bootstrapped"] is False

    proc = deep(c)
    # Not a pass, but nothing FAILED: the share is there; what is missing is the bootstrap.
    assert proc.returncode == 2, proc.stdout
    assert lines(proc) == {**dict.fromkeys(DEEP, "ok"), "elections": "WARN"}
    assert "1 saved share(s) match the committee keys the API publishes" in proc.stdout
    assert "not bootstrapped: the coordinator must install tokens again before this keyper" in proc.stdout
    assert "RESULT: NOT A PASS" in proc.stdout

    # The fault: the keyper is never re-bootstrapped, so the count it is needed for is abandoned.
    assert c.tally(eid) == "tally_abandoned"
    assert c.totals(eid) is None
    assert c.decryption_shares(eid) == 0
    assert c.status(2)["bootstrapped"] is False
