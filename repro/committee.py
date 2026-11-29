"""Three keypers and a coordinator from Shutter's voting suite, run in one process.

Each keyper is the suite's own ``build_keyper_app``, served over HTTP on 127.0.0.1 by
werkzeug's ``make_server``. The coordinator is the suite's own ``AutoDKG``, which bootstraps
the keypers, runs the key generation and drives the vote count over those HTTP calls. This
is how the suite's own tests stand up a committee (``tests/test_coordinator_tally.py``).

Three things are test doubles, so that the set needs no database, chain or network:
the data layer is the suite's in-memory adapter (behind a lock, see ``_OneCallAtATime``),
eligibility is the suite's stub issuer, and the election's clock is a ``ManualClock`` that
the reproductions move by hand. A keyper's wall clock can be shifted for the bootstrap
check (see ``_KeyperWallClock``).

A keyper keeps its state in a folder, as the container does on its volume. A restart
builds a fresh app from the same signing key and the same folder, on the same port, so
memory is gone and only the files remain, which is what a process restart does.
"""

from __future__ import annotations

import pathlib
import shutil
import threading
import time

import requests
from werkzeug.serving import make_server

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
from shutter_governance_protocol.services.keyper import build_keyper_app
from shutter_governance_protocol.services.keyper import keyper_bootstrap

N, T = 3, 2  # three keypers; any 2 of them can decrypt

# The election's timeline, on the ManualClock: voting opens at 1000 and closes at 2000.
VOTING_START, VOTING_END = 1000, 2000
# The coordinator waits at most 300 s between key generation attempts (its backoff_cap_s
# default), so moving the clock on by more than that lets the next scan try again.
PAST_BACKOFF_S = 301

# The coordinator's scan results at which a key generation or a count has ended.
DKG_DONE = ("finalized", "dkg_failed", "dkg_complaint")
TALLY_DONE = ("tallied", "tally_abandoned", "tally_stalled", "complete")


class ManualClock:
    """A clock that only moves when it is set. The suite's tests use one of the same
    shape; it lives in their conftest, not in the package, so it is kept here."""

    def __init__(self, t: int = 0):
        self.t = t

    def __call__(self) -> int:
        return self.t

    def set(self, t: int) -> None:
        self.t = t


class _KeyperWallClock:
    """Stands in for the ``time`` module inside the suite's ``keyper_bootstrap``, the one
    place a keyper reads its wall clock: to judge whether the coordinator's bootstrap
    message is fresh. The three keypers share one process, so the offset of the keyper
    that is answering is kept per thread: werkzeug serves each request on its own thread,
    and the keyper reads the clock on that thread. With no offset this is the real time."""

    def __init__(self):
        self._local = threading.local()

    def time(self) -> float:
        return time.time() + getattr(self._local, "offset", 0)

    def __getattr__(self, name):
        return getattr(time, name)

    def serve_with_offset(self, wsgi_app, offset_s: int):
        def app(environ, start_response):
            self._local.offset = offset_s
            try:
                return wsgi_app(environ, start_response)
            finally:
                self._local.offset = 0

        return app


_KEYPER_WALL_CLOCK = _KeyperWallClock()


class _OneCallAtATime:
    """The suite's in-memory data layer, taking one call at a time. The adapter is written
    for a single thread, but here the keypers' background aggregation threads and the
    coordinator call it at once. Without the lock, a coordinator scan sometimes fails with
    "dictionary changed size during iteration" (in ``_aggregate_groups``) and is retried
    on the next poll, which changes what the run logs from one run to the next."""

    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.RLock()

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if not callable(value):
            return value

        def call(*args, **kwargs):
            with self._lock:
                return value(*args, **kwargs)

        return call


