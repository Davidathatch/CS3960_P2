"""App tests against a fake DynamoDB (moto), so they need no AWS account.

Run from app/:  uv run python -m unittest discover -s tests
"""

import asyncio
import os
import socket
import unittest
from unittest.mock import patch

import boto3
import httpx
from moto import mock_aws

import app as shortener
from app import app

TABLE = "links-test"
REGION = "us-west-2"


class UrlShortenerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(
            os.environ,
            {
                "TABLE_NAME": TABLE,
                "AWS_REGION": REGION,
                # Fake credentials so boto3 never looks for real ones.
                "AWS_ACCESS_KEY_ID": "testing",
                "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_SESSION_TOKEN": "testing",
            },
        )
        self.env.start()
        self.aws = mock_aws()
        self.aws.start()
        # The app caches its client; drop it so it's rebuilt inside the mock.
        # Same for the link cache, so every test starts with an empty one.
        shortener.dynamodb.cache_clear()
        shortener.link_cache.cache_clear()

        self.ddb = boto3.client("dynamodb", region_name=REGION)
        self.ddb.create_table(
            TableName=TABLE,
            AttributeDefinitions=[{"AttributeName": "code", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "code", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )

    def tearDown(self):
        shortener.dynamodb.cache_clear()
        shortener.link_cache.cache_clear()
        self.aws.stop()
        self.env.stop()

    async def asyncSetUp(self):
        transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def create(self, url="https://www.utah.edu/"):
        response = await self.client.post("/links", json={"url": url})
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def test_home_page(self):
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("URL Shortener", response.text)

    async def test_health(self):
        response = await self.client.get("/health")
        self.assertEqual(response.json(), {"status": "ok"})

    async def test_backend(self):
        with patch.dict(os.environ, {"BACKEND_ID": "i-test123"}):
            response = await self.client.get("/backend")

        self.assertEqual(
            response.json(),
            {
                "backend": "i-test123",
                "hostname": socket.gethostname(),
                "pid": os.getpid(),
            },
        )

    async def test_create_list_redirect_and_stats(self):
        link = await self.create()

        listed = await self.client.get("/links")
        self.assertEqual(listed.json()["links"][0]["code"], link["code"])

        redirected = await self.client.get(link["short_url"], follow_redirects=False)
        self.assertEqual(redirected.status_code, 307)
        self.assertEqual(redirected.headers["location"], "https://www.utah.edu/")

        stats = await self.client.get(f"/stats/{link['code']}")
        self.assertEqual(stats.json()["clicks"], 1)

    async def test_link_is_stored_in_dynamodb(self):
        # What makes links work across instances: the item lives in the shared
        # table, not in this process's memory.
        link = await self.create()
        item = self.ddb.get_item(TableName=TABLE, Key={"code": {"S": link["code"]}})["Item"]
        self.assertEqual(item["url"]["S"], "https://www.utah.edu/")
        self.assertEqual(item["clicks"]["N"], "0")

    async def test_resolves_link_created_elsewhere(self):
        # Simulates another instance having created the link.
        self.ddb.put_item(
            TableName=TABLE,
            Item={"code": {"S": "abc123"}, "url": {"S": "https://example.com/"}, "clicks": {"N": "4"}},
        )
        redirected = await self.client.get("/u/abc123", follow_redirects=False)
        self.assertEqual(redirected.headers["location"], "https://example.com/")

        stats = await self.client.get("/stats/abc123")
        self.assertEqual(stats.json()["clicks"], 5)

    async def test_unknown_code_is_404(self):
        self.assertEqual((await self.client.get("/u/nope00", follow_redirects=False)).status_code, 404)
        self.assertEqual((await self.client.get("/stats/nope00")).status_code, 404)

    async def test_duplicate_code_retries_with_new_code(self):
        # Another instance already owns "taken1"; the conditional write must
        # reject it, and the app must retry with a fresh code.
        self.ddb.put_item(
            TableName=TABLE,
            Item={"code": {"S": "taken1"}, "url": {"S": "https://example.com/"}, "clicks": {"N": "7"}},
        )
        with patch.object(shortener, "make_code", side_effect=["taken1", "fresh1"]):
            link = await self.create("https://www.utah.edu/")

        self.assertEqual(link["code"], "fresh1")
        existing = self.ddb.get_item(TableName=TABLE, Key={"code": {"S": "taken1"}})["Item"]
        self.assertEqual(existing["url"]["S"], "https://example.com/")  # not overwritten
        self.assertEqual(existing["clicks"]["N"], "7")

    async def test_gives_up_after_repeated_collisions(self):
        self.ddb.put_item(
            TableName=TABLE,
            Item={"code": {"S": "taken1"}, "url": {"S": "https://example.com/"}, "clicks": {"N": "0"}},
        )
        with patch.object(shortener, "make_code", return_value="taken1"):
            response = await self.client.post("/links", json={"url": "https://www.utah.edu/"})
        self.assertEqual(response.status_code, 503)

    async def test_rejects_non_http_url(self):
        response = await self.client.post("/links", json={"url": "not-a-url"})
        self.assertEqual(response.status_code, 422)
        response = await self.client.post("/links", json={"url": "javascript:alert(1)"})
        self.assertEqual(response.status_code, 422)

    async def test_counts_concurrent_redirects(self):
        link = await self.create()

        responses = await asyncio.gather(
            *(self.client.get(link["short_url"], follow_redirects=False) for _ in range(100))
        )
        self.assertTrue(all(response.status_code == 307 for response in responses))

        response = await self.client.get(f"/stats/{link['code']}")
        self.assertEqual(response.json()["clicks"], 100)

    # ---------- per-instance cache ----------

    async def redirect_twice(self, code):
        """Two redirects, counting how many times the app read DynamoDB."""
        with patch.object(shortener, "get_url", wraps=shortener.get_url) as reads:
            first = await self.client.get(f"/u/{code}", follow_redirects=False)
            second = await self.client.get(f"/u/{code}", follow_redirects=False)
        return first, second, reads.call_count

    async def test_cache_is_off_by_default(self):
        link = await self.create()
        first, second, reads = await self.redirect_twice(link["code"])

        self.assertEqual(reads, 2)  # every redirect reads the table
        self.assertNotIn("x-cache", first.headers)
        self.assertNotIn("x-cache", second.headers)

    async def test_cache_hit_skips_the_read_but_still_counts_the_click(self):
        link = await self.create()
        with patch.dict(os.environ, {"CACHE_ENABLED": "true"}):
            first, second, reads = await self.redirect_twice(link["code"])
            cache_stats = (await self.client.get("/cache-stats")).json()

        self.assertEqual(reads, 1)
        self.assertEqual(first.headers["x-cache"], "MISS")
        self.assertEqual(second.headers["x-cache"], "HIT")
        self.assertEqual(second.headers["location"], "https://www.utah.edu/")
        self.assertEqual((await self.client.get(f"/stats/{link['code']}")).json()["clicks"], 2)
        self.assertEqual(
            {k: cache_stats[k] for k in ("enabled", "hits", "misses", "entries")},
            {"enabled": True, "hits": 1, "misses": 1, "entries": 1},
        )

    async def test_unknown_code_is_not_cached(self):
        with patch.dict(os.environ, {"CACHE_ENABLED": "true"}):
            first, second, reads = await self.redirect_twice("nope00")

        self.assertEqual((first.status_code, second.status_code), (404, 404))
        self.assertEqual(reads, 2)
        self.assertEqual(shortener.link_cache().stats()["entries"], 0)

    async def test_cache_size_comes_from_the_environment(self):
        with patch.dict(os.environ, {"CACHE_MAX_ENTRIES": "7", "CACHE_TTL_SECONDS": "5"}):
            stats = shortener.link_cache().stats()
        self.assertEqual((stats["max_entries"], stats["ttl_seconds"]), (7, 5.0))


class LinkCacheTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        clock = patch.object(shortener, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_entry_expires_after_the_ttl(self):
        cache = shortener.LinkCache(max_entries=10, ttl_seconds=60)
        cache.put("abc123", "https://example.com/")

        self.now += 59
        self.assertEqual(cache.get("abc123"), "https://example.com/")
        self.now += 2
        self.assertIsNone(cache.get("abc123"))
        self.assertEqual(cache.stats()["entries"], 0)

    def test_evicts_the_least_recently_used_link_when_full(self):
        cache = shortener.LinkCache(max_entries=2, ttl_seconds=60)
        cache.put("a", "https://a.example/")
        cache.put("b", "https://b.example/")
        cache.get("a")  # now "b" is the least recently used
        cache.put("c", "https://c.example/")

        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), "https://a.example/")
        self.assertEqual(cache.get("c"), "https://c.example/")


if __name__ == "__main__":
    unittest.main()
