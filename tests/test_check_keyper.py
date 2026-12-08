"""check/check_keyper.py against live keyper HTTP servers and the API read surface on 127.0.0.1.

Each test makes one condition fail and checks that the script names it, or checks that
a ready keyper passes. The script runs as its own process, as an operator runs it, and
every run checks that it wrote nothing and that no key, share or token appears in what it
printed or sent, or in what any server received from it (keyper_committee.run_check).
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import sysconfig
import threading
import time

import pytest
from flask import Flask, Response, jsonify, redirect, request
from werkzeug.serving import WSGIRequestHandler

from shutter_governance_protocol.core.authz import Signer
from shutter_governance_protocol.services.keyper.keyper_persistence import derive_fernet

from keyper_committee import CHECK, Committee, lines, run_check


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


@pytest.fixture
def elected(committee):
    """The committee after one election's DKG, with keyper 1's folder copied before it."""
    committee.pre_dkg = committee.copy_state(1, "k1-pre-dkg")
    committee.eid = committee.register()
    committee.run_dkg(committee.eid)
    return committee


def check(c: Committee, i: int = 1, *extra: str, url=None, env=None, **kw):
    """The default check of keyper ``i``, as its operator runs it."""
    return run_check("--url", url or c.urls[i], "--api-url", c.api_url, "--address", c.address(i),
                     *extra, hidden=c.secrets(), env=env, **kw)


def deep(c: Committee, i: int = 1, *extra: str, url=None, **env_overrides):
    """--deep, with keyper ``i``'s container environment."""
    return run_check("--deep", "--url", url or c.urls[i], "--coordinator", "0x" + c.coordinator.identity.hex(),
                     *extra, hidden=c.secrets(), env=c.container_env(i, **env_overrides))


def stub(c: Committee, status_body=None, *, code=200, raw=None):
    """A stand-in for a keyper that serves the given /status answer."""
    app = Flask("stub")
    hits = []

    @app.get("/status")
    def status():
        hits.append("/status")
        if raw is not None:
            return raw, code
        return jsonify(status_body), code

    srv, url = c.serve(app)
    return srv, url, hits


DEFAULT = ["status", "pubkey-sig", "address", "clock", "elections"]
DEEP = DEFAULT + ["coordinator", "state-key", "state-elections", "state-tokens", "shares"]


# -- a ready keyper ---------------------------------------------------------- #

def test_ready_keyper_passes_before_registration(committee):
    proc = check(committee)
    assert proc.returncode == 0, proc.stdout
    assert lines(proc) == dict.fromkeys(DEFAULT, "ok")
    assert "RESULT: ready" in proc.stdout and "bootstrapped=false" in proc.stdout


def test_ready_keyper_passes_after_the_dkg(elected):
    proc = check(elected)
    assert proc.returncode == 0, proc.stdout
    assert lines(proc) == dict.fromkeys(DEFAULT, "ok")
    assert "all 1 election(s) the API expects" in proc.stdout


@pytest.mark.parametrize("args,why", [
    (["--api-url", "http://127.0.0.1:9"], "--address is required"),
    (["--address", "0x" + "11" * 20], "--api-url is required"),
    (["--address", "0x1234", "--api-url", "http://127.0.0.1:9"], "20-byte hex address"),
    (["--address", "0x" + "11" * 20, "--api-url", "http://127.0.0.1:9", "--coordinator", "0x" + "22" * 20],
     "--coordinator needs --deep"),
    (["--address", "0x" + "11" * 20, "--api-url", "http://127.0.0.1:9", "--env-file", "x"], "unrecognized"),
    (["--address", "0x" + "11" * 20, "--api-url", "http://127.0.0.1:9", "--state-dir", "x"], "unrecognized"),
])
def test_wrong_arguments_are_refused(committee, args, why):
    proc = run_check("--url", committee.urls[1], *args, hidden=committee.secrets())
    assert proc.returncode == 2 and why in proc.stderr


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "1e10", "86401", "ten", ""])
def test_a_wrong_timeout_is_refused(committee, value):
    proc = check(committee, 1, f"--timeout={value}")
    assert proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr[-300:]
    assert "--timeout: must be a number of seconds above 0 and at most 86400" in proc.stderr


