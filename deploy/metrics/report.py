"""Read the four-module visitor report. Run locally, never on the static site."""

import argparse
import datetime
from http.client import HTTPSConnection
import json
import os
import re
from urllib.parse import urlencode

SITE = "jCI4hCB4zbFSg6VcYRAc9jsgeRNlWpYA"
GROUPS = {"planning": "前期质量策划", "shopfloor": "现场质量管理", "customer": "客户质量", "supplier": "供应商质量"}


def query(report, token, start, end, *options):
    params = [("from", start), ("to", end), ("lens", "human"),
              ("filter", "hostname:is:metrics.smartindustry.world"), *options]
    conn = HTTPSConnection("a7s.ai", timeout=20)
    try:
        conn.request("GET", f"/api/sites/{SITE}/stats/{report}?{urlencode(params)}",
                     headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"A7s HTTP {response.status}，请核对只读授权和日期")
        result = json.load(response)
    finally:
        conn.close()
    meta = result["meta"]
    if (meta["siteId"] != SITE or meta["source"] != "events"
            or meta["range"] != {"from": str(start), "to": str(end)}):
        raise SystemExit("未取得完整事件范围，请缩短查询区间或检查数据保留期")
    return result["data"]


def render(dashboard, events):
    if len(events) >= 200:
        raise SystemExit("事件可能被截断，请先核对分页")
    counts = {row["key"]: row["visitors"] for row in events}
    print(f"仪表盘访客 {dashboard} 人（真人口径）")
    print("| 模块 | 全部进入访客 | 仪表盘后 30 分钟内进入访客 | 占仪表盘访客 |")
    print("|---|---:|---:|---:|")
    for group, label in GROUPS.items():
        entered = counts.get("entered_" + group, 0)
        converted = counts.get("dashboard_to_" + group, 0)
        rate = f"{converted / dashboard:.1%}" if dashboard else "—"
        print(f"| {label} | {entered} | {converted} | {rate} |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=datetime.date.fromisoformat)
    parser.add_argument("end", type=datetime.date.fromisoformat)
    args = parser.parse_args()
    if not 0 <= (args.end - args.start).days < 31:
        parser.error("请选择连续 1 到 31 天")
    token = os.getenv("A7S_SHARE_TOKEN", "")
    if not re.fullmatch(r"a7s_share_[a-zA-Z0-9_-]+", token):
        parser.error("请从本地密钥管理器注入只读 A7S_SHARE_TOKEN")
    scope = token, args.start, args.end
    dashboard = query("top", *scope, ("filter", "page:is:/dashboard"))
    events = query("breakdown", *scope, ("dim", "event"), ("limit", "200"))
    print(f"{args.start} 至 {args.end}，按站点时区统计")
    render(dashboard["visitors"], events)


if __name__ == "__main__":
    main()
