#!/usr/bin/env python3
"""Check that a keyper is ready to take part in an election.

`/health` only says the process is up. A keyper run with another signing key, pinned to
the wrong coordinator, or restarted without its shares still answers it; the first sign
is a failed DKG or an abandoned tally. This checks what the coordinator and the tally
need from the keyper, using the same code they use.

By default it needs no secret and opens no key, state or env file. Run it against the public URL you gave
the admin, from outside your network, before the election is registered, after the DKG,
and after any restart or restore:

    python3 check/check_keyper.py --url https://keyper.example.org \\
        --api-url https://vote.example.org --address 0x<your keyper address>

    status       GET /status answers 200 with its five fields
    pubkey-sig   encryptionPubkeySig verifies against the address /status serves
    address      that address is --address
    clock        the Date header is within 300 s of this machine's clock
    elections    /status lists every election the public API says this keyper holds a
                 share for: a finalized key, this address in the committee, no result yet

`--api-url` is the API base URL the keyper reads from (SHUTTER_GOVERNANCE_PROTOCOL_API_URL).
The clock is read from the answer's Date header, so behind a proxy that sets its own Date
it is the proxy's clock that is checked.

`--deep` also reads the keyper's saved state, and runs only inside the keyper's own
container, where the signing key already is. It takes the key from that environment
only, opens the state files read-only, and never prints a key, share or token. The
keyper's image does not hold this file, so python3 reads it from standard input and
nothing is copied into the container:

    docker compose -f deploy/docker-compose.keyper.yml --env-file deploy/.env.keyper \\
        exec -T keyper python3 - --deep --url http://localhost:<KEYPER_PORT> < check/check_keyper.py

    coordinator      COORDINATOR_IDENTITY is a 20-byte address (and is --coordinator)
    state-key        encryption_key.enc decrypts to the key /status serves
    state-elections  dkg_secrets.enc decrypts and holds the elections /status lists
    state-tokens     bootstrap_tokens.enc agrees with `bootstrapped` on /status
    shares           each saved share matches the committee key the API publishes for it

The default checks see a lost share only once the keyper has restarted without it. Run
`--deep` before a planned restart or upgrade: a file that will not load is lost for good
when the keyper restarts and saves its next DKG over it.

Every answer must arrive in full within --deadline seconds (default 30) and be at most
--max-bytes long (default 8 MiB); a slower or larger one fails its check.

Exit code: 0 every check ran and passed, 1 a check failed, 2 nothing failed but a check
was skipped or warned (or the arguments were wrong).
"""
import sys

# Read-only means no files at all, and that includes the bytecode cache of the modules
# imported below. This comes first for that reason, so the file has no __future__ import.
sys.dont_write_bytecode = True

import argparse  # noqa: E402
import email.utils  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import pathlib  # noqa: E402
import time  # noqa: E402

# The fields of the keyper's /status, which the coordinator reads before every DKG.
STATUS_FIELDS = {
    "address": str,
    "bootstrapped": bool,
    "encryptionPubkey": str,
    "encryptionPubkeySig": str,
    "elections": list,
}


def _hex_address(text: str) -> bytes:
    """Parse a 20-byte address the way the keyper parses COORDINATOR_IDENTITY."""
    raw = bytes.fromhex(text.removeprefix("0x"))
    if len(raw) != 20:
        raise ValueError("not 20 bytes")
    return raw


# requests refuses a timeout of 0 or less, nan or inf, and a socket one past about 9.2e9 s,
# each with a traceback. A day is far more than any answer needs.
MAX_TIMEOUT_S = 86400


def _timeout(text: str) -> float:
    """--timeout and --deadline: a number of seconds above 0 and at most MAX_TIMEOUT_S."""
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not 0 < value <= MAX_TIMEOUT_S:  # false for nan as well
        raise argparse.ArgumentTypeError(f"must be a number of seconds above 0 and at most {MAX_TIMEOUT_S}")
    return value


def _max_bytes(text: str) -> int:
    """--max-bytes: a whole number above 0."""
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError("must be a whole number of bytes above 0")
    return value


# The answers the check reads are small: with three keypers and three elections, /status is
# 533 bytes and the largest API answer 1774.
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
# The bounds every answer is read within, set from --deadline and --max-bytes.
LIMITS = {"deadline": 30.0, "max_bytes": DEFAULT_MAX_BYTES}


class LimitExceeded(Exception):
    """An answer took longer than --deadline or was longer than --max-bytes."""


