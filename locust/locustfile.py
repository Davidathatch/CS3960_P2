"""Load test for the P2c cache experiment. Each run seeds fresh links, then users
mostly follow links (never following the redirect) and sometimes create one.

Locally: locust -f locustfile.py --host http://localhost:8080 --headless -u 10 -t 20s --traffic skewed
"""

import random
import time

import requests
from gevent.pool import Pool
from locust import HttpUser, constant_throughput, events, task

SEED_LINKS = 1000
SEED_CONCURRENCY = 20
HOT_LINKS = 10
HOT_SHARE = 0.9

codes: list[str] = []  # this run's links; the first HOT_LINKS are the popular ones


@events.init_command_line_parser.add_listener
def add_traffic_option(parser):
    parser.add_argument(
        "--traffic", choices=["even", "skewed"], default="even", include_in_web_ui=True,
        help=f"even: all links equally likely; skewed: {HOT_SHARE:.0%} of redirects to {HOT_LINKS} links",
    )


def create_seed_link(session, host, i):
    for attempt in range(3):
        try:
            response = session.post(
                f"{host}/links", json={"url": f"https://example.com/p2c/{i}"}, timeout=10
            )
            response.raise_for_status()
            return response.json()["code"]
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(1)


@events.test_start.add_listener
def seed_links(environment, **kwargs):
    """Create this run's links before any user starts. Uses plain requests, not
    self.client, so seeding stays out of the stats."""
    started = time.monotonic()
    with requests.Session() as session:
        adapter = requests.adapters.HTTPAdapter(pool_maxsize=SEED_CONCURRENCY)
        session.mount("http://", adapter)
        new_codes = Pool(SEED_CONCURRENCY).map(
            lambda i: create_seed_link(session, environment.host, i), range(SEED_LINKS)
        )
    codes[:] = new_codes
    print(f"Seeded {len(codes)} links in {time.monotonic() - started:.1f}s "
          f"(traffic={environment.parsed_options.traffic})", flush=True)


class LinkUser(HttpUser):
    wait_time = constant_throughput(2)  # 50 users stay under the 100 req/s cap

    def pick_code(self):
        if self.environment.parsed_options.traffic == "skewed":
            if random.random() < HOT_SHARE:
                return random.choice(codes[:HOT_LINKS])
            return random.choice(codes[HOT_LINKS:])
        return random.choice(codes)

    @task(49)  # 98% of requests
    def follow_link(self):
        with self.client.get(f"/u/{self.pick_code()}", name="/u/[code]",
                             allow_redirects=False, catch_response=True) as response:
            if response.status_code != 307:
                response.failure(f"expected a 307 redirect, got {response.status_code}")
                return
            # With the cache on, split the stats into hits and misses.
            cache = response.headers.get("X-Cache")
            if cache:
                response.request_meta["name"] = f"/u/[code] ({cache})"
            response.success()

    @task(1)  # 2% of requests
    def create_link(self):
        self.client.post("/links", json={"url": f"https://example.com/p2c/new/{random.randrange(10**9)}"})