@pytest.mark.parametrize("value", ["0.5", "10", "86400"])
def test_a_timeout_in_range_is_used(committee, value):
    proc = check(committee, 1, "--timeout", value)
    assert proc.returncode == 0 and "RESULT: ready" in proc.stdout, proc.stdout + proc.stderr


# -- each whole answer is bounded: --deadline and --max-bytes ------------------ #

@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "1e10", "86401", "ten", ""])
def test_a_wrong_deadline_is_refused(committee, value):
    proc = check(committee, 1, f"--deadline={value}")
    assert proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr[-300:]
    assert "--deadline: must be a number of seconds above 0 and at most 86400" in proc.stderr


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "1e3", "nan", "inf", "ten", ""])
def test_a_wrong_max_bytes_is_refused(committee, value):
    proc = check(committee, 1, f"--max-bytes={value}")
    assert proc.returncode == 2 and "Traceback" not in proc.stderr, proc.stderr[-300:]
    assert "--max-bytes: must be a whole number of bytes above 0" in proc.stderr


@pytest.mark.parametrize("value", [("--deadline", "0.5"), ("--deadline", "86400"),
                                   ("--max-bytes", "100000"), ("--max-bytes", str(10 ** 12))])
def test_a_deadline_or_max_bytes_in_range_is_used(committee, value):
    proc = check(committee, 1, *value)
    assert proc.returncode == 0 and "RESULT: ready" in proc.stdout, proc.stdout + proc.stderr


# Each pause is shorter than --timeout, so only the deadline can end the answer.
DRIP_PAUSE_S, DRIPS = 0.5, 80


def dripping(c: Committee, path: str, body: bytes, stop: threading.Event, *, in_headers=False):
    """A stand-in that answers ``path`` with ``body``, a byte every DRIP_PAUSE_S first:
    spaces before the body (which JSON allows), or with ``in_headers``, the letters of a
    header before the rest of the answer. It stops when ``stop`` is set."""
    app = Flask("dripping")

    def view():
        if in_headers:
            sock = request.environ["werkzeug.socket"]
            try:
                sock.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                for _ in range(DRIPS):
                    if stop.wait(DRIP_PAUSE_S):
                        break
                    sock.sendall(b"a")
                else:
                    sock.sendall(b"\r\nContent-Type: application/json\r\nConnection: close\r\n"
                                 b"Content-Length: %d\r\n\r\n" % len(body) + body)
            except OSError:  # the check closed the connection
                pass
            return ""

        def drip():
            for _ in range(DRIPS):
                if stop.wait(DRIP_PAUSE_S):
                    return
                yield b" "
            yield body
        return Response(drip(), 200, {"Content-Type": "application/json"})

    app.add_url_rule(path, "drip", view)
    return c.serve(app)


@pytest.mark.parametrize("in_headers", [False, True], ids=["body", "headers"])
def test_status_fails_cleanly_at_the_deadline_on_a_dripping_answer(committee, in_headers):
    stop = threading.Event()
    body = json.dumps(committee.status(1)).encode()
    srv, url = dripping(committee, "/status", body, stop, in_headers=in_headers)
    try:
        start = time.monotonic()
        proc = check(committee, 1, "--timeout", "5", "--deadline", "2", url=url)
        took = time.monotonic() - start
    finally:
        stop.set()
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["status"] == "FAILED", proc.stdout
    assert "the answer exceeded the 2-second deadline (--deadline)" in proc.stdout
    assert "RESULT: NOT READY" in proc.stdout
    # The whole answer would take DRIPS * DRIP_PAUSE_S = 40 s.
    assert took < 20, took


def test_elections_fails_cleanly_at_the_deadline_on_a_dripping_api(committee):
    stop = threading.Event()
    srv, api_url = dripping(committee, "/port/elections", b'{"electionIds": []}', stop)
    try:
        start = time.monotonic()
        proc = run_check("--url", committee.urls[1], "--api-url", api_url, "--address", committee.address(1),
                         "--deadline", "2", hidden=committee.secrets())
        took = time.monotonic() - start
    finally:
        stop.set()
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc) == {**dict.fromkeys(DEFAULT, "ok"), "elections": "FAILED"}
    assert "cannot read the elections from the API (the answer exceeded the 2-second deadline" in proc.stdout
    assert took < 20, took


