"""Which tokens decode_access_token() accepts.

A valid signature only proves which key signed a token. These pin down the rest:
the issuer must be the auth-api we discovered, the audience must be ours, and a
key we haven't seen makes us look again, but not on every request.

The discovery fetch is stubbed, so nothing here touches the network, and the
clock is ours, so the tests move time on by hand.
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from app import authenctication as auth

ISSUER = "https://campfire.example/api/auth"
OTHER_ISSUER = "https://campfire.other.example/api/auth"
REQUEST = SimpleNamespace(base_url="http://testserver")


def _key(kid: str) -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": kid})


KEY = _key("current")
NEW_KEY = _key("rotated")


def _token(key: RSAKey = KEY, **claims) -> str:
    now = int(time.time())
    base = {"iss": ISSUER, "aud": "wsj27", "sub": "x", "iat": now, "exp": now + 300}
    base.update(claims)
    base = {k: v for k, v in base.items() if v is not None}
    return jwt.encode({"alg": "RS256", "kid": key.kid}, base, key)


def _server(*keys: RSAKey, issuer: str = ISSUER) -> auth._AuthServer:
    keyset = KeySet.import_key_set({"keys": [k.as_dict(private=False) for k in keys]})
    return auth._AuthServer(issuer=issuer, keyset=keyset)


@pytest.fixture
def discovery(monkeypatch):
    """Stub the discovery fetch and the clock.

    Set `.serves` to what auth-api publishes, and add to `.now` to move time on.
    """
    state = SimpleNamespace(serves=_server(KEY), fetches=0, now=1000.0)

    async def _fake_fetch(base):
        state.fetches += 1
        await asyncio.sleep(0)  # lets concurrent requests pile up behind the lock
        return state.serves

    monkeypatch.setattr(auth, "_fetch_auth_server", _fake_fetch)
    monkeypatch.setattr(auth, "_auth_server_cache", {})
    monkeypatch.setattr(auth, "_key_fetch_lock", asyncio.Lock())
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: state.now))
    return state


def _decode(token: str) -> dict:
    return asyncio.run(auth.decode_access_token(token, REQUEST))


def _status(token: str) -> int:
    with pytest.raises(HTTPException) as exc:
        _decode(token)
    return exc.value.status_code


def test_accepts_own_token(discovery):
    assert _decode(_token())["sub"] == "x"


def test_rejects_another_issuer_with_the_same_key(discovery):
    # The case that matters: another environment's auth-api signing with our key.
    assert _status(_token(iss=OTHER_ISSUER)) == 401


@pytest.mark.parametrize("claims", [{"iss": None}, {"aud": None}, {"aud": "wsj27-impersonation"}, {"aud": "other"}])
def test_rejects_missing_or_wrong_claims(discovery, claims):
    assert _status(_token(**claims)) == 401


def test_unknown_key_fetches_the_key_set_again(discovery):
    _decode(_token())  # caches the old key set
    discovery.serves = _server(NEW_KEY)
    discovery.now += auth._KEY_RETRY_SECONDS

    assert _decode(_token(NEW_KEY))["sub"] == "x"
    assert discovery.fetches == 2


def test_a_fetch_still_lacking_the_key_is_retried_seconds_later(discovery):
    # auth-api's rolling update: the first fetch reaches the old pod.
    _decode(_token())
    discovery.now += 3600
    assert _status(_token(NEW_KEY)) == 401
    assert discovery.fetches == 2

    discovery.serves = _server(KEY, NEW_KEY)
    discovery.now += 1
    assert _status(_token(NEW_KEY)) == 401  # too soon to fetch again
    discovery.now += auth._KEY_RETRY_SECONDS
    assert _decode(_token(NEW_KEY))["sub"] == "x"
    assert discovery.fetches == 3


def test_unknown_keys_refetch_at_most_once_per_retry_interval(discovery):
    _decode(_token())
    stranger = _key("stranger")
    for _ in range(5):
        assert _status(_token(stranger)) == 401
    assert discovery.fetches == 1  # the first fetch is younger than the retry interval


def test_unknown_keys_refetch_at_most_n_times_a_minute(discovery):
    _decode(_token())
    stranger = _key("stranger")
    for _ in range(60):  # one token a second for a minute
        discovery.now += 1
        assert _status(_token(stranger)) == 401
    # The first fetch is a minute old by the last token, so it no longer counts.
    assert discovery.fetches == auth._KEY_FETCHES_PER_MINUTE + 1


def test_a_burst_of_new_key_tokens_fetches_once(discovery):
    _decode(_token())
    discovery.serves = _server(KEY, NEW_KEY)
    discovery.now += 3600

    async def burst():
        return await asyncio.gather(*(auth.decode_access_token(_token(NEW_KEY), REQUEST) for _ in range(10)))

    assert all(claims["sub"] == "x" for claims in asyncio.run(burst()))
    assert discovery.fetches == 2


def test_failed_refresh_keeps_the_cached_keys(discovery):
    _decode(_token())
    discovery.serves = None
    discovery.now += auth._KEY_RETRY_SECONDS

    assert _status(_token(_key("stranger"))) == 401
    assert discovery.fetches == 2
    assert _decode(_token())["sub"] == "x"  # still verifying with what we had


def test_no_discovery_is_503(discovery):
    discovery.serves = None
    assert _status(_token()) == 503
