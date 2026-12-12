"""A three-keyper committee on 127.0.0.1 whose keypers can be killed and restored, the
public API's read surface over the same data layer, and a runner for
``check/check_keyper.py``, for test_check_keyper and test_keyper_restore.

Each keyper is the voting suite's ``build_keyper_app`` served by ``make_server``, as in
the suite's own test_coordinator_tally. A restart keeps the keyper's port, so the URL in
the election config stays valid, and builds a fresh app from the same signing key and a
state folder: memory is gone and only the files remain, which is what a process restart
does. Every key is generated fresh when a committee is made.

This is a separate harness from repro/committee.py: it also serves the public API's read
surface, records every byte the servers receive, and runs the check in its own process
under an audit hook.

``--deep`` runs inside the keyper's container, with the keyper's environment. Here that
is modelled by giving the check's process the same variables the keyper reads.
"""

from __future__ import annotations

import base64
import contextlib
import io
import os
import socket
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import json
import time
from urllib.parse import unquote, unquote_plus, urlsplit

import requests
from flask import Flask
from werkzeug.serving import WSGIRequestHandler, make_server
from werkzeug.wsgi import get_input_stream

from shutter_governance_protocol.adapters.eligibility_stub import StubEligibilityService
from shutter_governance_protocol.adapters.memory import InMemoryDataLayer
from shutter_governance_protocol.core.authz import Signer
from shutter_governance_protocol.core.config import (DuplicatePolicy, ElectionConfig, KeyperIdentity, Mode,
                                                     Threshold, Variant)
from shutter_governance_protocol.crypto import ballot as ballot_crypto, schnorr
from shutter_governance_protocol.crypto.points import g1_to_compressed, g2_from_compressed
from shutter_governance_protocol.envelopes.types import BallotEnvelope, Ciphertext
from shutter_governance_protocol.ports.eligibility import AttestationRequest
from shutter_governance_protocol.services import gateway
from shutter_governance_protocol.services.coordinator import AutoDKG
from shutter_governance_protocol.services.data_layer.data_layer import PORT_READ_PREFIX, port_read_blueprint
from shutter_governance_protocol.services.keyper import build_keyper_app
from shutter_governance_protocol.services.keyper.keyper_persistence import derive_fernet

N, T = 3, 2  # any 2 of the 3 keypers can decrypt
ROOT = pathlib.Path(__file__).resolve().parents[1]
CHECK = ROOT / "check" / "check_keyper.py"

# Every request that any server of any committee received, in order. run_check takes the
# ones that arrived while the check ran.
RECEIVED: list[dict] = []
# Every connection that any server of any committee accepted, with every byte the server
# read from it, parsed as a request or not. run_check takes the ones the check opened.
CONNECTIONS: list[dict] = []
# Every run of the check: what it printed and sent, and what the servers received from it.
RUNS: list[dict] = []


class _Kept(io.RawIOBase):
    """A socket's reading side that keeps a copy of every byte read through it."""

    def __init__(self, sock: socket.socket, kept: bytearray):
        self._sock, self._kept = sock, kept

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:
        n = self._sock.recv_into(buf)
        self._kept += memoryview(buf)[:n]
        return n


class RecordingHandler(WSGIRequestHandler):
    """werkzeug's request handler, keeping in CONNECTIONS every byte it reads from each
    connection: the requests, and anything else, such as bytes sent after a complete
    request, which the server reads and drops. When the request is done the connection is
    read on until the client closes it or sends nothing for two seconds, so bytes the client
    sends soon after the answer are kept too."""

    server_label = "a server"

    def setup(self) -> None:
        super().setup()
        self.kept = {"server": self.server_label, "peer": tuple(self.client_address[:2]), "bytes": bytearray()}
        CONNECTIONS.append(self.kept)
        self.rfile = io.BufferedReader(_Kept(self.connection, self.kept["bytes"]))

    def finish(self) -> None:
        super().finish()
        # A client that waits for the end of the answer sees it here and closes; one that
        # does not is given two seconds.
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(2)
            while chunk := self.connection.recv(65536):
                self.kept["bytes"] += chunk


def serving(label: str) -> type[RecordingHandler]:
    """The request handler for a server named ``label`` in what the tests report."""
    return type("RecordingHandler", (RecordingHandler,), {"server_label": label})


