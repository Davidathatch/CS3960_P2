# Experiment results (Dec 8)

One folder per run, made by `infra/experiment.sh` and `infra/metrics.py`:

| File | What it is |
|---|---|
| `requests.csv` | Locust's numbers per request type: count, failures, req/s, response-time percentiles |
| `report.html` | Locust's report with charts over time (download it and open it in a browser) |
| `failures.csv`, `exceptions.csv` | Errors (empty: there were none) |
| `stats.json` | Locust's live stats at the end of the run |
| `meta.json` | Settings: cache on/off, traffic, instance IDs, times (UTC), commit |
| `cloudwatch.json` | Per-minute CloudWatch metrics: DynamoDB read/write units, ALB requests, latency, 5xx errors, healthy hosts, CPU |

## Setup

2 t4g.small app instances behind the internal ALB, Locust on a t4g.medium.
Each run seeds 1,000 fresh links, then 50 users send at most 100 req/s:
98% redirects, 2% new links. `even` traffic picks any of the 1,000 links;
`skewed` sends 90% of redirects to 10 of them. Stats are reset after a 30 s
warm-up, then measured for 5 minutes. With the cache on, each instance keeps
the 100 most recently used links for 60 s.

## The four main runs

| Run | Cache | Traffic | Requests | Failures | p50 ms | p99 ms | Hit rate | Hit / miss p50 ms | DynamoDB reads per request |
|---|---|---|---|---|---|---|---|---|---|
| `off-even` | off | even | 30,050 | 0 | 90 | 150 | – | – | 0.490 |
| `on-even` | on | even | 30,100 | 0 | 86 | 140 | 9.8% | 75 / 87 | 0.442 (−10%) |
| `off-skewed` | off | skewed | 30,050 | 0 | 92 | 150 | – | – | 0.489 |
| `on-skewed` | on | skewed | 30,066 | 0 | 57 | 110 | 90.2% | 56 / 64 | 0.049 (−90%) |

Latency is Locust's (all requests). DynamoDB units are from CloudWatch over the
whole minutes of each run; writes were 1.0 per request in every run, since
every redirect still updates its click count.

## Other runs

- `smoke`: a 1-minute check that everything worked before the real runs.
- `replace`: 8 minutes of even traffic, cache off, with one app instance
  terminated 60 s in. 0 failed requests; healthy hosts dropped to 1 and the
  ASG's replacement was healthy about 4 minutes later.