def _padded(c: Committee, size: int) -> bytes:
    """Keyper 1's own /status answer, padded with spaces to ``size`` bytes."""
    body = json.dumps(c.status(1)).encode()
    return b" " * (size - len(body)) + body


@pytest.mark.parametrize("encoding", ["identity", "gzip", "endless"])
def test_status_fails_cleanly_on_an_answer_over_the_cap(committee, encoding):
    # 9 MiB, over the 8 MiB default; gzip sends it as about 9 KB. An endless answer can
    # only be stopped while it is read, at the cap, well before the deadline.
    body = _padded(committee, 9 * 1024 * 1024)
    stop = threading.Event()
    app = Flask("big")
    if encoding == "gzip":
        app.add_url_rule("/status", "s", lambda: (gzip.compress(body), 200, {
            "Content-Type": "application/json", "Content-Encoding": "gzip"}))
    elif encoding == "endless":
        def endless():
            while not stop.is_set():
                yield b" " * (1024 * 1024)
        app.add_url_rule("/status", "s", lambda: Response(endless(), 200, {"Content-Type": "application/json"}))
    else:
        app.add_url_rule("/status", "s", lambda: Response(iter([body]), 200, {"Content-Type": "application/json"}))
    srv, url = committee.serve(app)
    try:
        proc = check(committee, 1, "--deadline", "20", url=url)
    finally:
        stop.set()
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["status"] == "FAILED", proc.stdout
    assert "the answer exceeded the 8388608-byte cap (--max-bytes)" in proc.stdout
    assert "RESULT: NOT READY" in proc.stdout


@pytest.mark.parametrize("over", [0, 1])
def test_max_bytes_is_the_longest_answer_read(committee, over):
    body = json.dumps(committee.status(1)).encode()
    srv, url, _ = stub(committee, raw=body.decode())
    try:
        proc = check(committee, 1, "--max-bytes", str(len(body) - over), url=url)
    finally:
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    if over:
        assert proc.returncode == 1 and lines(proc)["status"] == "FAILED", proc.stdout
        assert f"the answer exceeded the {len(body) - 1}-byte cap" in proc.stdout
    else:
        assert proc.returncode == 0 and "RESULT: ready" in proc.stdout, proc.stdout


@pytest.mark.parametrize("redirect_first", [False, True], ids=["answer", "redirect"])
def test_elections_fails_cleanly_on_an_api_answer_over_the_cap(committee, redirect_first):
    # requests reads a redirect's body before it refuses to follow it, so that one is
    # bounded too.
    big = b" " * 4096 + b'{"electionIds": []}'
    app = Flask("big-api")
    code = 302 if redirect_first else 200
    app.add_url_rule("/port/elections", "e", lambda: (big, code, {
        "Content-Type": "application/json", "Location": committee.api_url + "/port/elections"}))
    srv, api_url = committee.serve(app)
    try:
        proc = run_check("--url", committee.urls[1], "--api-url", api_url, "--address", committee.address(1),
                         "--max-bytes", "4096", hidden=committee.secrets())
    finally:
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["elections"] == "FAILED", proc.stdout
    assert "cannot read the elections from the API (the answer exceeded the 4096-byte cap" in proc.stdout


# -- status ------------------------------------------------------------------ #

def test_status_fails_when_the_keyper_is_down(committee):
    committee.stop(1)
    proc = check(committee)
    assert proc.returncode == 1
    assert lines(proc)["status"] == "FAILED"
    assert all(lines(proc)[k] == "skipped" for k in ("pubkey-sig", "address", "clock", "elections"))


@pytest.mark.parametrize("field", ["address", "bootstrapped", "encryptionPubkey",
                                   "encryptionPubkeySig", "elections"])
def test_status_fails_when_a_field_is_missing(committee, field):
    body = committee.status(1)
    del body[field]
    srv, url, _ = stub(committee, body)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
    assert proc.returncode == 1
    assert lines(proc)["status"] == "FAILED" and field in proc.stdout


@pytest.mark.parametrize("answer", [{"code": 503, "raw": "keyper not bootstrapped"},
                                    {"code": 200, "raw": "not json"},
                                    {"code": 200, "raw": "[1, 2]"}])
def test_status_fails_on_a_wrong_answer(committee, answer):
    srv, url, _ = stub(committee, **answer)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
    assert proc.returncode == 1 and lines(proc)["status"] == "FAILED"