def _bounded_send(send, request, kwargs: dict):
    """Send one request with ``send`` (requests' own) and read its whole answer within
    LIMITS, the way requests reads a body it is not asked to stream.

    --timeout bounds each wait for data, so a server that sends a little at a time can
    hold a read for as long as it likes. The request runs in a thread, and the caller waits
    for it at most the deadline. A late answer's read is then stopped with urllib3's
    shutdown(), which ends a read blocked in another thread. One still waiting
    for its headers has no answer to stop yet: the thread is left behind, and its
    connection closes when the read times out or the run ends.
    The body is counted as it comes, and a long one is closed at the cap.
    """
    import threading

    deadline, max_bytes = LIMITS["deadline"], LIMITS["max_bytes"]
    box: dict = {}

    def run() -> None:
        try:
            resp = box["resp"] = send(request, **{**kwargs, "stream": True})
            body = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                body += chunk
                if len(body) > max_bytes:
                    resp.close()
                    raise LimitExceeded(f"the answer exceeded the {max_bytes}-byte cap (--max-bytes)")
            # What requests' own non-streamed read keeps (Response.content).
            resp._content = bytes(body)
        except Exception as err:  # noqa: BLE001 — not handled here: raised again below
            box["error"] = err

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(deadline)
    if worker.is_alive():
        resp = box.get("resp")
        if resp is not None:
            try:
                resp.raw.shutdown()
            except (ValueError, RuntimeError, OSError):  # closed or released in the meantime
                pass
        raise LimitExceeded(f"the answer exceeded the {deadline:g}-second deadline (--deadline)")
    if "error" in box:
        raise box["error"]
    return box["resp"]


class Report:
    def __init__(self) -> None:
        self.failed = 0
        self.skipped = 0

    def ok(self, name: str, detail: str) -> None:
        print(f"  ok       {name:<16} {detail}")

    def fail(self, name: str, detail: str) -> None:
        self.failed += 1
        print(f"  FAILED   {name:<16} {detail}")

    def skip(self, name: str, detail: str) -> None:
        self.skipped += 1
        print(f"  skipped  {name:<16} {detail}")

    def warn(self, name: str, detail: str) -> None:
        self.skipped += 1
        print(f"  WARN     {name:<16} {detail}")


def _session():
    import requests
    from requests.adapters import HTTPAdapter

    class BoundedAdapter(HTTPAdapter):
        """requests' adapter, with each answer read in full within LIMITS (_bounded_send).
        Every request the session makes, a redirect too, goes through it."""

        def send(self, request, **kwargs):
            return _bounded_send(super().send, request, kwargs)

    session = requests.Session()
    for prefix in ("http://", "https://"):
        session.mount(prefix, BoundedAdapter())
    # Only the given URLs are contacted over HTTP: no proxy or netrc from the environment.
    session.trust_env = False
    return session


def fetch_status(url: str, timeout: float):
    """GET {url}/status once. Returns (response or None, error text, local send/receive times)."""
    import requests

    t0 = time.time()
    with _session() as session:
        try:
            # A redirect is reported as the answer it is, not followed.
            resp = session.get(url.rstrip("/") + "/status", timeout=timeout, allow_redirects=False)
        except requests.RequestException as err:
            return None, f"no answer from {url} ({type(err).__name__})", t0, time.time()
        except LimitExceeded as err:
            return None, f"GET /status from {url}: {err}", t0, time.time()
    return resp, None, t0, time.time()


def read_status(report: Report, resp, err):
    """The status check. Returns the /status body, or None."""
    if resp is None:
        report.fail("status", err)
        return None
    if resp.status_code != 200:
        report.fail("status", f"GET /status answered {resp.status_code}, not 200")
        return None
    try:
        body = resp.json()
    except (ValueError, RecursionError):  # not JSON, or nested deeper than the parser goes
        body = None
    if not isinstance(body, dict):
        report.fail("status", "GET /status did not answer with a JSON object")
        return None
    bad = [k for k, kind in STATUS_FIELDS.items() if not isinstance(body.get(k), kind)]
    if bad:
        report.fail("status", "/status is missing or mistypes: " + ", ".join(bad))
        return None
    report.ok("status", "GET /status answered 200 with its five fields")
    return body


def check_pubkey_sig(report: Report, body: dict) -> None:
    from shutter_governance_protocol.services.keyper.keyper_bootstrap import verify_encryption_pubkey

    try:
        verify_encryption_pubkey(body["address"], body["encryptionPubkey"], body["encryptionPubkeySig"])
    except Exception as e:  # noqa: BLE001 — any failure here is the coordinator's refusal too
        report.fail("pubkey-sig", f"encryptionPubkeySig does not verify against {body['address']}"
                    f" ({type(e).__name__}); the coordinator will not bootstrap this keyper")
    else:
        report.ok("pubkey-sig", f"encryptionPubkeySig verifies against {body['address']}")


