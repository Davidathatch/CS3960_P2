"""Save CloudWatch metrics for each run in ../results/ as results/<run>/cloudwatch.json.

Per minute of each run's measured window: DynamoDB read/write units, ALB
requests, response time (p50, p99), 5xx errors and healthy hosts, plus app CPU
(5-minute basic monitoring, so approximate). CloudWatch lags a few minutes: run
it about 5 minutes after the last run. It works after ./down.sh too.

Usage (from infra/): python3 metrics.py [--force]
"""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

RESULTS = Path(__file__).resolve().parent.parent / "results"
SUMMED = {"ddb_read_units", "ddb_write_units", "alb_requests", "alb_target_5xx", "alb_elb_5xx"}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def query(id, namespace, metric, dimensions, stat, period=60):
    dims = [{"Name": k, "Value": v} for k, v in dimensions.items()]
    return {"Id": id, "MetricStat": {
        "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": dims},
        "Period": period, "Stat": stat}}


def per_minute_queries(meta):
    alb = {"LoadBalancer": meta["alb"]}
    return [
        query("ddb_read_units", "AWS/DynamoDB", "ConsumedReadCapacityUnits", {"TableName": meta["table"]}, "Sum"),
        query("ddb_write_units", "AWS/DynamoDB", "ConsumedWriteCapacityUnits", {"TableName": meta["table"]}, "Sum"),
        query("alb_requests", "AWS/ApplicationELB", "RequestCount", alb, "Sum"),
        query("alb_target_p50_seconds", "AWS/ApplicationELB", "TargetResponseTime", alb, "p50"),
        query("alb_target_p99_seconds", "AWS/ApplicationELB", "TargetResponseTime", alb, "p99"),
        query("alb_target_5xx", "AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", alb, "Sum"),
        query("alb_elb_5xx", "AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", alb, "Sum"),
        query("healthy_hosts_min", "AWS/ApplicationELB", "HealthyHostCount",
              {"TargetGroup": meta["target_group"], **alb}, "Minimum"),
    ]


def cpu_queries(meta):
    return [query("app_cpu_percent", "AWS/EC2", "CPUUtilization", {"AutoScalingGroupName": meta["asg"]}, "Average", 300)]


def parse(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def inside(start, end, period):
    """Whole periods inside the window, so the edges don't mix in seeding or warm-up."""
    step = timedelta(seconds=period)
    first = EPOCH + step * -(-(start - EPOCH) // step)  # round up
    last = EPOCH + step * ((end - EPOCH) // step)        # round down
    if last <= first:  # shorter than two periods (the smoke run)
        return covering(start, end, period)
    return first, last


def covering(start, end, period):
    """The periods that overlap the window."""
    step = timedelta(seconds=period)
    return EPOCH + step * ((start - EPOCH) // step), EPOCH + step * -(-(end - EPOCH) // step)


def fetch(meta, queries, start, end):
    request = [
        "aws", "cloudwatch", "get-metric-data", "--region", meta["region"],
        "--start-time", start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "--end-time", end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "--scan-by", "TimestampAscending",
        "--metric-data-queries", json.dumps(queries), "--output", "json",
    ]
    series = {}
    token = None
    while True:
        result = subprocess.run(request + (["--next-token", token] if token else []),
                                capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit("aws cloudwatch get-metric-data failed:\n" + result.stderr +
                     "\nIf this is AccessDenied, use CloudWatch console screenshots instead.")
        page = json.loads(result.stdout)
        for r in page["MetricDataResults"]:
            s = series.setdefault(r["Id"], {"timestamps": [], "values": []})
            s["timestamps"] += r["Timestamps"]
            s["values"] += r["Values"]
        token = page.get("NextToken")
        if not token:
            return series


def summarize(series):
    totals = {}
    for id, s in series.items():
        values = s["values"]
        if not values:
            totals[id] = None
        elif id in SUMMED:
            totals[id] = sum(values)
        elif id == "healthy_hosts_min":
            totals[id] = min(values)
        else:  # percentiles and CPU: the mean of the minutes
            totals[id] = sum(values) / len(values)
    return totals


def main():
    force = "--force" in sys.argv[1:]
    runs = sorted(p.parent for p in RESULTS.glob("*/meta.json"))
    if not runs:
        sys.exit(f"No runs in {RESULTS}; run ./experiment.sh first.")
    for run in runs:
        out = run / "cloudwatch.json"
        if out.exists() and not force:
            print(f"{run.name}: already has cloudwatch.json (--force to refetch)")
            continue
        meta = json.loads((run / "meta.json").read_text())
        start, end = parse(meta["measure_start_utc"]), parse(meta["measure_end_utc"])
        minute_start, minute_end = inside(start, end, 60)
        cpu_start, cpu_end = covering(start, end, 300)
        series = fetch(meta, per_minute_queries(meta), minute_start, minute_end)
        series.update(fetch(meta, cpu_queries(meta), cpu_start, cpu_end))
        totals = summarize(series)
        out.write_text(json.dumps({
            "window_utc": [minute_start.isoformat(), minute_end.isoformat()],
            "cpu_window_utc": [cpu_start.isoformat(), cpu_end.isoformat()],
            "totals": totals, "series": series,
        }, indent=2))
        print(f"{run.name}: {totals['ddb_read_units']} read units, {totals['ddb_write_units']} write units, "
              f"{totals['alb_requests']} ALB requests ({minute_start:%H:%M}-{minute_end:%H:%M} UTC)")


if __name__ == "__main__":
    main()