# Nested deeper than the JSON parser's recursion limit allows; about 2 MB.
NESTED = "[" * 1_000_000 + "]" * 1_000_000


def test_status_fails_cleanly_on_a_deeply_nested_body(committee):
    srv, url, _ = stub(committee, raw=NESTED)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["status"] == "FAILED", proc.stdout
    assert "RESULT: NOT READY" in proc.stdout


def test_elections_fails_cleanly_on_a_deeply_nested_api_body(committee):
    app = Flask("nested-api")
    app.add_url_rule("/port/elections", "e", lambda: (NESTED, 200, {"Content-Type": "application/json"}))
    srv, api_url = committee.serve(app)
    try:
        proc = run_check("--url", committee.urls[1], "--api-url", api_url,
                         "--address", committee.address(1), hidden=committee.secrets())
    finally:
        srv.shutdown()
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["elections"] == "FAILED", proc.stdout
    assert "RESULT: NOT READY" in proc.stdout


def test_status_fails_on_an_error_code_even_with_a_valid_body(committee):
    srv, url, _ = stub(committee, committee.status(1), code=500)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
    assert proc.returncode == 1 and lines(proc)["status"] == "FAILED" and "500" in proc.stdout


def test_status_reports_a_redirect_and_does_not_follow_it(committee):
    target_srv, target_url, target_hits = stub(committee, committee.status(1))
    app = Flask("redirector")
    app.add_url_rule("/status", "s", lambda: redirect(target_url + "/status"))
    srv, url = committee.serve(app)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
        target_srv.shutdown()
    assert proc.returncode == 1 and "302" in proc.stdout
    assert target_hits == []


# -- pubkey-sig -------------------------------------------------------------- #

@pytest.mark.parametrize("swap", ["encryptionPubkeySig", "encryptionPubkey"])
def test_pubkey_sig_fails_when_it_does_not_bind_the_key(committee, swap):
    body = committee.status(1)
    body[swap] = committee.status(2)[swap]  # a real value, from another keyper
    srv, url, _ = stub(committee, body)
    try:
        proc = check(committee, url=url)
    finally:
        srv.shutdown()
    assert proc.returncode == 1
    assert lines(proc)["pubkey-sig"] == "FAILED" and lines(proc)["address"] == "ok"


# -- address ----------------------------------------------------------------- #

def test_address_fails_for_another_address(committee):
    proc = run_check("--url", committee.urls[1], "--api-url", committee.api_url,
                     "--address", committee.address(2), hidden=committee.secrets())
    assert proc.returncode == 1 and lines(proc)["address"] == "FAILED"


def test_address_fails_when_the_keyper_runs_with_another_key(committee):
    committee.stop(1)
    committee.start(1, signer=Signer.generate(), state_dir=committee.tmp / "other")
    proc = check(committee)
    assert proc.returncode == 1 and lines(proc)["address"] == "FAILED"


# -- clock ------------------------------------------------------------------- #

@pytest.mark.parametrize("skew,verdict", [(-301, "FAILED"), (-299, "ok"), (0, "ok"),
                                          (299, "ok"), (301, "FAILED")])
def test_clock_skew_limit(committee, monkeypatch, skew, verdict):
    # Werkzeug stamps every answer with BaseHTTPRequestHandler.date_time_string.
    monkeypatch.setattr(WSGIRequestHandler, "date_time_string",
                        lambda self, timestamp=None: email.utils.formatdate(time.time() + skew, usegmt=True))
    proc = check(committee)
    assert lines(proc)["clock"] == verdict, proc.stdout
    assert proc.returncode == (0 if verdict == "ok" else 1)
    # The skew is printed with its sign: + when the keyper's clock is ahead. Date has
    # whole seconds, so the printed value can be off by one.
    printed = int(re.search(r"Date header is ([+-]\d+) s", proc.stdout).group(1))
    assert abs(printed - skew) <= 1, proc.stdout


@pytest.mark.parametrize("date", ["soon", "Mon, 01 Jan 99999999999 00:00:00 GMT"])
def test_clock_is_skipped_without_a_readable_date(committee, monkeypatch, date):
    # The second parses, but names a time too far out for a timestamp.
    monkeypatch.setattr(WSGIRequestHandler, "date_time_string", lambda self, timestamp=None: date)
    proc = check(committee)
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 2 and lines(proc)["clock"] == "skipped"