def check_address(report: Report, body: dict, expected: dict[str, bytes]) -> None:
    served = body["address"].lower()
    if not expected:
        report.skip("address", f"/status serves {served}; give --address to check it")
        return
    wrong = [f"{src} is 0x{a.hex()}" for src, a in expected.items() if "0x" + a.hex() != served]
    if wrong:
        # The keyper answers 403 to the DKG round and tally calls of an election that lists
        # another address.
        report.fail("address", f"/status serves {served}, but " + "; ".join(wrong))
    else:
        report.ok("address", f"{served} matches {' and '.join(expected)}")


def check_clock(report: Report, resp, t0: float, t1: float, window_s: int) -> None:
    try:
        served_at = email.utils.parsedate_to_datetime(resp.headers.get("Date")).timestamp()
    except (TypeError, ValueError, OverflowError):  # missing, unparsable, or too far out
        report.skip("clock", "the answer has no readable Date header")
        return
    # Date has whole seconds, so the middle of its second is compared with the middle of
    # the request. Positive means the keyper's clock is ahead of this machine's.
    skew = served_at + 0.5 - (t0 + t1) / 2
    detail = f"Date header is {round(skew):+d} s from this machine's clock (limit {window_s} s)"
    if abs(skew) > window_s:
        report.fail("clock", detail + "; the keyper will refuse the coordinator's bootstrap")
    else:
        report.ok("clock", detail)


def expected_shares(api_url: str, address: bytes, timeout: float) -> dict[str, bytes]:
    """{election id hex: committee key} for every election the public API says this
    keyper must still hold a share for: not cancelled, a finalized key, this address in
    the committee, and no result published yet. Read the way the keyper reads."""
    from shutter_governance_protocol.adapters.db.client import HttpDataLayerClient
    from shutter_governance_protocol.services.keyper.keyper_server import resolve_read_url

    session = _session()
    session.max_redirects = 0  # a redirect is an error, not a request somewhere else
    dl = HttpDataLayerClient(resolve_read_url({"SHUTTER_GOVERNANCE_PROTOCOL_API_URL": api_url}),
                             session=session, timeout=timeout)
    out = {}
    for eid in dl.list_elections():
        rec = dl.get_election(eid)
        members = [bytes(k.signing_key) for k in rec.config.keypers]
        if rec.cancelled or rec.finalized_key is None or address not in members:
            continue
        if dl.get_result(eid) is None:
            out[eid.hex()] = bytes(rec.finalized_key.committee_pks[members.index(address)])
    return out


def check_elections(report: Report, body: dict, expected: dict[str, bytes] | None, err) -> None:
    if expected is None:
        report.fail("elections", f"cannot read the elections from the API ({err})")
        return
    held = {e.lower().removeprefix("0x") for e in body["elections"] if isinstance(e, str)}
    missing = [e for e in expected if e not in held]
    for e in missing:
        # /publish_decr_share answers 409 for an election without a saved share.
        report.fail("elections", f"MISSING 0x{e}: the API expects a share this keyper does not hold")
    if not missing:
        report.ok("elections", f"/status lists all {len(expected)} election(s) the API expects")
    if expected and not body["bootstrapped"]:
        report.warn("elections", "not bootstrapped: the coordinator must install tokens again"
                    " before this keyper can take part in the tally")


# -- --deep: inside the keyper's container only -------------------------------- #

def signing_key_from_environment():
    """The only place a key is read: KEYPER_SIGNING_KEY from this process's environment,
    parsed as the keyper parses it. Returns (address, state key).

    A failed parse is reported only as "not 32-byte hex"; the value is never printed.
    """
    from shutter_governance_protocol.core.authz import Signer
    from shutter_governance_protocol.services.keyper.keyper_persistence import derive_fernet

    raw = os.environ.get("KEYPER_SIGNING_KEY")
    if not raw:
        raise ValueError("KEYPER_SIGNING_KEY is not set here; --deep runs inside the keyper's container")
    try:
        sk = int(raw, 16)
        signer = Signer.from_sk(sk)
    except Exception:  # noqa: BLE001
        raise ValueError("KEYPER_SIGNING_KEY is not 32-byte hex") from None
    return signer.identity, derive_fernet(sk)


