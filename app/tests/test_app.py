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
        shortener.dynamodb.cache_clear()

        self.ddb = boto3.client("dynamodb", region_name=REGION)
        self.ddb.create_table(
            TableName=TABLE,
            AttributeDefinitions=[{"AttributeName": "code", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "code", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )

    def tearDown(self):
        shortener.dynamodb.cache_clear()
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


if __name__ == "__main__":
    unittest.main()