# -- elections: /status against the public API -------------------------------- #

def _restart(c: Committee, restore: str) -> None:
    """Restart keyper 1 from a folder that lost its share in one of three ways."""
    c.stop(1)
    if restore == "empty folder":
        folder = c.tmp / "restored"
        folder.mkdir()
    elif restore == "backup from before the DKG":
        folder = c.pre_dkg
    else:
        folder = c.copy_state(1, "restored")
        (folder / "dkg_secrets.enc").unlink()
    c.start(1, state_dir=folder)


@pytest.mark.parametrize("restore", ["empty folder", "backup from before the DKG",
                                     "dkg_secrets.enc lost"])
def test_elections_fails_when_the_share_is_gone(elected, restore):
    _restart(elected, restore)
    proc = check(elected)
    assert proc.returncode == 1 and lines(proc)["elections"] == "FAILED"
    assert f"MISSING 0x{elected.eid.hex()}" in proc.stdout


def test_elections_warns_when_the_keyper_lost_only_its_tokens(elected):
    c = elected
    c.stop(1)
    (c.state_dirs[1] / "bootstrap_tokens.enc").unlink()
    c.start(1)
    proc = check(c)
    assert proc.returncode == 2, proc.stdout
    assert lines(proc)["elections"] == "WARN" and "not bootstrapped" in proc.stdout


def test_elections_expects_nothing_once_the_result_is_published(elected):
    c = elected
    c.vote(c.eid)
    assert c.tally(c.eid) == "tallied"
    _restart(c, "empty folder")
    proc = check(c)
    assert proc.returncode == 0, proc.stdout
    assert "all 0 election(s) the API expects" in proc.stdout


def test_elections_fails_when_the_api_cannot_be_read(committee):
    proc = run_check("--url", committee.urls[1], "--api-url", "http://127.0.0.1:9",
                     "--address", committee.address(1), hidden=committee.secrets())
    assert proc.returncode == 1 and lines(proc)["elections"] == "FAILED"
    assert "cannot read the elections from the API" in proc.stdout


# -- --deep: inside the keyper's container -------------------------------------- #

def test_deep_passes_on_a_ready_keyper(elected):
    proc = deep(elected)
    assert proc.returncode == 0, proc.stdout
    assert lines(proc) == dict.fromkeys(DEEP, "ok")
    assert "1 saved share(s) match" in proc.stdout


def test_deep_passes_before_registration(committee):
    proc = deep(committee)
    assert proc.returncode == 0, proc.stdout
    assert lines(proc) == dict.fromkeys(DEEP, "ok")


def test_deep_defaults_the_api_url_from_the_environment(elected):
    proc = run_check("--deep", "--url", elected.urls[1], hidden=elected.secrets(),
                     env=elected.container_env(1))
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize("value,why", [
    (None, "is not set here"),
    ("0x" + "00" * 32, "not 32-byte hex"),               # zero is not a key
    ("0x" + "ff" * 32, "not 32-byte hex"),               # above the curve order
    ("{good}g", "not 32-byte hex"),                      # one wrong character
])
def test_deep_reports_a_bad_signing_key_without_echoing_it(elected, value, why):
    c = elected
    value = value and value.format(good="0x" + c.key_hex(1)[:-1])
    proc = run_check("--deep", "--url", c.urls[1], hidden=c.secrets(),
                     env=c.container_env(1, KEYPER_SIGNING_KEY=value))
    assert proc.returncode == 1 and lines(proc)["signing-key"] == "FAILED"
    assert why in proc.stdout
    if value:
        assert value.lower().removeprefix("0x") not in (proc.stdout + proc.stderr).lower()


@pytest.mark.parametrize("value,why", [
    ("0x" + "11" * 20, "but --coordinator"),
    (None, "not set"),
    ("0x1234", "not a 20-byte"),
    ("0X{coord}", "not a 20-byte"),   # the keyper strips only "0x" and fails to start
])
def test_deep_coordinator_fails_when_missing_or_wrong(committee, value, why):
    value = value and value.format(coord=committee.coordinator.identity.hex())
    proc = deep(committee, COORDINATOR_IDENTITY=value)
    assert proc.returncode == 1 and lines(proc)["coordinator"] == "FAILED", proc.stdout
    assert why in proc.stdout