class Committee:
    """Three keypers, the coordinator, and the election they serve. Every key is
    generated fresh when the committee is made."""

    def __init__(self, workdir: pathlib.Path):
        self.clock = ManualClock(0)
        self.dl = _OneCallAtATime(InMemoryDataLayer(clock=self.clock))
        self.coordinator = Signer.generate()  # also the result publisher
        self.admin = Signer.generate()
        self.gateway = Signer.generate()
        self.signers = {i: Signer.generate() for i in range(1, N + 1)}
        self.state_dirs = {i: workdir / f"keyper{i}" for i in range(1, N + 1)}
        elig_sk, _ = schnorr.keygen()
        self.elig = StubEligibilityService(elig_sk)
        self._servers: dict = {}
        self.ports: dict[int, int] = {}
        self.urls: dict[int, str] = {}
        self.watcher = AutoDKG(self.dl, self.coordinator, clock=self.clock)
        for i in range(1, N + 1):
            self.start(i)

    # -- keyper processes ------------------------------------------------------ #

    def start(self, i: int, *, coordinator_identity: bytes | None = None, clock_offset_s: int = 0) -> None:
        """Start keyper ``i`` on its port, from its state folder. ``coordinator_identity``
        is the address it trusts to bootstrap it, as COORDINATOR_IDENTITY sets it in the
        container; by default the committee's real coordinator. ``clock_offset_s`` sets
        how far this keyper's wall clock is from the true time."""
        trusted = self.coordinator.identity if coordinator_identity is None else coordinator_identity
        app = build_keyper_app(self.signers[i], self.dl, trusted,
                               clock=self.clock, state_dir=self.state_dirs[i])
        if clock_offset_s:
            keyper_bootstrap.time = _KEYPER_WALL_CLOCK
            app.wsgi_app = _KEYPER_WALL_CLOCK.serve_with_offset(app.wsgi_app, clock_offset_s)
        srv = make_server("127.0.0.1", self.ports.get(i, 0), app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._servers[i] = srv
        self.ports[i] = srv.server_port
        self.urls[i] = f"http://127.0.0.1:{srv.server_port}"

    def stop(self, i: int) -> None:
        """Stop keyper ``i``: its port refuses connections and its memory is gone."""
        srv = self._servers.pop(i, None)
        if srv is not None:
            srv.shutdown()
            srv.server_close()

    def restart(self, i: int, *, empty: bool = False, coordinator_identity: bytes | None = None,
                clock_offset_s: int = 0) -> None:
        """Restart keyper ``i``. With ``empty``, its state folder is gone first, as when
        a container comes back on a new or wiped volume."""
        self.stop(i)
        if empty:
            shutil.rmtree(self.state_dirs[i], ignore_errors=True)
        self.start(i, coordinator_identity=coordinator_identity, clock_offset_s=clock_offset_s)

    def shutdown(self) -> None:
        for i in list(self._servers):
            self.stop(i)

    def health(self, i: int) -> tuple[int, dict]:
        r = requests.get(self.urls[i] + "/health", timeout=10)
        return r.status_code, r.json()

    def status(self, i: int) -> dict:
        return requests.get(self.urls[i] + "/status", timeout=10).json()

    # -- the election ------------------------------------------------------------ #

    def register(self) -> bytes:
        """Register an election served by the three keypers, as the admin does."""
        cfg = ElectionConfig(
            election_id=(self.dl._next_id + 1).to_bytes(32, "big"), num_candidates=3, budget=3,
            mode=Mode.EXACT, variant=Variant.A, weighted=True, duplicate_policy=DuplicatePolicy.LAST_WINS,
            voting_start=VOTING_START, voting_end=VOTING_END, threshold=Threshold(t=T, n=N),
            keypers=tuple(KeyperIdentity(signing_key=self.signers[i].identity, url=self.urls[i])
                          for i in range(1, N + 1)),
            eligibility_key=self.elig.eligibility_key, result_publisher_key=self.coordinator.identity,
            gateway_keys=(self.gateway.identity,), admin_key=self.admin.identity, protocol_version="v1",
        )
        return self.dl.register_election(cfg, self.admin.sign_register(cfg))

    def run_dkg(self, eid: bytes) -> list[str]:
        """Scan as the coordinator does until the key generation ends, moving the clock
        past the coordinator's back-off after each failed try. Once voting has opened
        without a key, the election has failed. Returns each scan's result."""
        outcomes = []
        while True:
            outcome = self.watcher.scan_once()[eid.hex()]
            outcomes.append(outcome)
            if outcome in DKG_DONE or self.clock() >= VOTING_START:
                return outcomes
            self.clock.set(self.clock() + PAST_BACKOFF_S)

    def key_finalized(self, eid: bytes) -> bool:
        return self.dl.get_finalized_key(eid) is not None

    def _ballot(self, eid: bytes, votes: list[int], pseudonym: bytes, weight: int) -> BallotEnvelope:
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
        """Two ballots, all three points each: weight 2 on candidate 0 and weight 5 on
        candidate 1, so the expected totals are [6, 15, 0]."""
        self.clock.set((VOTING_START + VOTING_END) // 2)
        for votes, pseudonym, weight in (([3, 0, 0], b"\x01" * 32, 2), ([0, 3, 0], b"\x02" * 32, 5)):
            gateway.submit_ballot(self.dl, eid, self._ballot(eid, votes, pseudonym, weight),
                                  clock=self.clock, gateway_signer=self.gateway)

    def tally(self, eid: bytes) -> str:
        """Close voting and poll the coordinator, as the running service does, until the
        count ends. Returns the last scan's result."""
        self.clock.set(VOTING_END + 500)
        outcome = None
        for _ in range(400):
            outcome = self.watcher.scan_once()[eid.hex()]
            if outcome in TALLY_DONE:
                break
            time.sleep(0.05)  # the keypers compute their aggregates in the background
        return outcome

    def totals(self, eid: bytes) -> list[int] | None:
        result = self.dl.get_result(eid)
        return None if result is None else list(result.totals)

    def decryption_shares(self, eid: bytes) -> int:
        return len(self.dl.list_decryption_shares(eid))
