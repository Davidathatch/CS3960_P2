"""P1 URL shortener, with links and click counts stored in a shared DynamoDB table.

Every instance talks to the same table, so a link created through one instance
resolves through any other, and nothing is lost when an instance is replaced.

Configuration (environment variables, set by session.yaml's systemd unit):
  TABLE_NAME          DynamoDB table with string partition key "code"  (required)
  AWS_REGION          region of the table                              (default us-west-2)
  BACKEND_ID          name shown by /backend                           (default: hostname)
  CACHE_ENABLED       "true" turns on the per-instance link cache      (default false)
  CACHE_MAX_ENTRIES   links the cache holds (least recently used out)  (default 100)
  CACHE_TTL_SECONDS   how long a cached link is kept                   (default 60)
"""

import html
import os
import socket
import threading
from collections import OrderedDict
from functools import cache
from pathlib import Path
from random import choices
from string import ascii_letters, digits
from time import monotonic

import boto3
from botocore.config import Config
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, HttpUrl


app = FastAPI(title="URL Shortener")

index_file = Path(__file__).parent / "static" / "index.html"

# How many random codes to try before giving up on a create. With 62^6 (about
# 57 billion) possible codes, even one collision is very unlikely.
MAX_CODE_ATTEMPTS = 5


class LinkIn(BaseModel):
    url: HttpUrl


@cache
def dynamodb():
    """One shared low-level client per process.

    boto3 clients are thread-safe (resources are not). FastAPI runs these sync
    endpoints in a thread pool of up to 40 threads, so raise botocore's default
    of 10 pooled connections to keep threads from waiting on each other under load.
    """
    return boto3.client(
        "dynamodb",
        region_name=os.environ.get("AWS_REGION", "us-west-2"),
        config=Config(max_pool_connections=50, retries={"mode": "standard"}),
    )


def table_name():
    return os.environ["TABLE_NAME"]


def make_code():
    alphabet = ascii_letters + digits
    return "".join(choices(alphabet, k=6))


def get_url(code: str) -> str | None:
    """Look up a code's destination URL, or None if the code doesn't exist.

    Reads are eventually consistent by default (half the cost of a strongly
    consistent read), so a link created a moment ago through another instance
    might not be visible yet. On a miss, retry once with a strongly consistent
    read before answering 404.
    """
    for consistent in (False, True):
        item = dynamodb().get_item(
            TableName=table_name(),
            Key={"code": {"S": code}},
            ProjectionExpression="#u",
            ExpressionAttributeNames={"#u": "url"},
            ConsistentRead=consistent,
        ).get("Item")
        if item:
            return item["url"]["S"]
    return None


class LinkCache:
    """Small per-instance LRU cache of code -> URL with a TTL (P2c experiment).

    Kept small on purpose: with room for all 1,000 test links, even traffic
    would hit nearly as often as skewed traffic. Locked because FastAPI runs
    sync endpoints in a thread pool.
    """

    def __init__(self, max_entries: int, ttl_seconds: float):
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, code: str) -> str | None:
        with self._lock:
            entry = self._entries.get(code)
            if entry is not None and entry[1] > monotonic():
                self._entries.move_to_end(code)
                self.hits += 1
                return entry[0]
            if entry is not None:
                del self._entries[code]  # expired
            self.misses += 1
            return None

    def put(self, code: str, url: str):
        with self._lock:
            self._entries[code] = (url, monotonic() + self.ttl_seconds)
            self._entries.move_to_end(code)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)  # least recently used

    def stats(self):
        with self._lock:
            return {
                "hits": self.hits,
                "misses": self.misses,
                "entries": len(self._entries),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
            }


def cache_enabled() -> bool:
    return os.environ.get("CACHE_ENABLED", "false").lower() == "true"


@cache
def link_cache():
    return LinkCache(
        max_entries=int(os.environ.get("CACHE_MAX_ENTRIES", "100")),
        ttl_seconds=float(os.environ.get("CACHE_TTL_SECONDS", "60")),
    )


def backend_details():
    return {
        "backend": os.environ.get("BACKEND_ID", socket.gethostname()),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
    }


@app.get("/", include_in_schema=False)
def home():
    page = index_file.read_text(encoding="utf-8")
    for name, value in backend_details().items():
        page = page.replace(
            "{{" + name.upper() + "}}", html.escape(str(value), quote=True)
        )
    return HTMLResponse(page)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/backend")
def backend():
    return backend_details()


@app.post("/links")
def create_link(link: LinkIn):
    url = str(link.url)
    client = dynamodb()

    for _ in range(MAX_CODE_ATTEMPTS):
        code = make_code()
        try:
            # Conditional write: only succeeds if no item has this code yet, so
            # two instances can never hand out the same code. P1's lock only
            # protected against threads inside one process.
            client.put_item(
                TableName=table_name(),
                Item={"code": {"S": code}, "url": {"S": url}, "clicks": {"N": "0"}},
                ConditionExpression="attribute_not_exists(code)",
            )
        except client.exceptions.ConditionalCheckFailedException:
            continue  # code already taken; try another one

        return {"code": code, "url": url, "short_url": f"/u/{code}"}

    raise HTTPException(status_code=503, detail="could not allocate a short code")


@app.get("/links")
def list_links():
    # A Scan reads the whole table. Fine for the web page with ~1,000 links,
    # but keep it out of load tests.
    client = dynamodb()
    items = []
    kwargs = {"TableName": table_name()}
    while True:
        page = client.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    all_links = sorted(
        (
            {
                "code": item["code"]["S"],
                "url": item["url"]["S"],
                "clicks": int(item["clicks"]["N"]),
            }
            for item in items
        ),
        key=lambda link: link["code"],
    )
    return {**backend_details(), "links": all_links}


@app.get("/u/{code}")
def use_link(code: str):
    # Read, then write: one GetItem for the URL, one UpdateItem for the count.
    # With CACHE_ENABLED, a cache hit replaces the read; the click-count write
    # always happens.
    caching = cache_enabled()
    url = link_cache().get(code) if caching else None
    hit = url is not None
    if url is None:
        url = get_url(code)
        if url is None:
            raise HTTPException(status_code=404, detail="unknown short link")
        if caching:
            link_cache().put(code, url)

    # ADD is atomic on the DynamoDB side, so concurrent redirects on different
    # instances never lose a click (no read-modify-write in the app).
    dynamodb().update_item(
        TableName=table_name(),
        Key={"code": {"S": code}},
        UpdateExpression="ADD clicks :one",
        ExpressionAttributeValues={":one": {"N": "1"}},
    )
    response = RedirectResponse(url)
    if caching:
        response.headers["X-Cache"] = "HIT" if hit else "MISS"
    return response


@app.get("/cache-stats")
def cache_stats():
    return {**backend_details(), "enabled": cache_enabled(), **link_cache().stats()}


@app.get("/stats/{code}")
def stats(code: str):
    # Strongly consistent so the count includes clicks from every instance.
    item = dynamodb().get_item(
        TableName=table_name(),
        Key={"code": {"S": code}},
        ConsistentRead=True,
    ).get("Item")
    if item is None:
        raise HTTPException(status_code=404, detail="unknown short link")

    return {
        "code": code,
        "url": item["url"]["S"],
        "clicks": int(item["clicks"]["N"]),
    }
