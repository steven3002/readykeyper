# readykeyper

Readiness checks for the keypers of Shutter's Permanent Private Voting suite ([shutter-network/shutter-governance-protocol](https://github.com/shutter-network/shutter-governance-protocol)).

A Shutter vote is only counted when enough keypers hand over their decryption shares as the count runs. The catch: a keyper can be running, answer `/health` with `200`, and still be silently unable to do that — and if too many keypers are in that state at once, the count is abandoned even though the shares exist. readykeyper is built to catch that before it costs a vote: it checks whether a keyper is **ready to help count a vote**, not just whether it is up, and surfaces the silent failures `/health` cannot see — before a vote needs the keyper, while there is still time to put it right.

These failures are real, not hypothetical. readykeyper's own readiness checks turned up one in the live voting suite — [a keyper that keeps its share but loses a single credential file](https://github.com/shutter-network/shutter-governance-protocol/issues/8) comes back looking completely healthy, yet is silently dropped from every count that needs it. Ordinary monitoring shows nothing; the deep check flags it in one line. For anyone running a keyper, that is the difference this tool is built to make: between a keyper that looks fine and one that can actually count the vote.

> **Status: in development.** The work is split into the milestones below, each defined in its own issue.

- [The problem](#the-problem)
- [What's here now](#whats-here-now)
- [Install](#install)
- [Check a keyper](#check-a-keyper)
- [Check a keyper from inside its container](#check-a-keyper-from-inside-its-container)
- [What each result means](#what-each-result-means)
- [Operator checklist](#operator-checklist)
- [Install and run it for the first time](#install-and-run-it-for-the-first-time)
- [The check against the local set](#the-check-against-the-local-set)
- [The deep check against the local set](#the-deep-check-against-the-local-set)
- [Run the restore test](#run-the-restore-test)
- [Run the tests](#run-the-tests)
- [Reproduce the gaps](#reproduce-the-gaps)
- [Reproduce issue #8 yourself](#reproduce-issue-8-yourself)
- [Milestones](#milestones)
- [Licence](#licence)

## The problem

A keyper's `/health` endpoint says whether the process is up. It does not say whether the keyper can do its part in a vote. Several failures pass `/health` and go unnoticed until key generation or the vote count fails:

- **A keyper restarts without its key share.** It keeps answering `/health` with `200`, and the vote count is abandoned when the count needs its share, as when a second keyper is also down.
- **One keyper of three loses its share.** The vote still completes on the remaining shares, and `/health` still answers `200`. Nothing raises an alarm: the coordinator logs warnings, and the keyper's `/status` shows it holds no election, so the lost redundancy can go unnoticed until another keyper fails.
- **The coordinator identity is wrong.** Nothing reports it until key generation fails.
- **The clock is about five minutes off.** The keyper does not finish bootstrapping.

Operators learn about these when a vote fails.

## What's here now

- **The reproduction (M1).** [`repro/`](repro) reproduces the four gaps above on a local set of three keypers and a coordinator, with the output of each saved.
- **The default check (M2).** [`check/check_keyper.py`](check/check_keyper.py) checks a keyper from outside, with no secrets: its status, its announced key and address, its clock, and the elections it holds. [`check/demo.py`](check/demo.py) runs it against the local set from M1, and [`tests/`](tests) holds its tests.
- **The deep check (M3).** `check/check_keyper.py --deep` runs inside the keyper's container and also checks what only the keyper's own environment and saved state show: the coordinator identity it trusts, its three state files, and the key share it saved for each election. [`check/demo_deep.py`](check/demo_deep.py) runs it against the same local set.
- **The restore test (M4).** [`tests/test_keyper_restore.py`](tests/test_keyper_restore.py) kills one keyper of three and restores it, and shows that a good restore still holds the share the vote count needs and that three bad restores are caught by the check before the count is abandoned. [`check/demo_restore.py`](check/demo_restore.py) runs the same restores against the local set.
- **Install, docs and an operator checklist (M5).** [Install](#install) is one command. [What each result means](#what-each-result-means) lists every line the check can print, what it means and what to do about it, and the [operator checklist](#operator-checklist) says what to run before an election is registered, after a restart and after a restore. [`check/demo_install.py`](check/demo_install.py) installs it in a fresh copy of this repository and runs it for the first time.

From outside, the default check sees three of the four gaps: a keyper that lost its key share, in both forms, until the election's result is published; and a clock that is off, as the keyper's `Date` header shows it. It does not see a wrong coordinator identity. The deep check sees that one when it is given the coordinator address the admin gave out, and it sees a saved state file that would not load at the next restart while the keyper still runs on what it loaded. The restore test shows the deep check telling a restored keyper that holds its share from one that does not.

## Install

You need Python 3.11 or later, the voting suite's own minimum, and a copy of this repository:

```sh
git clone https://github.com/steven3002/readykeyper.git
cd readykeyper
```

Without Git, download and unpack [the archive of `main`](https://github.com/steven3002/readykeyper/archive/refs/heads/main.tar.gz) instead; it unpacks to `readykeyper-main`. Then, in the repository's folder, install it with one command:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

This makes a virtual environment in `.venv` and installs into it the packages [`requirements.txt`](requirements.txt) pins, at those versions and nothing else. Nothing is installed outside `.venv`; removing the folder removes the install. The commands below are written with `python`: run `. .venv/bin/activate` once in each new shell, or write `.venv/bin/python` in its place.

- **Python 3.11 or newer** is required (the suite's floor). If this machine's `python3` is older, install a newer one and run it by name — `python3.11 -m venv .venv` (or `3.12`/`3.13`/`3.14`) — in place of `python3` in the command above.
- **On Debian and Ubuntu**, `python3 -m venv` needs the `python3-venv` package. Without it, the command stops and says to install it with `apt install python3.<minor>-venv`; do that, remove `.venv`, and run the command again.
- **No compiler is needed.** Every pinned package but the suite has a ready-built wheel for Python 3.11 to 3.14 on Linux (x86-64 and arm64) and macOS (arm64); the suite itself is pure Python and is built from its archive during the install.
- **The deep check needs no install on the keyper's host.** It runs on the keyper container's own Python and the suite's code its image holds; the host needs only `check/check_keyper.py` and Docker Compose. See [Check a keyper from inside its container](#check-a-keyper-from-inside-its-container).

What the install brings in:

- **The voting suite's code.** It is not published on PyPI, so `requirements.txt` installs it from GitHub at commit [`d3fadc5`](https://github.com/shutter-network/shutter-governance-protocol/tree/d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac), with its `keyper` extra. Git is not needed for it. The archive is pinned by commit, not by a byte hash: GitHub keeps a commit archive's files the same but may change its compression, which would break a hash.
- **The Python packages in [`requirements.txt`](requirements.txt)**, each pinned to the version the reproduction and the check were run with: Flask, Werkzeug, requests, cryptography, the suite's BLS12-381 and Ethereum libraries, pytest for the tests, and what they depend on. The reproduction, the check and its tests were run on Python 3.14.4.

Installing needs access to GitHub and PyPI. The check needs to reach the keyper and the public API, and nothing else. Running the reproduction, the demos or the tests needs no network, except for the install that `check/demo_install.py` runs: everything talks over `127.0.0.1`. The reproduction and the demo refuse any connection they make to another address, and a test fails if the check connects to any address but the two it was given. Fresh test keys are generated on every run, and the keypers' state lives in a temporary folder that is removed at the end (a failing test keeps its folder, so it can be looked at).

## Check a keyper

Run it from outside your network, against the keyper's public URL, with the URL of the deployment's public API and the keyper address you registered with the admin:

```sh
python check/check_keyper.py --url https://keyper.example.org \
    --api-url https://vote.example.org --address 0x<your keyper address>
```

Run it before the election is registered, after the key generation, and after any restart or restore. It reads the keyper's `GET /status` once and the public API's election records, and runs five checks:

| Check | What it checks |
|---|---|
| `status` | `GET /status` answers `200` with its five fields. |
| `pubkey-sig` | The announced encryption key's signature verifies against the address `/status` serves. The coordinator checks this signature before it bootstraps the keyper. |
| `address` | That address is the `--address` you registered. |
| `clock` | The answer's `Date` header is within 300 s of this machine's clock, the window in which the keyper accepts a bootstrap. |
| `elections` | `/status` lists every election the public API says this keyper must still hold a share for: a finalized key, this address in the committee, no result published yet. It also warns when such an election exists and the keyper is not bootstrapped. |

| Exit code | Meaning |
|---|---|
| `0` | Ready: every check ran and passed. |
| `1` | Not ready: a check failed. |
| `2` | Needs attention: nothing failed, but a check was skipped or warned, or the arguments were wrong. |

[What each result means](#what-each-result-means) lists every line the check can print and what to do about it.

It needs no secret and is read-only: it opens no key, state or env file, writes nothing, connects only to the two URLs given, ignores proxy settings, and does not follow redirects. Its output never holds a key, share or token. Each answer must arrive in full within `--deadline` seconds (default 30) and be at most `--max-bytes` long (default 8 MiB); `--timeout` (default 10) bounds each wait for data. `python check/check_keyper.py --help` lists the options.

What it cannot see from outside:

- **The coordinator identity** the keyper trusts. It is only in the keyper's environment, so a wrong one shows only when key generation fails. The deep check reads it.
- **Whether the saved state would load.** A lost share shows only once the keyper has restarted without it, and only until the election's result is published. The deep check reads the state files.
- **A clock offset the `Date` header does not carry.** The keyper stamps its answers and checks a bootstrap with the same clock, so the header shows its offset. Behind a proxy that sets its own `Date`, as nginx does by default, it is the proxy's clock that is checked.

## Check a keyper from inside its container

`--deep` runs the five checks above and five more that need the keyper's own environment and saved state, so it runs inside the keyper's container. The keyper's image does not hold the check, so `python3` reads it from standard input and nothing is copied into the container. With the suite's [`deploy/docker-compose.keyper.yml`](https://github.com/shutter-network/shutter-governance-protocol/blob/d3fadc57ae5dfaedf3a1d6a52a6bcd33ebaffcac/deploy/docker-compose.keyper.yml), from this repository's folder:

```sh
docker compose -f <path to>/docker-compose.keyper.yml --env-file <path to>/.env.keyper \
    exec -T keyper python3 - --deep --url http://localhost:<KEYPER_PORT> \
    --coordinator 0x<the coordinator address the admin gave you> < check/check_keyper.py
```

Under `--deep`, the API URL defaults to the keyper's own `SHUTTER_GOVERNANCE_PROTOCOL_API_URL` and the address to the one its signing key gives, so `--api-url` and `--address` are optional. `--coordinator` is optional too, but without it the `coordinator` check can only show the address the keyper trusts, for you to compare with the one the admin gave you. The check uses the suite's own code, which the keyper's image already holds. It was run against the suite at commit `d3fadc5`, not against a published image, which may hold another version.

| Check | What it checks |
|---|---|
| `coordinator` | `COORDINATOR_IDENTITY` is a 20-byte address, and the one given with `--coordinator`. The keyper refuses a bootstrap from any other coordinator. |
| `state-key` | `encryption_key.enc` decrypts with the keyper's state key, to the encryption key `/status` serves. |
| `state-elections` | `dkg_secrets.enc` decrypts, loads as the keyper loads it at start, and holds the elections `/status` lists. |
| `state-tokens` | `bootstrap_tokens.enc` is present and agrees with `bootstrapped` on `/status`. This shows the file is there, not that its tokens are current: a keyper can read as `bootstrapped` on an older restored file and still need the coordinator to re-admit it to a count. |
| `shares` | Each saved key share matches the committee key the public API publishes for this keyper in that election. |

The state folder is the keyper's own `KEYPER_STATE_DIR`, `/keyper-state` in the suite's compose file. The exit codes are the same as the default check's: `0` ready, `1` a check failed, `2` nothing failed but a check was skipped or warned, or the arguments were wrong.

`--deep` reads the signing key from the container's `KEYPER_SIGNING_KEY`, which it needs to decrypt the state files, and reads `COORDINATOR_IDENTITY`, `KEYPER_STATE_DIR` and `SHUTTER_GOVERNANCE_PROTOCOL_API_URL`. It opens the three state files read-only and writes nothing. Its output never holds a key, share or token, and it connects only to the keyper and the public API.

The keyper loads its state files only when it starts, so a damaged file does not show in `/health` or the default check until the next restart, when the keyper starts without what the file held: for `dkg_secrets.enc`, its key shares. Run `--deep` before a planned restart or upgrade, as well as after the key generation.

## What each result means

Each line of the output is one check's result: `ok`, `FAILED`, `WARN` or `skipped`, then the check's name and what it found. An `info` line shows whether the keyper is bootstrapped and how many elections it holds; it is not a check. The last line is the overall result, and the exit code goes with it:

| Last line | Exit code | What to do next |
|---|---|---|
| `RESULT: ready` | `0` | Nothing. Every check ran and passed. |
| `RESULT: NOT READY, <n> FAILED` | `1` | Fix each `FAILED` line, using the tables below, and run the check again before the next key generation or count. |
| `RESULT: NOT A PASS, nothing failed but <n> skipped or warned` | `2` | Read each `WARN` and `skipped` line. Something could not be checked or needs action, so the keyper has not been shown to be ready. |
| `usage: …` and `error: …`, with no `RESULT` line | `2` | The arguments were wrong, and nothing was checked. The error says which. |

When a check cannot run because another one failed first, it prints `skipped` with what it needs, such as `needs a valid /status`; fix the first failure.

### The default check

| Check | Line | What it means | What to do |
|---|---|---|---|
| `status` | `FAILED no answer from <url> (<error>)` | Nothing answered at the URL: the keyper is down, or the URL, its port, its DNS name, its TLS certificate or a firewall is wrong. The error is the kind of failure, such as `ConnectTimeout` or `SSLError`. | Make sure the container is running and `/health` answers on the keyper's host. Then check the URL: it must be the public URL you gave the admin, which the coordinator also uses, and the check must run from outside your network. |
| | `FAILED GET /status answered <code>, not 200` | Something answered, but it was not the keyper's status: a proxy's error page such as `502`, a wrong path (`404`), or a redirect, which the check reports rather than follows. | Fix the proxy in front of the keyper, or give the URL that answers `/status` itself. |
| | `FAILED GET /status did not answer with a JSON object`, or `FAILED /status is missing or mistypes: <fields>` | What answers is not this suite's keyper, or runs a version whose `/status` differs. | Check that the URL reaches your keyper, and which image it runs. The check was run against the suite at commit `d3fadc5`. |
| | `FAILED GET /status from <url>: the answer exceeded the <n>-second deadline (--deadline)` or `… the <n>-byte cap (--max-bytes)` | The answer was too slow or too long. A keyper's `/status` is short, well under the default cap of 8 MiB. | On a slow link, raise `--deadline`. A long answer is not a keyper's status: check the URL. |
| `pubkey-sig` | `FAILED encryptionPubkeySig does not verify against <address> (<error>); the coordinator will not bootstrap this keyper` | The keyper signs its encryption key with its signing key when it starts, so its own `/status` always verifies. What answers at the URL is not that keyper's `/status`, unchanged. The coordinator makes the same check before it bootstraps a keyper, so the key generation would fail. | Find out what answers at the URL: another service, or something in front of the keyper that changes or caches its answers. |
| `address` | `FAILED /status serves <address>, but --address is <address>` | The keyper runs with another signing key than the one whose address you registered, or the URL reaches another keyper. A keyper cannot take part in an election that lists another address. | Make sure `KEYPER_SIGNING_KEY` in your env file is the key of the registered address, then recreate the container (see [after a restart](#after-a-restart)). If the address you registered is the wrong one, tell the admin before the election is registered. |
| | `FAILED /status serves <address>, but the signing key is <address>` (`--deep` only) | `--url` does not reach the keyper in this container. | Give `http://localhost:<KEYPER_PORT>`, with the port from your env file. |
| | `skipped /status serves <address>; give --address to check it` (`--deep` only) | The signing key could not be read (see `signing-key` below), and no `--address` was given. | Fix `signing-key`, or give `--address`. |
| `clock` | `FAILED Date header is <±n> s from this machine's clock (limit 300 s); the keyper will refuse the coordinator's bootstrap` | The keyper's clock and the clock of the machine running the check are more than 300 s apart. The keyper refuses a bootstrap stamped further than that from its own clock, so the key generation fails. Behind a proxy that sets its own `Date`, the proxy host's clock is the one compared. | Make sure the machine running the check keeps the right time, then sync the keyper host's clock with NTP. On a host with systemd, `timedatectl` shows whether the clock is synchronized. |
| | `skipped the answer has no readable Date header` | Something in front of the keyper removed or changed the header. | Check the keyper host's clock by hand. |
| `elections` | `ok /status lists all 0 election(s) the API expects` | The public API expects no share from this address: normal before the first key generation. | If you expected an election, check that `--api-url` is the deployment's API and `--address` the address you registered. |
| | `FAILED MISSING 0x<election>: the API expects a share this keyper does not hold` | That election's key was generated with this keyper's share, and no result is published yet, but the keyper does not hold the share: it restarted or was restored without the state file that held it. If the count needs this share, it is abandoned. | Restore from a backup that holds the share — the newest one taken after that election's key generation — as in [after a restore](#after-a-restore), keeping the current folder aside. If no backup holds the share, it is lost: tell the admin, since the count now depends on the other keypers' shares. |
| | `FAILED cannot read the elections from the API (<error>)` | The URL given as the API did not answer as the suite's public API does. | Give the API base URL the admin gave you, with no path. Under `--deep`, the default is the keyper's own `SHUTTER_GOVERNANCE_PROTOCOL_API_URL`; if that one fails, the keyper cannot read its elections either. |
| | `WARN not bootstrapped: the coordinator must install tokens again before this keyper can take part in the tally` | The API expects a share from this keyper, and the keyper holds no bootstrap tokens: it restarted or was restored without `bootstrap_tokens.enc`. Without them it refuses the coordinator's calls, so the count does not get its share even when the keyper holds it. | Put back **only** `bootstrap_tokens.enc`, from the newest backup that holds it: stop the keyper, copy its current state folder aside, copy that one file into place, start the keyper and run `--deep` again. Do not replace the whole folder — that would overwrite a newer election's share in `dkg_secrets.enc`. If no backup has the file, tell the admin: in the suite at `d3fadc5` the coordinator re-bootstraps a keyper before a key generation, and during a count only when every committee member answers, so a count that needs this keyper's share can stay abandoned until then. Putting the file back lets the keyper bootstrap again; on its own it does not rejoin a count already under way, so if a count is under way, tell the admin either way. |

### The deep check

These run only with `--deep`, inside the keyper's container. The keyper reads its state files only when it starts, so a `state-*` or `shares` failure usually means the files on disk are not what the keyper runs on, and the keyper would start without what they held. **Do not restart the keyper until they pass**: until then, what the files should hold is still in its memory.

| Check | Line | What it means | What to do |
|---|---|---|---|
| `signing-key` | `FAILED KEYPER_SIGNING_KEY is not set here; --deep runs inside the keyper's container` | The check ran where the keyper's environment is not: on the host, or in another container. The `state-*` and `shares` checks are then skipped. | Run it with the `docker compose … exec -T keyper` command [above](#check-a-keyper-from-inside-its-container). |
| | `FAILED KEYPER_SIGNING_KEY is not 32-byte hex` | The key in the container does not parse as the keyper parses it. The check never prints it. | Check the `KEYPER_SIGNING_KEY` line in your env file. |
| `coordinator` | `ok COORDINATOR_IDENTITY is 0x…; compare it with the address the admin gave you, or pass --coordinator` | The address is well formed, but was not compared with anything. | Compare it yourself, or run again with `--coordinator`. |
| | `FAILED COORDINATOR_IDENTITY is 0x…, but --coordinator is 0x…; the keyper will refuse the coordinator's bootstrap` | The keyper trusts another coordinator than the admin's, so the key generation fails. | Set `COORDINATOR_IDENTITY` in your env file to the admin's address and recreate the container (see [after a restart](#after-a-restart)). |
| | `FAILED COORDINATOR_IDENTITY is not set here`, or `… is not a 20-byte hex address (0x + 40 hex); no bootstrap can verify against it` | The keyper cannot verify any bootstrap. | As above. |
| `state-key` | `FAILED encryption_key.enc: missing; the keyper writes it at start, so <folder> is not the folder it uses` | The keyper writes this file when it first starts, so either the check read another folder than the keyper's, or the file was removed since. | Check `KEYPER_STATE_DIR` and the volume the container mounts. If the file was removed, put it back from a backup: at its next start, the keyper would make a new encryption key. |
| | `FAILED encryption_key.enc: does not decrypt with this keyper's key` | The file was written under another signing key: a folder from another keyper, or the signing key has changed. | Use this keyper's own folder and its own signing key. |
| | `FAILED encryption_key.enc: holds another key than the one /status serves, so the keyper is not using this folder`, or `… does not hold an X25519 key` | The file was replaced or damaged after the keyper started, or the folder is not the keyper's. | As above; put back a good copy from a backup before the next restart. |
| `state-elections` | `FAILED dkg_secrets.enc: decrypts but does not load; the keyper would start without some or all of its shares` | The file holding the key shares is damaged. The keyper still holds its shares in memory, and loses them at its next restart. | Put back a good copy from a backup taken after the latest key generation, and run `--deep` again before any restart. |
| | `FAILED dkg_secrets.enc: holds <n> election(s), but /status lists <m>; the keyper did not load this folder` | The file does not hold what the keyper loaded: another folder, or a file replaced since. | As for `state-key`. |
| `state-tokens` | `FAILED bootstrap_tokens.enc: has no tokens, but /status says bootstrapped=true; …`, or `… holds tokens, but /status says bootstrapped=false; …` | The file does not hold what the keyper loaded. With no tokens on disk, the keyper comes back not bootstrapped at its next restart (see the `WARN` above). | As for `state-key`. |
| `state-key`, `state-elections`, `state-tokens` | `FAILED <file>: cannot read it (<error>)`, or `FAILED <file>: does not decrypt with this keyper's key` | The check, which runs as the container's user, cannot read the file; or the file was written under another signing key. | Fix the file's owner, or use this keyper's own folder and key. |
| `shares` | `FAILED dkg_secrets.enc: the share for 0x<election> does not match the committee key the API publishes` | The saved share is not the one this keyper contributed to that election's key, so it cannot help decrypt the count. | Restore from the newest backup that holds the right share, taken after that election's key generation, keeping the current folder aside (as in [after a restore](#after-a-restore)). If none holds the right share, tell the admin. |
| | `skipped needs a loadable dkg_secrets.enc and the API's elections` | Another line failed first. | Fix that one. |

## Operator checklist

Each step's command is one of the two [above](#check-a-keyper): the **default check** runs from outside your network against your public URL, and the **deep check** runs inside the keyper's container with `--coordinator` set to the address the admin gave you. Run both from this repository's folder. A step is done when the last line is `RESULT: ready` (exit code `0`). If it is not, look the line up in [What each result means](#what-each-result-means), fix it, and run the step again.

### Before an election is registered

1. **The default check.** Ready shows that the keyper answers at the URL the coordinator will use, that its announced encryption key is signed by the address you registered, and that its clock is within the 300 s the bootstrap allows. `bootstrapped=false` on the `info` line is normal before the first election.
2. **The deep check, with `--coordinator`.** Ready shows that the keyper trusts the admin's coordinator, which is the one gap the default check cannot see, and that its state folder is the one it uses and loads.
3. **Once the key is generated,** run the deep check again: `elections` and `shares` now cover the new election. Then back up the whole state folder, all three files: a backup taken now is the one a restore needs.

### After a restart

This covers a planned restart or upgrade, a host reboot, and a restart after a crash. To change the keyper's settings, edit your env file and recreate the container with `docker compose -f <path to>/docker-compose.keyper.yml --env-file <path to>/.env.keyper up -d`: `docker compose restart` does not apply a changed setting.

1. **Before a planned restart, the deep check.** Restart only once it is ready: the keyper loads its state files only when it starts, so a damaged file is lost at the restart.
2. **After the restart, the deep check.** Ready shows that the keyper came back on its own state folder, that it is bootstrapped again from its saved tokens, that it holds every election the public API expects a share for, and that each saved share matches the published committee key.
   - `elections` `FAILED MISSING`: the keyper lost a share in the restart. Restore it as below.
   - `WARN not bootstrapped`: the keyper lost its tokens, and the count will not get its share. Put `bootstrap_tokens.enc` back on its own as in the [result table](#what-each-result-means) — not the whole folder — or tell the admin.
3. **The default check,** to see that the keyper still answers at its public URL with the right clock.

### After a restore

A restore puts a backup of the state folder back on the host: stop the keyper, move the folder `KEYPER_STATE_DIR_HOST` names in your env file (`../keyper-state` by default) aside — do not delete it — put the **newest** backup's three files in its place, and start it with `docker compose … up -d`. Keep the folder you moved aside until the deep check below is ready, so nothing is lost if the backup turns out to be from before a later key generation.

1. **The deep check, with `--coordinator`.** Only ready shows that the restored keyper holds the share the count needs: `elections` finds every election the public API expects, and `shares` finds each saved share matching the committee key. The [restore test](#run-the-restore-test) shows the difference: after a good restore the check is ready and the count is tallied, and after an empty folder, a backup from before the key generation, or a backup without `dkg_secrets.enc`, `elections` fails with `MISSING` and the count is abandoned.
   - `elections` `FAILED MISSING`: the backup does not hold that election's share. Use a backup taken after that election's key generation.
   - `WARN not bootstrapped`, exit code `2`: the restored folder has no `bootstrap_tokens.enc`. The keyper holds its share, but the count will not get it. Put that one file back from the newest backup that has it, keeping the current folder aside, as in the `WARN not bootstrapped` row of [what each result means](#what-each-result-means); if none has it, tell the admin.
2. **The default check,** to see that the restored keyper answers at its public URL.

## Install and run it for the first time

[`check/demo_install.py`](check/demo_install.py) follows the [install](#install) as on a machine where nothing was installed before. It copies this repository's files to a fresh folder and runs the install command from this README there, with an empty home folder, so with no pip cache or pip configuration; it stops if this README no longer gives that command. It then makes sure that what was installed is exactly what `requirements.txt` pins, and runs the check for the first time with the new environment's Python, against a ready keyper of the local set from M1 (`python check/demo.py ready`). It needs only Python's standard library, so it runs with `python3` before anything is installed:

```sh
python3 check/demo_install.py
```

The install needs access to GitHub and PyPI; the first run needs no network. The run took 30 seconds here, most of it the install; it removes its folder at the end, and ends with:

```
AS EXPECTED      install                     the packages requirements.txt pins, and nothing else
AS EXPECTED      first-run                   ready, exit code 0
```

The exit code is `0` when both gave the result above, `1` when one did not, and `2` when the run could not start. The output holds no key, port or path, so it can be compared with the [saved run](check/logs/install.log); as with the other demos, a `clock` line can differ by a second:

```sh
python3 check/demo_install.py | diff - check/logs/install.log
```

## The check against the local set

[`check/demo.py`](check/demo.py) runs the check against the local set from M1 ([`repro/committee.py`](repro/committee.py), unchanged), with the public API's read surface served over the same data layer. It checks a ready keyper, then a keyper in each of M1's four states:

```sh
python check/demo.py
```

The run takes about 20 seconds and ends with:

```
AS EXPECTED      ready                       ready, exit code 0
AS EXPECTED      restart-without-share       'elections' FAILED, exit code 1
AS EXPECTED      lost-share-of-three         'elections' FAILED until the result is published, exit code 1
AS EXPECTED      wrong-coordinator-identity  not seen: ready, exit code 0 (needs the deep check)
AS EXPECTED      clock-skew                  'clock' FAILED at 305 s either way, exit code 1
```

| State | What the check reports | Saved output |
|---|---|---|
| `ready` | Every check passes, before and after the key generation. | [log](check/logs/ready.log) |
| `restart-without-share` | Keyper 2 fails `elections`: the API expects its share and `/status` lists no election. It also warns that keyper 2 is not bootstrapped. Keyper 3, which is down, fails `status`. | [log](check/logs/restart-without-share.log) |
| `lost-share-of-three` | Keyper 2 fails `elections` before the count. Once the count has tallied on the two other shares and the result is published, the API expects no share and the check passes. | [log](check/logs/lost-share-of-three.log) |
| `wrong-coordinator-identity` | Every check passes, before and after the failed key generation. The default check cannot see this gap. | [log](check/logs/wrong-coordinator-identity.log) |
| `clock-skew` | Keyper 2 fails `clock` at 305 s ahead and 305 s behind, and passes at 295 s. M1's set shifts only the clock the keyper's bootstrap check reads, so the demo shifts keyper 2's `Date` header by the same amount, as a host whose clock is off does. Without that, the check passes, which the log also shows. | [log](check/logs/clock-skew.log) |

The exit code is `0` when every state gave the result above and `1` when one did not. To run one state, give its name, such as `python check/demo.py clock-skew`. The output holds no key, port or path, so it can be compared with the saved run; a `clock` line can differ by a second:

```sh
python check/demo.py | diff - check/logs/all.log
```

## The deep check against the local set

[`check/demo_deep.py`](check/demo_deep.py) runs the deep check against the same local set. It runs as its own process with keyper 2's environment (its signing key, its coordinator identity, the API URL and its state folder), as it would inside keyper 2's container, and reads the check from standard input, as the command above does. After each run, the demo makes sure the output holds neither the signing key nor a saved share.

```sh
python check/demo_deep.py
```

The run takes about 20 seconds and ends with:

```
AS EXPECTED      ready                       ready, exit code 0
AS EXPECTED      wrong-coordinator-identity  'coordinator' FAILED, exit code 1 (the default check: ready)
AS EXPECTED      damaged-state               'state-*' FAILED, exit code 1 (/health 200, the default check: ready)
```

| State | What the checks report | Saved output |
|---|---|---|
| `ready` | Every check passes, the five deep ones included, before and after the key generation. | [log](check/logs/deep-ready.log) |
| `wrong-coordinator-identity` | Keyper 2 trusts another coordinator. The default check reports ready. Given the admin's address with `--coordinator`, the deep check fails `coordinator`. Without `--coordinator` it shows the address keyper 2 trusts and passes. | [log](check/logs/deep-wrong-coordinator-identity.log) |
| `damaged-state` | One of keyper 2's state files is cut short on disk while it keeps running: `dkg_secrets.enc`, then `bootstrap_tokens.enc`, then `encryption_key.enc`, each in a fresh set. Each time `/health` answers `200` and the default check reports ready, and the deep check fails `state-elections`, `state-tokens` or `state-key`. After a restart on the damaged `dkg_secrets.enc`, keyper 2 has lost its share and the default check fails `elections`. | [log](check/logs/deep-damaged-state.log) |

As with the default demo, the exit code is `0` when every state gave the result above, one state can be run by name, and a run can be compared with the saved one: `python check/demo_deep.py | diff - check/logs/deep-all.log`.

## Run the restore test

The restore test asks whether a keyper restored from a backup still holds the share the vote count needs, and whether the check tells a good restore from a bad one before the count does. It is part of the tests:

```sh
python -m pytest tests/test_keyper_restore.py
```

Each of its four tests runs its own election on three keypers, any two of which can decrypt, with two ballots whose totals are `[6, 15, 0]`. Keyper 2 is then killed and comes back on a restored state folder, with its own signing key and on its own port, as a container restored onto a new volume does. Keyper 3 is down, so the count needs keyper 2's share. Before the count, the deep check runs with keyper 2's environment and the restored folder, as it would after a restore inside keyper 2's container.

| Restore | The restored folder holds | The deep check | The count |
|---|---|---|---|
| A backup taken after the key generation | all three state files | ready, exit code `0`: every check passes and the saved share matches the committee key | `tallied`, `[6, 15, 0]`, on the decryption shares of keypers 1 and 2 |
| An empty folder | nothing | not ready, exit code `1`: `elections` fails, `MISSING` the election, and warns that keyper 2 is not bootstrapped | `tally_abandoned`, no result, 0 shares |
| A backup from before key generation | `encryption_key.enc` | not ready, exit code `1`, as for an empty folder | `tally_abandoned`, no result, 0 shares |
| A backup without the secrets file, `dkg_secrets.enc` | `encryption_key.enc`, `bootstrap_tokens.enc` | not ready, exit code `1`: `elections` fails, `MISSING` the election | `tally_abandoned`, no result, 1 share (keyper 1's) |

In each bad restore it is `elections` that fails, not a `state-*` check. The keyper started on the restored folder, so the folder agrees with what `/status` serves; what is wrong is that the public API expects a share for the election and neither the folder nor `/status` holds one. As in every test, each run of the check is searched for each key, share and token, the restored folders' own included.

The count is abandoned in all three bad restores, but for two different reasons. The empty folder and the pre-key-generation backup hold no bootstrap tokens either, so keyper 2 does not bootstrap and the count ends before its share is asked for: no decryption shares are published. Only the backup without the secrets file leaves keyper 2 bootstrapped but without its share, so the count asks keyper 2, does not get a share, and ends on the one share left — which is what shows that the count needs the restored share.

[`check/demo_restore.py`](check/demo_restore.py) runs the same four restores against M1's local set and prints what the deep check printed and how the count ended:

```sh
python check/demo_restore.py
```

The run takes about 15 seconds and ends with:

```
AS EXPECTED      good-restore                  ready, exit code 0; the count is tallied, [6, 15, 0]
AS EXPECTED      empty-folder                  'elections' FAILED, exit code 1; the count is abandoned
AS EXPECTED      backup-before-key-generation  'elections' FAILED, exit code 1; the count is abandoned
AS EXPECTED      without-secrets-file          'elections' FAILED, exit code 1; the count is abandoned
```

The saved output of each restore: [`good-restore`](check/logs/restore-good-restore.log), [`empty-folder`](check/logs/restore-empty-folder.log), [`backup-before-key-generation`](check/logs/restore-backup-before-key-generation.log) and [`without-secrets-file`](check/logs/restore-without-secrets-file.log). As with the other demos, the exit code is `0` when every restore gave the result above, one restore can be run by name, and a run can be compared with the saved one: `python check/demo_restore.py | diff - check/logs/restore-all.log`.

## Run the tests

```sh
python -m pytest
```

The 117 tests take about three minutes. They run the check in its own process against keypers built from the suite's code on `127.0.0.1` ([`tests/keyper_committee.py`](tests/keyper_committee.py)) and stand-ins that answer badly. Each check has a test that fails on a broken keyper, and the ready keyper passes every check. A `--deep` run gets the keyper's environment and state folder, as in its container, and the deep tests damage the state files under a running keyper. Every run of the check is searched for each test key, share and token, in hex, decimal and base64, in what it printed, what it sent, and what any server received from it, and fails if it wrote a file or connected to any other address. A default run also fails if it read the signing key. An audited `--deep` run must open only the three state files and, of the keyper's own variables, read only the four it needs.

## Reproduce the gaps

```sh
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

## Reproduce issue #8 yourself

[Issue #8](https://github.com/shutter-network/shutter-governance-protocol/issues/8) first surfaced from this check. A keyper restored from a backup that is missing only `bootstrap_tokens.enc` still holds its decryption share but reports `bootstrapped=false`, so on the pre-fix suite the coordinator never re-admits it and a count that needs its share is abandoned — while the keyper still answers `/health` with `200`. The deep check surfaces it before the count: the share is present (`shares: ok`) yet it `WARN`s "not bootstrapped" (exit code `2`).

One command stands up a local three-keyper set and a coordinator from the suite's own code, holds an election, restores keyper 2 that way with another keyper down, runs the deep check, and runs the count:

```sh
bash repro/verify_issue8.sh
```

It installs the suite at the pre-fix commit `d3fadc5` (the commit `requirements.txt` pins) into a throwaway virtual environment and runs [`repro/reproduce_issue8.py`](repro/reproduce_issue8.py). The output holds no key, port or path, so it can be compared with the saved run, [`repro/logs/issue-8-tokens-only-loss.log`](repro/logs/issue-8-tokens-only-loss.log).

To see it before and after the fix, side by side:

```sh
bash repro/compare_issue8.sh
```

This runs the same reproduction against the pre-fix commit `d3fadc5` and the fixed commit `a612db8` (the suite's `main` after [PR #7](https://github.com/shutter-network/shutter-governance-protocol/pull/7) and its follow-ups). The deep check flags the keyper in both — the share is there but it is not bootstrapped — so what changes is the coordinator: on the pre-fix code the count is `tally_abandoned`, and on the fixed code the coordinator re-installs the keyper's token and the count is `tallied` with `[6, 15, 0]`.

[`tests/test_keyper_restore.py`](tests/test_keyper_restore.py) asserts this on every CI run, on the pinned pre-fix suite.

## Milestones

| | Milestone | Issue | |
|---|---|---|---|
| M1 | Reproduce the gaps on a local three-keyper set | #1 | done |
| M2 | The default check, no secrets needed | #2 | done |
| M3 | The deep check, inside the keyper container | #3 | done |
| M4 | The restore test | #4 | done |
| M5 | Install, docs and an operator checklist | #5 | **this release** |
| M6 | Feedback from operators | #6 | coming |
| M7 | Optional: a pointer from the suite's own operator docs | #7 | coming |

The checks:

- **Default mode, no secrets needed (here now).** Run from outside the keyper, it checks the keyper's status, its announced key and address against the deployment's public API, its clock, and the elections it holds. See [Check a keyper](#check-a-keyper).
- **Deep mode (here now).** Run inside the keyper's container with `--deep`, it also checks the coordinator identity, the stored state, and the key share for each election. See [Check a keyper from inside its container](#check-a-keyper-from-inside-its-container).
- **Restore test (here now).** Proves that a restored keyper still holds the share the vote count needs, and that a bad restore is caught: an empty folder, a backup from before key generation, or a missing secrets file. See [Run the restore test](#run-the-restore-test).
- **Install and operator docs (here now).** One install command, every result explained with what to do about it, and a checklist for before an election, after a restart and after a restore. See [Install](#install), [What each result means](#what-each-result-means) and [Operator checklist](#operator-checklist).
- **Read-only.** It writes nothing, prints no key, share or token, and connects only to the keyper and the public API. The default check reads no secret; the deep check reads the signing key and the state files inside the container, and prints neither.
- **Exit codes:** `0` ready, `1` not ready, `2` needs attention.

## Licence

[AGPL-3.0](LICENSE), the same licence as Shutter's voting suite.
