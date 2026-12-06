"""Verify that the development dependencies can resolve an address."""

from asyncio import Runner, SelectorEventLoop
from socket import AF_INET
from unittest import TestCase

from aiohttp.resolver import AsyncResolver


class DevelopmentDNSTest(TestCase):
    """Exercise the asynchronous resolver used by the integration's HTTP client."""

    def test_resolver_accepts_loopback(self) -> None:
        """Resolve a numeric loopback address without depending on external DNS."""

        async def resolve_loopback():
            resolver = AsyncResolver()
            try:
                return await resolver.resolve("127.0.0.1", family=AF_INET)
            finally:
                await resolver.close()

        with Runner(loop_factory=SelectorEventLoop) as runner:
            addresses = runner.run(resolve_loopback())

        self.assertIn("127.0.0.1", {address["host"] for address in addresses})
