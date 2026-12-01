"""The session store's startup log says where Redis is, never its password.

``get_session_store()`` logged ``_redis_url()`` whole, and that URL carries
``REDIS_PASSWORD`` (``redis://:<password>@host:port/db``), so every
tool-generator start wrote the Redis password to its log. Bug class: a
connection URL with credentials written to a log. Each way a deployment can
give the password is covered, including the empty user name compose uses and
a password with ``@`` in it. All passwords are synthetic.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from types import SimpleNamespace

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils import session_store  # noqa: E402

_ENV = ("REDIS_URL", "REDIS_HOST", "REDIS_PORT", "REDIS_DB", "REDIS_PASSWORD")


class _Client:
    async def ping(self) -> bool:
        return True


@pytest.mark.parametrize(
    "env, secrets",
    [
        ({"REDIS_HOST": "redis-a", "REDIS_PASSWORD": "pw-compose"}, ["pw-compose"]),
        ({"REDIS_URL": "redis://:pw-no-user@redis-a:6379/0"}, ["pw-no-user"]),
        ({"REDIS_URL": "redis://default:pw-user@redis-a:6379/0"}, ["pw-user"]),
        ({"REDIS_URL": "rediss://default:pw-tls@redis-a:6380/0"}, ["pw-tls"]),
        ({"REDIS_HOST": "redis-a", "REDIS_PASSWORD": "pw-left@pw-right"}, ["pw-left", "pw-right"]),
        ({"REDIS_URL": "redis://redis-a:6379/0?password=pw-query"}, ["pw-query"]),
    ],
)
def test_the_redis_password_is_not_logged(env, secrets, monkeypatch, caplog):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen: list[str] = []

    def _from_url(url, **_):
        seen.append(url)
        return _Client()

    monkeypatch.setattr(session_store, "_redis", SimpleNamespace(from_url=_from_url))
    session_store._reset_store_for_tests(None)
    caplog.set_level(logging.DEBUG, logger=session_store.logger.name)
    try:
        store = asyncio.run(session_store.get_session_store())
    finally:
        session_store._reset_store_for_tests(None)

    assert isinstance(store, session_store.RedisSessionStore)
    # Control: Redis itself still gets the password, so the log had it to leak.
    assert seen and all(s in seen[0] for s in secrets)
    started = [r.getMessage() for r in caplog.records if "session store: Redis at" in r.getMessage()]
    assert len(started) == 1 and "redis-a" in started[0]
    for s in secrets:
        assert s not in caplog.text