def check_coordinator(report: Report, given: bytes | None) -> None:
    value = os.environ.get("COORDINATOR_IDENTITY")
    if not value:
        report.fail("coordinator", "COORDINATOR_IDENTITY is not set here")
        return
    try:
        pinned = _hex_address(value)
    except ValueError:
        report.fail("coordinator", "COORDINATOR_IDENTITY is not a 20-byte hex address (0x + 40 hex);"
                    " no bootstrap can verify against it")
        return
    if given is None:
        report.ok("coordinator", f"COORDINATOR_IDENTITY is 0x{pinned.hex()}; compare it with the"
                  " address the admin gave you, or pass --coordinator")
    elif pinned != given:
        report.fail("coordinator", f"COORDINATOR_IDENTITY is 0x{pinned.hex()}, but --coordinator"
                    f" is 0x{given.hex()}; the keyper will refuse the coordinator's bootstrap")
    else:
        report.ok("coordinator", f"COORDINATOR_IDENTITY is 0x{pinned.hex()}, the same as --coordinator")


def check_state(report: Report, state_dir: pathlib.Path, fernet, body: dict,
                expected: dict[str, bytes] | None) -> None:
    """state-key, state-elections, state-tokens and shares.

    The files are decrypted with the keyper's state key, and dkg_secrets.enc is read for
    the fields keyper_persistence on main loads (share, expires_at). Its load functions
    are not called: they create the folder, and load_or_create_x25519 writes a new key
    when the old one does not decrypt.
    """
    from cryptography.fernet import InvalidToken
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from shutter_governance_protocol.crypto.points import G2, g2_to_compressed, mul

    def load(name: str, file: str):
        """The decrypted bytes, None if the file does not exist, or False after a failure."""
        try:
            raw = (state_dir / file).read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            report.fail(name, f"{file}: cannot read it ({type(e).__name__})")
            return False
        try:
            return fernet.decrypt(raw)
        except InvalidToken:
            report.fail(name, f"{file}: does not decrypt with this keyper's key")
            return False

    plain = load("state-key", "encryption_key.enc")
    if plain is None:
        report.fail("state-key", "encryption_key.enc: missing; the keyper writes it at start,"
                    f" so {state_dir} is not the folder it uses")
    elif plain is not False:
        try:
            pub = X25519PrivateKey.from_private_bytes(plain).public_key().public_bytes_raw().hex()
        except ValueError:
            pub = None
        if pub is None:
            report.fail("state-key", "encryption_key.enc: does not hold an X25519 key")
        elif pub != body["encryptionPubkey"].lower().removeprefix("0x"):
            report.fail("state-key", "encryption_key.enc: holds another key than the one /status"
                        " serves, so the keyper is not using this folder")
        else:
            report.ok("state-key", "encryption_key.enc decrypts to the key /status serves")

    plain = load("state-elections", "dkg_secrets.enc")
    shares: dict[str, int] | None = None
    if plain is None:
        shares = {}
    elif plain is not False:
        try:
            data = json.loads(plain)
            shares = {eid: int(raw["share"], 16) for eid, raw in data.items()}
            for raw in data.values():
                if raw.get("expires_at") is not None:
                    int(raw["expires_at"])
        except Exception:  # noqa: BLE001 — the keyper also stops loading this file on any error
            shares = None
            report.fail("state-elections", "dkg_secrets.enc: decrypts but does not load; the"
                        " keyper would start without some or all of its shares")
    if shares is not None:
        served = {e for e in body["elections"] if isinstance(e, str)}
        if set(shares) != served:
            report.fail("state-elections", f"dkg_secrets.enc: holds {len(shares)} election(s), but"
                        f" /status lists {len(served)}; the keyper did not load this folder")
        else:
            report.ok("state-elections", f"dkg_secrets.enc holds the {len(shares)} election(s)"
                      " /status lists")

    plain = load("state-tokens", "bootstrap_tokens.enc")
    if plain is not False:
        has = False
        if plain is not None:
            try:
                data = json.loads(plain)
                has = isinstance(data, dict) and data.get("api_token") is not None
            except (ValueError, RecursionError):
                has = False
        state = str(body["bootstrapped"]).lower()
        if has != body["bootstrapped"]:
            report.fail("state-tokens", f"bootstrap_tokens.enc: {'holds' if has else 'has no'}"
                        f" tokens, but /status says bootstrapped={state}; the keyper did not load"
                        " this folder")
        else:
            report.ok("state-tokens", f"bootstrap_tokens.enc agrees with bootstrapped={state}")

    if shares is None or expected is None:
        report.skip("shares", "needs a loadable dkg_secrets.enc and the API's elections")
        return
    wrong = [e for e, pk in expected.items() if e in shares and g2_to_compressed(mul(G2, shares[e])) != pk]
    if wrong:
        for e in wrong:
            report.fail("shares", f"dkg_secrets.enc: the share for 0x{e} does not match the committee"
                        " key the API publishes")
    else:
        checked = sum(1 for e in expected if e in shares)
        report.ok("shares", f"{checked} saved share(s) match the committee keys the API publishes")