@pytest.mark.parametrize("extra,env,why", [
    (["--coordinator", "0x1234"], {}, "20-byte hex address"),
    ([], {"SHUTTER_GOVERNANCE_PROTOCOL_API_URL": None}, "--api-url is required"),
])
def test_deep_refuses_wrong_arguments(committee, extra, env, why):
    proc = run_check("--deep", "--url", committee.urls[1], *extra, hidden=committee.secrets(),
                     env=committee.container_env(1, **env))
    assert proc.returncode == 2 and why in proc.stderr, proc.stderr[-300:]


def test_deep_needs_attention_when_the_keyper_has_its_share_but_no_tokens(elected):
    # A keyper restarted without bootstrap_tokens.enc still holds its share, and its folder
    # agrees with /status; it only waits for the coordinator to bootstrap it again.
    c = elected
    c.stop(1)
    (c.state_dirs[1] / "bootstrap_tokens.enc").unlink()
    c.start(1)
    proc = deep(c)
    assert proc.returncode == 2, proc.stdout
    assert lines(proc) == {**dict.fromkeys(DEEP, "ok"), "elections": "WARN"}
    assert "bootstrapped=false" in proc.stdout


def test_deep_coordinator_without_the_0x_prefix_is_accepted(committee):
    # keyper_server.main parses it with bytes.fromhex(value.removeprefix("0x")).
    proc = deep(committee, COORDINATOR_IDENTITY=committee.coordinator.identity.hex())
    assert proc.returncode == 0 and lines(proc)["coordinator"] == "ok"


def test_deep_state_fails_when_the_keyper_uses_another_folder(elected):
    c = elected
    old = c.state_dirs[1]
    c.stop(1)
    c.start(1, state_dir=c.tmp / "fresh")
    proc = deep(c, KEYPER_STATE_DIR=str(old))
    assert proc.returncode == 1
    assert lines(proc)["state-key"] == "FAILED" and lines(proc)["state-elections"] == "FAILED"
    assert lines(proc)["state-tokens"] == "FAILED"


def test_deep_state_fails_when_the_folder_is_missing(committee):
    proc = deep(committee, KEYPER_STATE_DIR=str(committee.tmp / "nowhere"))
    assert proc.returncode == 1 and lines(proc)["state-key"] == "FAILED"
    assert not (committee.tmp / "nowhere").exists()


def _rewrite(c: Committee, file: str, transform) -> None:
    """Change one of keyper 1's state files on disk while the keyper keeps running."""
    path = c.state_dirs[1] / file
    fernet = derive_fernet(c.signers[1].private_key)
    path.write_bytes(transform(fernet, path.read_bytes()))


def _bump_shares(fernet, raw):
    data = json.loads(fernet.decrypt(raw))
    for row in data.values():
        row["share"] = hex(int(row["share"], 16) + 1)
    return fernet.encrypt(json.dumps(data).encode())


@pytest.mark.parametrize("damage,name,why", [
    ("truncated", "state-elections", "does not decrypt"),
    ("not JSON", "state-elections", "does not load"),
    ("wrong share", "shares", "does not match the committee key"),
    ("tokens deleted", "state-tokens", "has no tokens"),
    ("tokens truncated", "state-tokens", "does not decrypt"),
    ("key truncated", "state-key", "does not decrypt"),
])
def test_deep_finds_a_file_that_would_not_survive_a_restart(elected, damage, name, why):
    """The keyper still runs on what it loaded, so the default check passes; --deep does not."""
    c = elected
    if damage == "truncated":
        _rewrite(c, "dkg_secrets.enc", lambda f, raw: raw[:20])
    elif damage == "not JSON":
        _rewrite(c, "dkg_secrets.enc", lambda f, raw: f.encrypt(b"not json"))
    elif damage == "wrong share":
        _rewrite(c, "dkg_secrets.enc", _bump_shares)
    elif damage == "tokens deleted":
        (c.state_dirs[1] / "bootstrap_tokens.enc").unlink()
    elif damage == "tokens truncated":
        _rewrite(c, "bootstrap_tokens.enc", lambda f, raw: raw[:20])
    else:
        _rewrite(c, "encryption_key.enc", lambda f, raw: raw[:20])
    assert check(c).returncode == 0
    proc = deep(c)
    assert proc.returncode == 1 and lines(proc)[name] == "FAILED", proc.stdout
    assert why in proc.stdout