def recorded(wsgi_app, seen: list[dict], server: str):
    """Wrap a WSGI app so that each request is kept, in ``seen`` and in RECEIVED: its
    method, path, query string, headers, whole body and the client's address.

    The body is read however it is framed: by Content-Length, or to the end when the
    server has de-chunked it (``wsgi.input_terminated``). It is then put back, so the app
    reads the same bytes.
    """
    def app(environ, start_response):
        body = get_input_stream(environ).read()
        environ["wsgi.input"] = io.BytesIO(body)
        entry = {"server": server, "method": environ["REQUEST_METHOD"], "path": environ["PATH_INFO"],
                 "uri": environ.get("REQUEST_URI") or environ.get("RAW_URI") or "",
                 "query": environ.get("QUERY_STRING", ""), "body": body,
                 "headers": {k: v for k, v in environ.items() if k.startswith("HTTP_")},
                 "peer": (environ.get("REMOTE_ADDR"), int(environ.get("REMOTE_PORT") or 0))}
        seen.append(entry)
        RECEIVED.append(entry)
        return wsgi_app(environ, start_response)

    return app


class ManualClock:
    """A clock that only moves when it is set. The suite's tests use one of the same
    shape; it lives in their conftest, not in the package, so it is kept here."""

    def __init__(self, t: int = 0):
        self.t = t

    def __call__(self) -> int:
        return self.t

    def set(self, t: int) -> None:
        self.t = t


class OneCallAtATime:
    """The suite's in-memory data layer, taking one call at a time, as in repro/committee.py.
    The adapter is written for a single thread, but here the keypers' background
    aggregation threads, the coordinator and the API call it at once. Without the lock a
    coordinator scan during the count sometimes fails with "dictionary changed size during
    iteration" and returns "error", which ends tally() before the count does."""

    def __init__(self, inner: InMemoryDataLayer):
        self.inner = inner
        self._lock = threading.RLock()

    def __getattr__(self, name):
        value = getattr(self.inner, name)
        if not callable(value):
            return value

        def call(*args, **kwargs):
            with self._lock:
                return value(*args, **kwargs)

        return call


