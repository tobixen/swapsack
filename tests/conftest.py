"""Shared pytest configuration.

The unit suite runs under ``filterwarnings = ["error"]`` (see pyproject) so
deprecations/misconfig surface as failures. The opt-in ``network`` integration
tests do real HTTP I/O, and niquests/urllib3 keep-alive sockets are released by
the garbage collector *after* the session is already closed. pytest's
unraisable-exception hook then re-raises that ``ResourceWarning`` and attributes
it to whichever ``network`` test happens to be running when the GC fires — which
flaked the "Integration (network)" CI job intermittently (e.g. pinned on
``test_btc_testnet_send_broadcast`` though any network call could be the source).

The socket *is* released; only the teardown timing is nondeterministic. The
per-item ``ignore::ResourceWarning`` filter below covers a GC that fires *during*
a network test, but not one that fires *after the last test* — between teardown
and pytest's unraisable-exception flush at ``pytest_unconfigure`` — which is the
window that intermittently reddened the "Integration (network)" job. So we also
force the reclamation deterministically in each network test's teardown (which
still runs inside that item's filter scope), draining the sockets before they
can leak into the unfiltered session-teardown window.

Both are scoped narrowly to ``network``-marked tests, so a genuine
leaked-resource (or any other unraisable) in the unit suite still fails as before.

The other direction is the offline guard below: everything *without* the
``network`` marker is refused a connection outright, so a test that forgets to
mock a call fails loudly and by name instead of quietly doing live I/O.
"""

from __future__ import annotations

import gc
import socket