def main() -> int:
    ap = argparse.ArgumentParser(description="Check that a keyper is ready for an election. Read-only.")
    ap.add_argument("--url", required=True, help="the keyper's URL (its public URL, or localhost with --deep)")
    ap.add_argument("--api-url", help="the API base URL the keyper reads from; with --deep, the"
                    " default is SHUTTER_GOVERNANCE_PROTOCOL_API_URL")
    ap.add_argument("--address", help="the keyper address registered with the admin (0x + 40 hex);"
                    " with --deep, the default is the signing key's address")
    ap.add_argument("--coordinator", help="with --deep: the COORDINATOR_IDENTITY the admin gave you")
    ap.add_argument("--deep", action="store_true",
                    help="inside the keyper's container only: also check the saved state")
    ap.add_argument("--timeout", type=_timeout, default=10.0,
                    help="seconds to wait for each piece of data before giving up (default 10, at most 86400);"
                    " --deadline limits each whole answer")
    ap.add_argument("--deadline", type=_timeout, default=LIMITS["deadline"],
                    help="seconds each answer may take in full, from connecting to its last byte (default 30,"
                    " at most 86400); a slower answer fails its check")
    ap.add_argument("--max-bytes", type=_max_bytes, default=DEFAULT_MAX_BYTES,
                    help=f"the longest answer body read, in bytes (default {DEFAULT_MAX_BYTES}, 8 MiB);"
                    " a longer answer fails its check")
    args = ap.parse_args()
    LIMITS.update(deadline=args.deadline, max_bytes=args.max_bytes)

    expected_address: dict[str, bytes] = {}
    try:
        if args.address:
            expected_address["--address"] = _hex_address(args.address)
        given_coordinator = _hex_address(args.coordinator) if args.coordinator else None
    except ValueError:
        ap.error("--address and --coordinator take a 20-byte hex address (0x + 40 hex)")
    if args.coordinator and not args.deep:
        ap.error("--coordinator needs --deep: COORDINATOR_IDENTITY is only in the keyper's environment")
    api_url = args.api_url or (os.environ.get("SHUTTER_GOVERNANCE_PROTOCOL_API_URL") if args.deep else None)
    if not api_url:
        ap.error("--api-url is required")
    if not args.deep and not args.address:
        ap.error("--address is required")

    # The keyper refuses a bootstrap stamped further than this from its own clock.
    from shutter_governance_protocol.services.keyper.keyper_bootstrap import NONCE_WINDOW_S
    from shutter_governance_protocol.services.keyper.keyper_persistence import default_state_dir

    report = Report()
    print(f"keyper {args.url}{' (--deep)' if args.deep else ''}")
    fernet = None
    if args.deep:
        try:
            address, fernet = signing_key_from_environment()
            expected_address["the signing key"] = address
        except ValueError as e:
            report.fail("signing-key", str(e))

    resp, err, t0, t1 = fetch_status(args.url, args.timeout)
    body = read_status(report, resp, err)
    expected = None
    if body is None:
        for name in ("pubkey-sig", "address", "clock", "elections"):
            report.skip(name, "needs a valid /status")
    else:
        check_pubkey_sig(report, body)
        check_address(report, body, expected_address)
        check_clock(report, resp, t0, t1, NONCE_WINDOW_S)
        api_error = None
        try:
            expected = expected_shares(api_url, bytes.fromhex(body["address"].removeprefix("0x")),
                                       args.timeout)
        except LimitExceeded as e:
            api_error = str(e)
        except Exception as e:  # noqa: BLE001 — reported by type only
            api_error = type(e).__name__
        check_elections(report, body, expected, api_error)

    if args.deep:
        check_coordinator(report, given_coordinator)
        names = ("state-key", "state-elections", "state-tokens", "shares")
        if fernet is None or body is None:
            for name in names:
                report.skip(name, "needs a valid signing key" if fernet is None else "needs a valid /status")
        else:
            check_state(report, default_state_dir(), fernet, body, expected)

    if body is not None:
        print(f"  info     bootstrapped={str(body['bootstrapped']).lower()} (false is normal before the"
              f" first election), elections held: {len(body['elections'])}")
    if report.failed:
        print(f"RESULT: NOT READY, {report.failed} FAILED")
        return 1
    if report.skipped:
        print(f"RESULT: NOT A PASS, nothing failed but {report.skipped} skipped or warned")
        return 2
    print("RESULT: ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
