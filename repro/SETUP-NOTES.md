# Setup notes

Every snag I hit standing up a local set of three keypers and a coordinator from the
voting suite's own docs and code, at commit
[`d3fadc5`](https://github.com/shutter-network/shutter-governance-protocol/tree/d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac),
and what I did about each one. Paths are in the suite unless they say otherwise.

## Installing the suite

1. **The suite is not on PyPI.** `https://pypi.org/pypi/shutter-governance-protocol/json`
   and the simple index both answer `404`. `requirements.txt` therefore installs it from
   GitHub, from the archive of one commit.

2. **The docs install every extra, from a clone with submodules.** README.md ("Install &
   test") and RUNNING.md (the start of the walkthrough) give
   `git clone --recurse-submodules` and `pip install -e '.[dev,db,chain,keyper]'`. A keyper
   and a coordinator need only the `keyper` extra (Flask, requests, cryptography); the run
   here was checked in a fresh virtual environment with nothing else. The submodules hold
   the Foundry contract libraries. A commit archive leaves `contracts/lib/` empty, and the
   Python package still installs and runs.

3. **Python version.** `pyproject.toml` asks for Python 3.11 or later, and the suite's
   `Dockerfile` uses `python:3.13-slim`. I ran the reproduction on Python 3.14.4. Every
   pinned package has a binary wheel for 3.11, 3.12, 3.13 and 3.14 on Linux x86-64, but I
   ran it only on 3.14.4.

## Standing up the set

4. **The docs only stand keypers up in containers.** RUNNING.md's walkthrough generates
   environment files with `scripts/gen_deploy_env.py`, starts each keyper with Docker
   Compose, and then a Postgres or Anvil stack. Nothing there runs a keyper without them.
   RUNNING.md also says the `pytest` suite is "the integration test across all three
   backends — in-memory, Postgres-over-HTTP, and blockchain-over-Anvil — including the
   multi-operator HTTP keyper path". So the set follows the suite's own tests:
   `tests/test_coordinator_tally.py` serves `build_keyper_app` with werkzeug's
   `make_server` on 127.0.0.1 and drives it with `AutoDKG`, and `committee.py` does the
   same.

5. **The test clock is not in the package.** The election clock is passed in (`clock=`),
   and the suite's tests use a `ManualClock` from `tests/conftest.py`, which is not
   installed with the package. `committee.py` has its own copy of that small class.

6. **The election id has to be known before registering.** The in-memory data layer
   numbers elections 1, 2, … and refuses a config whose `election_id` is not the next
   number (`adapters/memory.py`, `register_election`). The number is read from its
   counter, `_next_id`, before the config is signed.

7. **The bootstrap check does not use the election clock.** A keyper accepts the
   coordinator's bootstrap message only if its timestamp is within 300 s of the keyper's
   own clock. Both sides read the real time: `time.time()` in
   `services/keyper/keyper_bootstrap.py` (`NonceTracker`, `NONCE_WINDOW_S = 300`) and in
   `services/coordinator/dkg_coordinator.py` (the payload's `timestamp`). So a keyper's
   clock can only be moved by standing in for `time` in `keyper_bootstrap`. The three
   keypers share that module in one process, so the offset is kept per request thread,
   and is set only for the keyper whose clock is off.

8. **Key generation retries on the election clock.** After a failed try, the coordinator
   waits up to 300 s (`backoff_cap_s`) on the clock it was given. The reproduction moves
   that clock on 301 s between tries, until voting opens without a key and the election
   fails (`dkg_failed`). A real coordinator does the same over minutes of real time.

9. **The coordinator's HTTP client follows proxy variables.** The suite calls `requests`,
   which reads `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`. With a proxy set, calls between
   the coordinator and the keypers on 127.0.0.1 would go through the proxy. The script
   sets `NO_PROXY` for 127.0.0.1, and refuses any connection that does not go to
   loopback.

10. **werkzeug prints every request.** Without logging set up, werkzeug adds its own
    handler and writes a line per request to stderr. The script keeps the suite's
    warnings and errors and shows them in each reproduction's output instead.

## What the output shows that the docs do not say

11. **A keyper that lost its share raises no alarm.** When one keyper of
    three restarts on an empty state folder, the count still ends as `tallied` with the
    right totals. The coordinator logs two warnings, `op=aggregate keyper=2 status=error
    http=503` and `op=decrypt keyper=2 status=error http=503` (the keyper answers `503
    keyper not bootstrapped`), and nothing raises an alarm: the keyper answers `/health`
    with `200` (its `/status` shows no elections), and the result is the same as with all
    three.