import grpc
import pytest


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    for item in items:
        if item.get_closest_marker("network"):
            item.add_marker(pytest.mark.filterwarnings("ignore::ResourceWarning"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item):
    """Skip, not fail, a ``network`` test whose service says it is down.

    A :class:`~swapsack.net.ServiceUnavailable` (or THORChain/Maya's
    :class:`~swapsack.thorchain.TradingHalted`) is the remote stating an outage
    (Chainflip's safe mode after the 2026-11-21 exploit kept the scheduled job
    red): nothing this repo can fix, and a red job that is always red hides
    the failure that is ours. The skip carries the server's reason, so the
    outage stays visible in the summary. Unit tests are not touched.

    This also means the release workflow, which runs ``-m network``, is not
    blocked by a third party's outage: deliberate, but those checks did not
    run for that release.
    """
    from swapsack.net import ServiceUnavailable
    from swapsack.thorchain import TradingHalted

    try:
        return (yield)
    except (ServiceUnavailable, TradingHalted) as exc:
        if not item.get_closest_marker("network"):
            raise
        pytest.skip(f"service down: {exc}")


@pytest.fixture(autouse=True)
def _drain_keepalive_sockets(request: pytest.FixtureRequest):
    """Force GC of niquests/urllib3 keep-alive sockets in a network test's teardown.

    ``Session.close()`` does not eagerly close pooled keep-alive sockets; the GC
    does. Running ``gc.collect()`` here — still inside the item's
    ``ignore::ResourceWarning`` scope — finalizes them deterministically so none
    survives into the session-teardown window where the warning would be re-raised.
    """
    yield
    if request.node.get_closest_marker("network"):
        gc.collect()


class NetworkAccessInUnitTest(BaseException):
    """A test without the ``network`` marker tried to open a connection.

    Deliberately a ``BaseException`` and not an ``OSError``: every HTTP client in
    the tree (and niquests/urllib3 underneath) catches connection errors and
    retries or rewraps them, which would bury the message that names the
    offending test. Inheriting outside the ``Exception`` tree makes the guard
    un-swallowable, so the leak is reported where it happened.
    """


def _refuse(nodeid: str, what: str):
    def blocked(*_args: object, **_kwargs: object):
        raise NetworkAccessInUnitTest(
            f"{nodeid} tried to reach the network via {what}. The default suite "
            "is offline: mock the call, or mark the test @pytest.mark.network "
            "(opt-in, excluded by default)."
        )

    return blocked


@pytest.fixture(autouse=True)
def _offline_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Refuse outbound connections in every test that is not ``network``-marked.

    Two seams are needed, not one. ``socket.socket.connect`` covers the HTTP
    clients (niquests/urllib3 build the socket in Python), but grpcio — ZEC's
    lightwalletd transport — connects from its C core and does *not* go through
    the Python socket object: with ``socket.socket.connect`` patched to raise, a
    real channel to ``zec.rocks:443`` still came up. So the grpc channel
    factories are blocked separately.

    That leaves any other C-level client as an unguarded hole, which is why
    ``unshare -rn -- uv run --no-sync pytest -q`` remains the belt-and-braces
    check: it is the kernel saying no, rather than us.
    """
    if request.node.get_closest_marker("network"):
        yield
        return
    nodeid = request.node.nodeid
    monkeypatch.setattr(socket.socket, "connect", _refuse(nodeid, "socket.connect"))
    monkeypatch.setattr(
        socket.socket, "connect_ex", _refuse(nodeid, "socket.connect_ex")
    )
    monkeypatch.setattr(
        socket, "create_connection", _refuse(nodeid, "socket.create_connection")
    )
    monkeypatch.setattr(grpc, "secure_channel", _refuse(nodeid, "grpc.secure_channel"))
    monkeypatch.setattr(
        grpc, "insecure_channel", _refuse(nodeid, "grpc.insecure_channel")
    )
    yield


class FakeSession:
    """Stands in for ``niquests.Session``: scripted outcomes, recorded calls.

    This is the seam to patch when a test wants to steer a client's HTTP. Its
    own ``_get``/``_get_with_fallback`` are *not*: the retry and endpoint-
    failover loops live there (``swapsack.net``), so replacing them tests a
    client that no longer exists.

    Each call pops the next outcome — an exception to raise, or an object to
    return — and falls back to ``"ok"`` once the script runs out.
    """

    def __init__(self, *outcomes: object) -> None:
        self._outcomes = list(outcomes)
        self.gets: list[str] = []
        self.posts: list[str] = []
        self.timeouts: list[float] = []
        # Query parameters and the rest, recorded per call: a client that drops
        # them still sends a URL, so only this can tell the difference.
        self.kwargs: list[dict[str, object]] = []

    def _next(self, url: str, recorded: list[str], timeout: float) -> object:
        recorded.append(url)
        self.timeouts.append(timeout)
        outcome = self._outcomes.pop(0) if self._outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url: str, timeout: float = 0, **kwargs: object) -> object:
        self.kwargs.append(kwargs)
        return self._next(url, self.gets, timeout)

    def post(self, url: str, timeout: float = 0, **kwargs: object) -> object:
        self.kwargs.append(kwargs)
        return self._next(url, self.posts, timeout)


class FakeResponse:
    """A scripted HTTP *answer*: a status the retry loop reads, and headers.

    Only what ``swapsack.net`` looks at. A plain string outcome from
    ``FakeSession`` stands for "some response the loop passes straight
    through"; this is for the statuses it must act on (429/503) and for the
    ``Retry-After`` that comes with them, plus the body that says who refused.
    """

    def __init__(self, status_code: int, text: str = "", **headers: str) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = {k.replace("_", "-"): v for k, v in headers.items()}


# Shaped like a real Esplora /tx response, with synthetic addresses: a partial
# send (one recipient + one change output), the case a sweep never produces.
# Lives here rather than in a test module because two suites use it — and
# ``import tests.…`` collides with the ``tests`` package bitcoinlib installs.
ESPLORA_TX_PARTIAL_SEND = {
    "txid": "cc" * 32,
    "size": 226,
    "weight": 561,
    "fee": 160,
    "status": {"confirmed": True, "block_height": 959260},
    "vin": [
        {
            "prevout": {
                "scriptpubkey_type": "v0_p2wpkh",
                "scriptpubkey_address": "bc1qspender",
                "value": 2_010_000,
            }
        }
    ],
    "vout": [
        {
            "scriptpubkey_type": "p2pkh",
            "scriptpubkey_address": "1Recipient",
            "value": 1_527_000,
        },
        {
            "scriptpubkey_type": "v0_p2wpkh",
            "scriptpubkey_address": "bc1qchange",
            "value": 482_840,
        },
    ],
}


@pytest.fixture
def esplora_tx_partial_send() -> dict:
    return ESPLORA_TX_PARTIAL_SEND


# --- Chainflip vault swaps ---------------------------------------------------
#
# A vault swap pays a protocol vault with the swap's whole intention encoded in
# the OP_RETURN. Two suites decode those 48 bytes -- the gate (``test_verify``)
# and ``status`` (``test_cli``) -- so the builder lives here: a byte layout
# written out in two test modules is a layout that will drift in one of them.

CF_DEST20 = bytes.fromhex("000000000000000000000000000000000000dead")
CF_VAULT = "bc1p5rrs3gd9tlzucafucuj5jgvaj7rdtgn6je28y44wvvrv4d0vpsdslmnctx"
CF_VAULTS = frozenset(
    {CF_VAULT, "bc1p50rzjffd3ac87492wsrefdmyqtyfthfjse9ypeg2pf5l95zclsaq8g9pc5"}
)
CF_MIN_OUT = 3 * 10**18


def chainflip_vault_payload(
    version=1,
    asset_id=1,
    dest=CF_DEST20,
    retry=100,
    min_out=CF_MIN_OUT,
    oracle=255,
    chunks=1,
    interval=2,
    boost=0,
    broker=0,
    affiliates=b"\x00",
) -> bytes:
    """The 48 bytes a Chainflip vault swap carries in its OP_RETURN.

    Kept honest by ``test_payload_helper_matches_a_live_chainflip_encoding``,
    which compares the defaults against an encoding recorded from mainnet.
    """
    return (
        bytes([version, asset_id])
        + dest
        + retry.to_bytes(2, "little")
        + min_out.to_bytes(16, "little")
        + bytes([oracle])
        + chunks.to_bytes(2, "little")
        + interval.to_bytes(2, "little")
        + bytes([boost, broker])
        + affiliates
    )


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Swallow the backoff, and record what it would have slept."""
    slept: list[float] = []
    monkeypatch.setattr("swapsack.net.time.sleep", slept.append)
    return slept
