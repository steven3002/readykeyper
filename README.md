# readykeyper

Readiness checks for the keypers of Shutter's Permanent Private Voting suite ([shutter-network/shutter-governance-protocol](https://github.com/shutter-network/shutter-governance-protocol)).

> **Status: in development.** The work is split into the milestones below, each defined in its own issue.

## The problem

A keyper's `/health` endpoint says whether the process is up. It does not say whether the keyper can do its part in a vote. Several failures pass `/health` and go unnoticed until key generation or the vote count fails:

- **A keyper restarts without its key share.** It keeps answering `/health` with `200`, and the vote count is abandoned when the count needs its share, as when a second keyper is also down.
- **One keyper of three loses its share.** The vote still completes on the remaining shares, and `/health` still answers `200`. Nothing raises an alarm: the coordinator logs warnings, and the keyper's `/status` shows it holds no election, so the lost redundancy can go unnoticed until another keyper fails.
- **The coordinator identity is wrong.** Nothing reports it until key generation fails.
- **The clock is about five minutes off.** The keyper does not finish bootstrapping.

Operators learn about these when a vote fails.

## What's here now

This repository holds the first milestone: a script that reproduces the four gaps above on a local set of three keypers and a coordinator, with the output of each saved. The checks themselves (the default check, the deep check and the restore test) are the next milestones and are not here yet; see [Milestones](#milestones).

## Prerequisites

- **Python 3.11 or later**, the voting suite's own minimum. The reproduction was run on Python 3.14.4.
- **The voting suite's code.** It is not published on PyPI, so `requirements.txt` installs it from GitHub at commit [`d3fadc5`](https://github.com/shutter-network/shutter-governance-protocol/tree/d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac), with its `keyper` extra. Git is not needed. The archive is pinned by commit, not by a byte hash: GitHub keeps a commit archive's files the same but may change its compression, which would break a hash.
- **The Python packages in [`requirements.txt`](requirements.txt)**, each pinned to the version the reproduction was run with: Flask, Werkzeug, requests, cryptography, the suite's BLS12-381 and Ethereum libraries, and what they depend on.

Installing needs access to GitHub and PyPI. Running the reproduction needs no network: everything talks over `127.0.0.1`, and the script refuses any connection it makes to another address. Fresh test keys are generated on every run, and the keypers' state lives in a temporary folder that is removed at the end.

## Reproduce the gaps

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python repro/reproduce_gaps.py
```

The run takes about 15 seconds. It prints what each reproduction did and saw, and ends with:

```
REPRODUCED      restart-without-share
REPRODUCED      lost-share-of-three
REPRODUCED      wrong-coordinator-identity
REPRODUCED      clock-skew
```

The exit code is `0` when every gap was reproduced and `1` when one was not. To run one gap, give its name, such as `python repro/reproduce_gaps.py clock-skew`. The output holds no key, port or path, so it can be compared line by line with the saved run:

```sh
python repro/reproduce_gaps.py | diff - repro/logs/all-gaps.log
```

[`repro/SETUP-NOTES.md`](repro/SETUP-NOTES.md) lists every snag I hit following the suite's docs.

## The four reproductions

Every set has three keypers, any two of which can decrypt, and runs an election with two ballots whose totals are `[6, 15, 0]`.

| Gap | What the run shows | Saved output |
|---|---|---|
| `restart-without-share` | Keyper 2 restarts on an empty state folder and keyper 3 is down at count time. Keyper 2 answers `/health` with `200`; the count ends `tally_abandoned`, no result is published, and no decryption share is published. | [log](repro/logs/restart-without-share.log) |
| `lost-share-of-three` | Keyper 2 restarts on an empty state folder. It answers `/health` with `200`; the count still ends `tallied` with `[6, 15, 0]`, on 2 decryption shares instead of 3. The coordinator logs keyper 2's errors as warnings; keyper 2's `/status` shows `bootstrapped=False` and no elections. | [log](repro/logs/lost-share-of-three.log) |
| `wrong-coordinator-identity` | Keyper 2 trusts another coordinator's address. It answers `/health` with `200`, refuses the bootstrap with `401`, and the key generation ends `dkg_failed` when voting opens. | [log](repro/logs/wrong-coordinator-identity.log) |
| `clock-skew` | Keyper 2's clock is 305 s ahead, then 305 s behind; the keyper accepts a bootstrap only within 300 s of its own clock. It answers `/health` with `200`, does not bootstrap, and the key generation ends `dkg_failed`. At 295 s it bootstraps and the key is generated. | [log](repro/logs/clock-skew.log) |

All four in one run: [`repro/logs/all-gaps.log`](repro/logs/all-gaps.log).

## How this reproduces it

The set is the voting suite's own keyper (`build_keyper_app`) and coordinator (`AutoDKG`) code, with its real cryptography, run in one process. Each keyper is served over HTTP on `127.0.0.1`, and the coordinator bootstraps them, runs the key generation and drives the count over those HTTP calls, as the suite's own tests do. Three things are test doubles: the data layer is the suite's in-memory adapter, taking one call at a time, eligibility is the suite's stub issuer, and the election's clock is moved by hand. The keypers write to the data layer directly, not through the coordinator's relay as in a deployment. A keyper's wall clock is shifted by standing in for the time source in the suite's bootstrap module. This is not the suite's container stack (no Docker, Postgres or chain, and no TLS), and it is not a mock of the keyper. [`repro/committee.py`](repro/committee.py) sets it up.

## Milestones

| | Milestone | Issue | |
|---|---|---|---|
| M1 | Reproduce the gaps on a local three-keyper set | #1 | **this release** |
| M2 | The default check, no secrets needed | #2 | coming |
| M3 | The deep check, inside the keyper container | #3 | coming |
| M4 | The restore test | #4 | coming |
| M5 | Install, docs and an operator checklist | #5 | coming |
| M6 | Feedback from operators | #6 | coming |
| M7 | Optional: a pointer from the suite's own operator docs | #7 | coming |

What the checks are planned to do (M2–M4), none of which is here yet:

- **Default mode, no secrets needed.** Run from outside the keyper, it checks the keyper's status, its announced key and address against the deployment's public API, its clock, and the elections it holds.
- **Deep mode.** Run inside the keyper's container with `--deep`, it also checks the coordinator identity, the stored state, and the key share for each election.
- **Restore test.** Proves that a restored keyper still holds the share the vote count needs, and that a bad restore is caught: an empty folder, a backup from before key generation, or a missing secrets file.
- **Read-only.** It writes nothing, prints no key, share or token, and connects only to the keyper and the public API.
- **Exit codes:** `0` ready, `1` not ready, `2` needs attention.

## Licence

[AGPL-3.0](LICENSE), the same licence as Shutter's voting suite.