class Committee:
    def __init__(self, tmp_path: pathlib.Path):
        self.tmp = tmp_path
        self.clock = ManualClock(0)
        self.dl = OneCallAtATime(InMemoryDataLayer(clock=self.clock))
        self.coordinator = Signer.generate()  # also the result publisher
        self.admin = Signer.generate()
        self.gateway = Signer.generate()
        self.signers = {i: Signer.generate() for i in range(1, N + 1)}
        self.state_dirs = {i: tmp_path / f"k{i}" for i in range(1, N + 1)}
        elig_sk, _ = schnorr.keygen()
        self.elig = StubEligibilityService(elig_sk)
        self.requests: dict[int, list[dict]] = {}
        self._servers: dict = {}
        self._stand_ins: list = []
        self.stand_in_requests: list[dict] = []
        # Every signing key a keyper ran with and every folder one used or a test copied,
        # so that secrets() finds them all.
        self._extra_signers: list[Signer] = []
        self._folders: set[pathlib.Path] = set(self.state_dirs.values())
        self._first_run = len(RUNS)
        self.ports: dict[int, int] = {}
        self.urls: dict[int, str] = {}
        self.watcher = AutoDKG(self.dl, self.coordinator, clock=self.clock)
        for i in range(1, N + 1):
            self.start(i)
        # The public API's read surface, as the api service mounts it.
        # Kept as the keypers' requests are, so a test can see exactly what a client sent.
        self.api_requests: list[dict] = []
        api = Flask("api")
        api.register_blueprint(port_read_blueprint(self.dl, url_prefix=PORT_READ_PREFIX))
        api.wsgi_app = recorded(api.wsgi_app, self.api_requests, "the API")
        self._api = make_server("127.0.0.1", 0, api, threaded=True, request_handler=serving("the API"))
        threading.Thread(target=self._api.serve_forever, daemon=True).start()
        self.api_url = f"http://127.0.0.1:{self._api.server_port}"

    # -- keyper processes ------------------------------------------------------ #

    def start(self, i: int, *, state_dir: pathlib.Path | None = None, signer: Signer | None = None) -> None:
        """Start keyper ``i`` on its port, from ``state_dir`` (default: its own folder)."""
        if state_dir is not None:
            self.state_dirs[i] = state_dir
        self._folders.add(self.state_dirs[i])
        if signer is not None:
            self._extra_signers.append(signer)
        app = build_keyper_app(signer or self.signers[i], self.dl, self.coordinator.identity,
                               clock=self.clock, state_dir=self.state_dirs[i])
        # Kept so a test can see exactly what a client sent to this keyper.
        app.wsgi_app = recorded(app.wsgi_app, self.requests.setdefault(i, []), f"keyper {i}")
        srv = make_server("127.0.0.1", self.ports.get(i, 0), app, threaded=True,
                          request_handler=serving(f"keyper {i}"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._servers[i] = srv
        self.ports[i] = srv.server_port
        self.urls[i] = f"http://127.0.0.1:{srv.server_port}"

    def stop(self, i: int) -> None:
        """Kill keyper ``i``: its port refuses connections and its memory is gone."""
        srv = self._servers.pop(i, None)
        if srv is not None:
            srv.shutdown()
            srv.server_close()

    def status(self, i: int) -> dict:
        return requests.get(self.urls[i] + "/status", timeout=10).json()

    def serve(self, app: Flask):
        """Serve a stand-in (a stub keyper or API) on 127.0.0.1, its requests kept as the
        keypers' are. Returns the server and its URL; shutdown() stops it too."""
        app.wsgi_app = recorded(app.wsgi_app, self.stand_in_requests, f"stand-in {app.name}")
        srv = make_server("127.0.0.1", 0, app, threaded=True, request_handler=serving(f"stand-in {app.name}"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._stand_ins.append(srv)
        return srv, f"http://127.0.0.1:{srv.server_port}"

    def shutdown(self) -> None:
        for i in list(self._servers):
            self.stop(i)
        for srv in [self._api, *self._stand_ins]:
            srv.shutdown()
            srv.server_close()

    def check_no_secret_left(self) -> None:
        """Search every run of the check in this committee's life once more, with every
        secret as it stands at the end: what it printed, what it sent, and what any server
        received or read from it, whether the run passed, failed or was refused."""
        hidden = self.secrets()
        for run in RUNS[self._first_run:]:
            assert_hidden(run["output"], hidden, "the check's output")
            assert_hidden(run["sent"], hidden, "what the check sent")
            assert_hidden(run["looked up"], hidden, "a name the check looked up")
            assert_hidden(sent(run["received"]), hidden, "a request a server received from the check")
            assert_hidden(read(run["connections"]), hidden, "the bytes a server read from the check")

    # -- the election ------------------------------------------------------------ #

    def register(self, election: int | None = None) -> bytes:
        """Register the next election, or the one numbered ``election``: the in-memory data
        layer numbers them in sequence, so its counter is moved to just before it."""
        if election is not None:
            self.dl.inner._next_id = election - 1
        cfg = ElectionConfig(
            election_id=(self.dl._next_id + 1).to_bytes(32, "big"), num_candidates=3, budget=3, mode=Mode.EXACT,
            variant=Variant.A, weighted=True, duplicate_policy=DuplicatePolicy.LAST_WINS,
            voting_start=1000, voting_end=2000, threshold=Threshold(t=T, n=N),
            keypers=tuple(KeyperIdentity(signing_key=self.signers[i].identity, url=self.urls[i])
                          for i in range(1, N + 1)),
            eligibility_key=self.elig.eligibility_key, result_publisher_key=self.coordinator.identity,
            gateway_keys=(self.gateway.identity,), admin_key=self.admin.identity, protocol_version="v1",
        )
        return self.dl.register_election(cfg, self.admin.sign_register(cfg))

    def run_dkg(self, eid: bytes) -> None:
        """One coordinator scan: bootstrap every keyper, then run the DKG."""
        assert self.watcher.scan_once()[eid.hex()] == "finalized"
        assert self.dl.get_finalized_key(eid) is not None

    def _ballot(self, eid, votes, pseudonym, weight):
        mpk = g2_from_compressed(self.dl.get_finalized_key(eid).pk_election)
        sk, vk = schnorr.keygen()
        vkb = g1_to_compressed(vk)
        att = self.elig.issue_attestation(AttestationRequest(eid, pseudonym, vkb, weight))
        built = ballot_crypto.build_ballot(mpk=mpk, election_id=eid, pseudonym=pseudonym, sk=sk, vk=vk,
                                           attestation=att, votes=votes, num_candidates=3, budget=3)
        return BallotEnvelope(election_id=eid, pseudonym=pseudonym, vk=vkb,
                              ciphertexts=tuple(Ciphertext(c1=a, c2=b) for (a, b) in built.ciphertexts),
                              zk_proof=built.zk_proof, voter_signature=built.voter_signature,
                              attestation=att)

    def vote(self, eid: bytes) -> None:
        """Two ballots: weight 2 on candidate 0 and weight 5 on candidate 1 -> [6, 15, 0]."""
        self.clock.set(1500)
        for votes, pseudonym, weight in (([3, 0, 0], b"\x01" * 32, 2), ([0, 3, 0], b"\x02" * 32, 5)):
            gateway.submit_ballot(self.dl, eid, self._ballot(eid, votes, pseudonym, weight),
                                  clock=self.clock, gateway_signer=self.gateway)

    def tally(self, eid: bytes) -> str:
        """Poll the coordinator, as the running service does, until the tally ends."""
        self.clock.set(2500)
        outcome = None
        for _ in range(300):
            outcome = self.watcher.scan_once()[eid.hex()]
            if outcome not in ("collecting_aggregate", "collecting_shares"):
                break
            time.sleep(0.05)
        return outcome

    def totals(self, eid: bytes) -> list[int] | None:
        """The published totals, or None when no result was published."""
        return None if (result := self.dl.get_result(eid)) is None else list(result.totals)

    def decryption_shares(self, eid: bytes) -> int:
        """How many decryption shares were published for the election."""
        return len(self.dl.list_decryption_shares(eid))

    # -- operator side ----------------------------------------------------------- #

    def key_hex(self, i: int) -> str:
        return self.signers[i].private_key.to_bytes(32, "big").hex()

    def address(self, i: int) -> str:
        return "0x" + self.signers[i].identity.hex()

    def container_env(self, i: int, **overrides) -> dict:
        """The variables keyper ``i``'s container has (the suite's docker-compose.keyper.yml)."""
        env = dict(os.environ)
        env.update(KEYPER_SIGNING_KEY="0x" + self.key_hex(i),
                   COORDINATOR_IDENTITY="0x" + self.coordinator.identity.hex(),
                   SHUTTER_GOVERNANCE_PROTOCOL_API_URL=self.api_url,
                   KEYPER_STATE_DIR=str(self.state_dirs[i]), KEYPER_PORT=str(self.ports[i]))
        for k, v in overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return env

    def secrets(self) -> tuple[str, ...]:
        """Every secret in the committee, each in every form forms() gives: each signing key
        any keyper ran with, the state key derived from it, and from every folder a keyper
        used or a test copied, the X25519 key, the saved shares and the tokens."""
        values: list[bytes] = []
        for signer in [*self.signers.values(), *self._extra_signers]:
            values.append(signer.private_key.to_bytes(32, "big"))
            fernet = derive_fernet(signer.private_key)
            # Fernet keeps its key as two 16-byte halves; look for each half and the whole.
            halves = (fernet._signing_key, fernet._encryption_key)
            values += [halves[0], halves[1], halves[0] + halves[1]]
            for folder in self._folders:
                values += self._folder_secrets(fernet, folder)
        return tuple(dict.fromkeys(f for v in values for f in forms(v)))

    @staticmethod
    def _folder_secrets(fernet, folder: pathlib.Path) -> list[bytes]:
        out = []

        def read(name):
            try:
                return fernet.decrypt((folder / name).read_bytes())
            except Exception:  # noqa: BLE001 — a file a test broke, removed or never made
                return None

        if (plain := read("encryption_key.enc")) is not None:
            out.append(plain)
        with contextlib.suppress(Exception):
            out += [int(v["share"], 16).to_bytes(32, "big") for v in json.loads(read("dkg_secrets.enc")).values()]
        with contextlib.suppress(Exception):
            tokens = json.loads(read("bootstrap_tokens.enc"))
            found = [tokens["api_token"], tokens["peer_token"]] + [p["token"] for p in tokens["peers"].values()]
            if tokens.get("relay_token"):
                found.append(tokens["relay_token"])
            out += [token.encode() for token in found]
        return out

    def copy_state(self, i: int, name: str) -> pathlib.Path:
        dest = self.tmp / name
        shutil.copytree(self.state_dirs[i], dest)
        self._folders.add(dest)
        return dest


def forms(secret: bytes) -> list[str]:
    """Every form of one secret to search for, each as text.

    The bytes themselves (as Latin-1, one character per byte); the number they hold in hex,
    zero-padded and not, and in decimal; and standard and URL-safe base64 of the bytes and
    of each of those texts. Base64 is taken at each of the three offsets a value can sit at
    inside a longer encoded string, such as "user:key" in a Basic credential, keeping only
    the characters that depend on the value alone. The search ignores case, so this also
    covers upper-case hex and a 0x or 0X prefix.
    """
    n = int.from_bytes(secret, "big")
    texts = [secret.hex(), f"{n:x}", str(n)]
    out = [secret.decode("latin-1"), *texts]
    for raw in (secret, *(s.encode() for s in (texts[0], texts[0].upper(), texts[1], texts[1].upper(), texts[2]))):
        for pad in range(3):
            first, stop = -(-8 * pad // 6), 8 * (pad + len(raw)) // 6
            for enc in (base64.b64encode, base64.urlsafe_b64encode):
                out.append(enc(b"\0" * pad + raw).decode()[first:stop])
    return [f for f in out if len(f) >= 16]


def views(text: str) -> list[str]:
    """A text as sent, and with its percent-encoding undone both ways."""
    return [text, unquote(text, "latin-1"), unquote_plus(text, "latin-1")]


def assert_hidden(text: str, hidden: tuple[str, ...], where: str) -> None:
    """Assert that no form in ``hidden`` (see forms()) appears in ``text``, as sent or
    percent-decoded, in any case."""
    seen = [v.lower() for v in views(text)]
    for form in hidden:
        form = form.lower()
        assert not any(form in v for v in seen), f"a secret appeared in {where}"


def read(connections: list[dict]) -> str:
    """Every byte the servers read from the given connections, as text to search."""
    return "\n".join(bytes(c["bytes"]).decode("latin-1") for c in connections)


def sent(recorded: list[dict]) -> str:
    """Everything a client sent in the recorded requests, as text to search: each method,
    path, raw URI, query string, header name and value, and body."""
    parts = []
    for r in recorded:
        parts += [r["method"], r["path"], r.get("uri", ""), r["query"], r["body"].decode("latin-1")]
        parts += [f"{k}: {v}" for k, v in r["headers"].items()]
    return "\n".join(parts)


# Runs the check (argv[2:]) and writes, to the file descriptor in argv[1], what it did.
# An audit hook records every file opened, every change to the file system, every
# socket connection, every name looked up and every process started, and the name of
# every environment variable read and any walk over the whole environment. The send
# methods of the socket class are wrapped, so every byte the check sends through them is
# kept, with the local address of each connection it made. The hook also records each
# socket Python creates and each send to an address (sendto, sendmsg), through the C
# socket too. The check speaks only HTTP over TCP connections it made, so a socket that
# is not TCP, or any send to an address, fails the run.
RUNNER = r"""
import sys
sys.dont_write_bytecode = True  # the runner's own imports are not the check's
import json, os, pkgutil, runpy, socket
sys.dont_write_bytecode = False
out_fd = int(sys.argv[1])
sys.argv = sys.argv[2:]
seen, streams, local = [], {}, []
_Environ = type(os.environ)
_getitem, _iter = _Environ.__getitem__, _Environ.__iter__
def text(value):
    return value.decode("latin-1") if isinstance(value, bytes) else str(value)
def getitem(self, key):
    seen.append(["env", text(key)])  # os.environb has bytes keys
    return _getitem(self, key)
def walk(self):
    seen.append(["env-walk", ""])
    return _iter(self)
_Environ.__getitem__, _Environ.__iter__ = getitem, walk
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
FS = {"os.mkdir", "os.rename", "os.replace", "os.remove", "os.rmdir", "os.chmod", "os.chown",
      "os.truncate", "os.symlink", "os.link", "os.utime", "shutil.rmtree", "shutil.copyfile"}
LOOKUP = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
          "socket.gethostbyaddr", "socket.getnameinfo"}
SPAWN = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
         "os.forkpty", "os.startfile", "pty.spawn"}
SEND_TO = {"socket.sendto", "socket.sendmsg"}
def hook(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        writes = (mode and any(m in mode for m in "wax+")) or (mode is None and flags & WRITE)
        seen.append(["write" if writes else "read", text(args[0])])
    elif event in FS:
        seen.append([event, text(args[0])])
    elif event == "socket.connect":
        addr = args[1]
        seen.append(["connect", list(addr)[:2] if isinstance(addr, tuple) else [text(addr)]])
    elif event in LOOKUP:
        seen.append(["lookup", text(args[0])])
    elif event in SPAWN:
        seen.append(["spawn", event])
    elif event == "socket.__new__":
        seen.append(["socket", [args[1], args[2], args[3]]])
    elif event in SEND_TO:
        addr = args[1]
        seen.append([event, list(addr)[:2] if isinstance(addr, tuple) else [text(addr)]])
def keep(sock, data):
    streams.setdefault(str(sock.fileno()), []).append(bytes(data).hex())
_S = socket.socket
_send, _sendall, _sendto, _sendmsg = _S.send, _S.sendall, _S.sendto, _S.sendmsg
_connect, _connect_ex = _S.connect, _S.connect_ex
def send(self, data, *a):
    keep(self, data)
    return _send(self, data, *a)
def sendall(self, data, *a):
    keep(self, data)
    return _sendall(self, data, *a)
def sendto(self, data, *a):
    keep(self, data)
    return _sendto(self, data, *a)
def sendmsg(self, buffers, *a):
    buffers = list(buffers)
    keep(self, b"".join(bytes(b) for b in buffers))
    return _sendmsg(self, buffers, *a)
def where(self):
    try:
        local.append(list(self.getsockname())[:2])
    except OSError:
        pass
def connect(self, addr):
    try:
        return _connect(self, addr)
    finally:
        where(self)
def connect_ex(self, addr):
    try:
        return _connect_ex(self, addr)
    finally:
        where(self)
_S.send, _S.sendall, _S.sendto, _S.sendmsg = send, sendall, sendto, sendmsg
_S.connect, _S.connect_ex = connect, connect_ex
sys.addaudithook(hook)
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    data = json.dumps({"events": seen, "streams": streams, "local": local}, default=text).encode()
    while data:
        data = data[os.write(out_fd, data):]
"""

# Events a run of the check may have. Anything else (a file written or changed, a process
# started, a send to an address) fails the run, whatever its result.
ALLOWED_EVENTS = {"read", "connect", "lookup", "env", "env-walk", "socket"}
# The socket type sits in the low bits; flags such as SOCK_NONBLOCK sit above them.
SOCKET_TYPE_MASK = 0xF
# A stream socket is TCP when its protocol is IPPROTO_TCP or the default, which the socket
# class records as 0 and the C socket as -1; another protocol, such as SCTP, is not TCP.
TCP_PROTOCOLS = (0, -1, socket.IPPROTO_TCP)


def run_check(*args: str, hidden: tuple[str, ...], cwd: pathlib.Path | None = None,
              env: dict | None = None) -> subprocess.CompletedProcess:
    """Run the check as an operator would, in its own process, and look at everything it
    did, whatever its result.

    Every run asserts that the check wrote and changed no file, started no process, made
    no socket but TCP ones, sent nothing to an address (sendto, sendmsg), and connected to
    and looked up only the hosts in its --url and API URL. It asserts that no secret in ``hidden`` (every form
    forms() gives) appears in what it printed, in any byte it sent through Python's socket
    class, in any name it looked up, in any request any server of the tests received while
    it ran, or in any byte such a server read from a connection opened while it ran; and
    that each of those connections was one the check made. A default run must not read
    KEYPER_SIGNING_KEY or walk the environment. The result also carries ``audit`` (the
    recorded events) and ``received`` (the requests the servers received).
    """
    run_env = dict(os.environ if env is None else env)
    first, first_connection = len(RECEIVED), len(CONNECTIONS)
    with tempfile.TemporaryFile() as record:
        # A non-zero exit is a result the tests read, not an error.
        proc = subprocess.run([sys.executable, "-c", RUNNER, str(record.fileno()), str(CHECK), *args],
                              capture_output=True, timeout=60, cwd=cwd, env=run_env, check=False,
                              pass_fds=(record.fileno(),))
        record.seek(0)
        what = record.read()
    # A request the check sent just before it ended can still be on its way to a server.
    def count():
        return len(RECEIVED), sum(len(c["bytes"]) for c in CONNECTIONS[first_connection:])

    deadline, seen = time.monotonic() + 1, None
    while seen != count() and time.monotonic() < deadline:
        seen = count()
        time.sleep(0.05)
    received, connections = RECEIVED[first:], CONNECTIONS[first_connection:]
    out, err = proc.stdout.decode("latin-1"), proc.stderr.decode("latin-1")
    proc.stdout, proc.stderr = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")
    assert what, "the check ended before the runner could say what it did"
    what = json.loads(what)
    # This module is not a test file, so pytest does not rewrite its asserts: each says
    # what it found.
    streams = "\n".join("".join(bytes.fromhex(c).decode("latin-1") for c in s) for s in what["streams"].values())
    looked_up = "\n".join(e[1] for e in what["events"] if e[0] == "lookup")
    RUNS.append({"output": out + err, "sent": streams, "looked up": looked_up, "received": received,
                 "connections": connections})

    assert_hidden(out + err, hidden, "the check's output")
    assert_hidden(streams, hidden, "what the check sent")
    assert_hidden(looked_up, hidden, "a name the check looked up")
    assert_hidden(sent(received), hidden, "a request a server received from the check")
    assert_hidden(read(connections), hidden, "the bytes a server read from the check")
    bad = [e for e in what["events"] if e[0] not in ALLOWED_EVENTS]
    assert not bad, f"the check wrote a file, started a process or sent to an address: {bad[:5]}"
    given = _given_hosts(args, run_env)
    bad = [e[1] for e in what["events"] if e[0] == "connect" and tuple(e[1]) not in given]
    assert not bad, f"the check connected to {bad[:5]}, not only to {sorted(given)}"
    bad = [e[1] for e in what["events"] if e[0] == "lookup" and e[1] not in {h for h, _ in given}]
    assert not bad, f"the check looked up {len(bad)} name(s) it was not given"
    ours = {tuple(a) for a in what["local"]}
    bad = [(r["server"], r["peer"]) for r in [*received, *connections] if tuple(r["peer"]) not in ours]
    assert not bad, f"a server received a connection the check's sockets did not make: {bad[:5]}"
    bad = [e[1] for e in what["events"] if e[0] == "socket" and not (
        e[1][0] in (socket.AF_INET, socket.AF_INET6) and e[1][1] & SOCKET_TYPE_MASK == socket.SOCK_STREAM
        and e[1][2] in TCP_PROTOCOLS)]
    assert not bad, f"the check made a socket that is not TCP (family, type, protocol): {bad[:5]}"
    if "--deep" not in args:
        bad = [e for e in what["events"] if e in (["env", "KEYPER_SIGNING_KEY"], ["env-walk", ""])]
        assert not bad, f"the default check read the signing key or the whole environment: {bad}"
    proc.audit, proc.received = what["events"], received
    return proc


def _given_hosts(args: tuple[str, ...], env: dict) -> set[tuple[str, int]]:
    """(host, port) of the --url and the API URL the check was given: --api-url, or with
    --deep, SHUTTER_GOVERNANCE_PROTOCOL_API_URL from its environment."""
    urls = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--url", "--api-url")]
    if "--deep" in args:
        urls.append(env.get("SHUTTER_GOVERNANCE_PROTOCOL_API_URL", ""))
    out = set()
    for url in urls:
        with contextlib.suppress(ValueError):
            parts = urlsplit(url)
            if parts.hostname:
                out.add((parts.hostname, parts.port or {"https": 443}.get(parts.scheme, 80)))
    return out


def lines(proc: subprocess.CompletedProcess) -> dict[str, str]:
    """``{check name: 'ok' | 'skipped' | 'WARN' | 'FAILED'}`` from the check's output."""
    found = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ok", "FAILED", "skipped", "WARN"):
            # A check that printed several lines keeps its worst one.
            rank = ("ok", "skipped", "WARN", "FAILED")
            if rank.index(parts[0]) >= rank.index(found.get(parts[1], "ok")):
                found[parts[1]] = parts[0]
    return found