def test_deep_shares_compares_an_election_id_with_letters(committee):
    """Election 0xab has letters in hex, unlike election 1 in the other tests, so a
    comparison that changed the case of either side would not find its share."""
    c = committee
    eid = c.register(0xAB)
    c.run_dkg(eid)
    proc = deep(c)
    assert proc.returncode == 0 and "1 saved share(s) match" in proc.stdout, proc.stdout
    _rewrite(c, "dkg_secrets.enc", _bump_shares)
    proc = deep(c)
    assert proc.returncode == 1 and lines(proc)["shares"] == "FAILED", proc.stdout
    assert f"the share for 0x{eid.hex()} does not match" in proc.stdout


def test_deep_state_tokens_fails_cleanly_on_a_deeply_nested_file(elected):
    _rewrite(elected, "bootstrap_tokens.enc", lambda f, raw: f.encrypt(NESTED.encode()))
    proc = deep(elected)
    assert proc.stderr == "", proc.stderr[-300:]
    assert proc.returncode == 1 and lines(proc)["state-tokens"] == "FAILED", proc.stdout
    assert "RESULT: NOT READY" in proc.stdout


def test_deep_reports_an_unreadable_file(elected):
    path = elected.state_dirs[1] / "dkg_secrets.enc"
    path.chmod(0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running as a user who can read any file")
        proc = deep(elected)
    finally:
        path.chmod(0o644)
    assert proc.returncode == 1 and "cannot read it (PermissionError)" in proc.stdout


@pytest.mark.parametrize("elections", [
    ["00" * 31 + "02"],    # as many elections as the file holds, but another one
    [[1], "ab"],           # entries that are not strings are not election ids
    [{"a": 1}],
])
def test_deep_state_elections_compares_the_ids(elected, elections):
    body = elected.status(1)
    body["elections"] = elections
    srv, url, _ = stub(elected, body)
    try:
        proc = deep(elected, url=url)
    finally:
        srv.shutdown()
    assert proc.returncode == 1 and lines(proc)["state-elections"] == "FAILED", proc.stdout
    assert "Traceback" not in proc.stderr


# -- read-only, the given URLs only, no secret out ------------------------------ #

# Every run of the check is recorded (keyper_committee.RUNNER): what it opened, the
# connections it made, the names it looked up and the environment variables it read.


def _tree_hash(folder: pathlib.Path) -> str:
    h = hashlib.sha256()
    for p in [folder, *sorted(folder.rglob("*"))]:
        h.update(str(p.relative_to(folder.parent)).encode())
        h.update(p.read_bytes() if p.is_file() else b"<dir>")
        h.update(oct(p.stat().st_mode).encode())
    return h.hexdigest()


def _operator_folder(c: Committee, tmp_path: pathlib.Path) -> pathlib.Path:
    """A working folder holding keyper 1's env file under the names the suite's deploy docs use
    (deploy/.env.keyper, deploy/.env) and Compose's default (.env), so a check that read
    an env file from where it runs would find the key there."""
    folder = tmp_path / "operator"
    (folder / "deploy").mkdir(parents=True, exist_ok=True)
    text = (f"KEYPER_SIGNING_KEY=0x{c.key_hex(1)}\n"
            f"COORDINATOR_IDENTITY=0x{c.coordinator.identity.hex()}\n")
    for name in ("deploy/.env.keyper", "deploy/.env", ".env"):
        (folder / name).write_text(text)
    return folder


def _audited(c: Committee, tmp_path: pathlib.Path, base_env: dict, args: list[str],
             state_files: tuple[str, ...] = ()) -> list[list[str]]:
    """Run the check from a folder that holds the key in env files, with the bytecode cache
    on. Assert, on top of what every run asserts, that it wrote no bytecode and changed no
    state file, contacted exactly the keyper and the API, sent the keyper only one GET
    /status, and opened only the standard library, the installed packages, the check and
    the named files of keyper 1's state folder. Return what it recorded, less the reads of
    the bytecode cache."""
    env = {k: v for k, v in base_env.items() if k != "PYTHONDONTWRITEBYTECODE"}
    cwd = _operator_folder(c, tmp_path)
    cache = tmp_path / "pycache"
    cache.mkdir(exist_ok=True)
    env["PYTHONPYCACHEPREFIX"] = str(cache)  # so a bytecode write would land here
    env["HTTP_PROXY"] = env["http_proxy"] = "http://127.0.0.1:9"  # must be ignored
    # The interpreter caches its own start-up modules before any script runs; let it do
    # that first, so what is left to see is the check's own doing.
    subprocess.run([sys.executable, "-c", "pass"], env=env, check=True)
    cached = sorted(cache.rglob("*"))
    before = _tree_hash(c.state_dirs[1])
    c.requests[1].clear()
    c.api_requests.clear()
    proc = run_check(*args, env=env, hidden=c.secrets(), cwd=cwd)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    audit = proc.audit
    # The standard library, the installed packages, and the zipped standard library that
    # the interpreter looks for on its path.
    python = {sysconfig.get_path(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    python |= {p for p in sys.path if p.endswith(".zip")}
    allowed = [*map(pathlib.Path, python), cache, CHECK, *(c.state_dirs[1] / f for f in state_files)]
    opened = {(cwd / e[1]).resolve() for e in audit if e[0] == "read"}
    assert [str(f) for f in opened if not any(f.is_relative_to(a.resolve()) for a in allowed)] == []
    assert _tree_hash(c.state_dirs[1]) == before
    assert sorted(cache.rglob("*")) == cached
    assert {tuple(e[1]) for e in audit if e[0] == "connect"} == {
        ("127.0.0.1", c.ports[1]), ("127.0.0.1", int(c.api_url.rsplit(":", 1)[1]))}
    assert [(r["method"], r["path"], r["query"], r["body"]) for r in c.requests[1]] == [
        ("GET", "/status", "", b"")]
    assert c.api_requests and all(r["path"].startswith("/port/") for r in c.api_requests)
    return [e for e in audit if not (e[0] == "read" and e[1].startswith(str(cache)))]


STATE_FILES = ("bootstrap_tokens.enc", "dkg_secrets.enc", "encryption_key.enc")


def test_default_check_reads_no_state_and_contacts_only_the_two_urls(elected, tmp_path):
    # The keyper's whole environment is there too, and the default check must not use it.
    c = elected
    audit = _audited(c, tmp_path, c.container_env(1),
                     ["--url", c.urls[1], "--api-url", c.api_url, "--address", c.address(1)])
    assert [e[1] for e in audit if e[0] == "read" and e[1].startswith(str(c.tmp))] == []
    assert [e for e in audit if e in (["env", "KEYPER_SIGNING_KEY"], ["env-walk", ""])] == []


def test_deep_check_only_reads_the_state_and_contacts_only_the_two_urls(elected, tmp_path):
    c = elected
    audit = _audited(c, tmp_path, c.container_env(1),
                     ["--deep", "--url", c.urls[1], "--coordinator", "0x" + c.coordinator.identity.hex()],
                     state_files=STATE_FILES)
    assert sorted({pathlib.Path(e[1]).name for e in audit
                   if e[0] == "read" and e[1].startswith(str(c.tmp))}) == list(STATE_FILES)
    # Of the variables container_env gives it, it reads the four it needs, one at a time, and
    # it never lists the whole environment.
    container = {"KEYPER_SIGNING_KEY", "COORDINATOR_IDENTITY", "KEYPER_STATE_DIR",
                 "SHUTTER_GOVERNANCE_PROTOCOL_API_URL", "KEYPER_PORT"}
    assert {e[1] for e in audit if e[0] == "env"} & container == {
        "KEYPER_SIGNING_KEY", "COORDINATOR_IDENTITY", "KEYPER_STATE_DIR", "SHUTTER_GOVERNANCE_PROTOCOL_API_URL"}
    assert [e for e in audit if e[0] == "env-walk"] == []


def test_elections_does_not_follow_a_redirect_from_the_api(committee):
    app = Flask("redirector")
    app.add_url_rule("/port/elections", "e", lambda: redirect(committee.api_url + "/port/elections"))
    srv, api_url = committee.serve(app)
    committee.api_requests.clear()
    try:
        proc = run_check("--url", committee.urls[1], "--api-url", api_url,
                         "--address", committee.address(1), hidden=committee.secrets())
    finally:
        srv.shutdown()
    assert proc.returncode == 1 and lines(proc)["elections"] == "FAILED"
    assert committee.api_requests == []
