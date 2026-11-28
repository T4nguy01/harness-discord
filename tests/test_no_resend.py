"""Un message dont l'envoi échoue en 5xx ou en erreur réseau n'est jamais renvoyé : il est peut-être déjà posté."""
import asyncio

import pytest

from harness_discord.discord_api import DiscordError
from harness_discord.follow import FollowMixin


class Rest:
    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    async def send(self, channel, text, components=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"id": "M1"}


class Bot(FollowMixin):
    def __init__(self, rest):
        self.rest = rest


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def quick(*_a, **_k):
        return None
    monkeypatch.setattr(asyncio, "sleep", quick)


def test_server_error_is_not_resent():
    rest = Rest([DiscordError(500, "boom")])
    assert asyncio.run(Bot(rest).send_retry("C1", "bonjour")) is None
    assert rest.calls == 1


def test_network_error_is_not_resent():
    rest = Rest([DiscordError(0, "network")])
    assert asyncio.run(Bot(rest).send_retry("C1", "bonjour")) is None
    assert rest.calls == 1


def test_rate_limit_is_resent():
    rest = Rest([DiscordError(429, {"retry_after": 0.01})])
    assert asyncio.run(Bot(rest).send_retry("C1", "bonjour")) == {"id": "M1"}
    assert rest.calls == 2
