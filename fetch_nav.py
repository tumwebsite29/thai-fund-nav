"""
ดึง NAV ล่าสุดของกองทุนรวมไทยทั้งหมดจาก SEC Open Data API
แล้ว generate nav_latest.csv และ nav_latest.html

รันด้วย: SEC_API_KEY=<your key> python fetch_nav.py
(ใน GitHub Actions, SEC_API_KEY มาจาก repository secret)
"""

import os
import re
import csv
import time
from datetime import date, timedelta, datetime, timezone
from zoneinfo import ZoneInfo
import requests

SUBSCRIPTION_KEY = os.environ["SEC_API_KEY"]
BASE_URL = "https://api.sec.or.th"
LOOKBACK_DAYS = 14
MAX_PAGES_PER_CALL = 300
KEEP_OLD_ROWS_DAYS = 60   # แถวเก่าจากรอบก่อนที่ไม่ได้รับข้อมูลใหม่ จะเก็บไว้ไม่เกินกี่วัน
PAGE_SIZE = 100
MAX_RETRIES = 4

HEADERS = {
    "Ocp-Apim-Subscription-Key": SUBSCRIPTION_KEY,
    "Accept": "application/json",
}


def call_api(path, params):
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(BASE_URL + path, headers=HEADERS, params=params, timeout=60)
            if resp.status_code == 204:
                return {"items": [], "next_cursor": None}
            resp.raise_for_status()
            return resp.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_error = e
            wait = 5 * attempt
            print(f"  [retry {attempt}/{MAX_RETRIES}] {path} failed ({e}); waiting {wait}s")
            time.sleep(wait)
    # หมดจำนวนครั้งลองใหม่แล้วยังไม่ผ่าน ยอมแพ้และแจ้ง error จริง
    raise last_error


def strip_fund_suffix(name):
    """ตัดคำว่า 'FUND' ท้ายชื่อออก เช่น 'KKP ACT FIXED FUND' -> 'KKP ACT FIXED'"""
    words = (name or "").strip().split()
    if words and words[-1].upper() == "FUND":
        words = words[:-1]
    return " ".join(words).strip()


def norm(s):
    """ตัดช่องว่าง/ขีด/เครื่องหมายทั้งหมดออก แล้วแปลงเป็นตัวพิมพ์ใหญ่ ใช้เทียบ
    string แบบไม่สนรูปแบบการเว้นวรรค/ตัวพิมพ์เล็ก-ใหญ่ที่ไม่ตรงกัน"""
    return re.sub(r"[^A-Za-z0-9]", "", s or "").upper()


def lcs_len(a, b):
    """หาความยาวของ substring ที่ยาวที่สุดที่ปรากฏเหมือนกันใน a และ b
    (ไม่ว่าจะอยู่ตำแหน่งไหนของ string ก็ตาม ไม่จำกัดแค่ต้นคำแบบ prefix)"""
    if not a or not b:
        return 0
    m, n = len(a), len(b)
    prev = [0] * (n + 1)
    best = 0
    for i in range(1, m + 1):
        curr = [0] * (n + 1)
        for j in range(1, n + 1):
            if a[i - 1] == b[j - 1]:
                curr[j] = prev[j - 1] + 1
                if curr[j] > best:
                    best = curr[j]
        prev = curr
    return best


def build_fund_name(abbr, fund_class):
    fc = (fund_class or "").strip()
    if fc == "" or fc.lower() == "main":
        return abbr

    abbr_core = strip_fund_suffix(abbr)
    abbr_n = norm(abbr_core)
    fc_n = norm(fc)
    shorter_len = min(len(fc_n), len(abbr_n))

    if shorter_len < 3:
        # fund_class_name หรือ proj_abbr_name สั้นเกินไปจะเทียบให้แม่นยำ
        # (เช่น fc="A", "I") ถือว่าเป็นรหัสสั้น ต่อกับชื่อกองทุนแบบเดิม
        return f"{abbr}-{fc}"

    # ต้องการ substring ร่วมกันอย่างน้อย 4 ตัวอักษร (ไม่ว่าจะอยู่ต้นคำ
    # กลางคำ ยาวกว่า สั้นกว่า หรือมีคำแทรก/หายไปก็ตาม) แต่ถ้า string สั้น
    # กว่า 4 อยู่แล้ว (เช่น "MMM" มี 3 ตัว) ก็ลดเกณฑ์ลงมาเท่าความยาวจริง
    required = min(4, shorter_len)

    if lcs_len(fc_n, abbr_n) >= required:
        # fund_class_name กับ proj_abbr_name มีส่วนที่เหมือนกันมากพอ ถือว่า
        # มาจากชื่อกองทุนเดียวกัน ใช้ fund_class_name ตรง ๆ เลย ไม่ต่อซ้ำ
        return fc

    # ไม่เกี่ยวข้องกันพอ แปลว่า fund_class_name เป็นรหัสสั้นจริง ๆ
    # (เช่น "A", "I", "SSF") ต่อกับชื่อกองทุนแบบเดิม
    return f"{abbr}-{fc}"


def fetch_all_pages(path, params):
    """ดึงทุกหน้าตาม next_cursor คืน (items, จำนวนหน้า) พร้อมกันวนซ้ำ"""
    items = []
    cursor = None
    seen = set()
    pages = 0
    while True:
        query = dict(params)
        if cursor:
            query["next_cursor"] = cursor
        data = call_api(path, query)
        pages += 1
        items.extend(data.get("items") or [])
        cursor = data.get("next_cursor")
        if not cursor:
            break
        if cursor in seen or pages >= MAX_PAGES_PER_CALL:
            print(f"  [warn] stop paging {path}: cursor repeated or too many pages")
            break
        seen.add(cursor)
    return items, pages


def load_previous_rows():
    """อ่าน nav_latest.csv รอบก่อน ใช้เป็นค่าสำรองของกองที่รอบนี้ดึงไม่ได้"""
    prev = {}
    if not os.path.exists("nav_latest.csv"):
        return prev
    with open("nav_latest.csv", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            try:
                r["net_asset"] = float(r.get("net_asset") or 0)
            except ValueError:
                r["net_asset"] = 0
            prev[(r["proj_id"], r["fund_name"])] = r
    return prev


def main():
    debug = []
    print("Fetching fund profiles...")
    profiles, pg = fetch_all_pages("/v2/fund/general-info/profiles", {"page_size": PAGE_SIZE})
    profile_by_id = {p["proj_id"]: p for p in profiles if p.get("proj_id")}
    print(f"  {len(profiles)} profiles fetched ({pg} pages)")
    debug.append(f"profiles={len(profiles)} pages={pg}")

    prev_rows = load_previous_rows()
    prev_max = max((r["nav_date"] for r in prev_rows.values()), default="")

    # ใช้วันตามเวลาไทย (runner ของ GitHub เป็น UTC)
    end_date = datetime.now(ZoneInfo("Asia/Bangkok")).date()
    start_date = end_date - timedelta(days=LOOKBACK_DAYS)
    print(f"Fetching NAV day by day {start_date} .. {end_date}")

    # ดึงทีละวัน (แทนการดึงช่วง 10 วันรวดเดียว) ทำให้แต่ละ call เล็ก
    # ไม่ถูกตัดท้าย และรู้ชัดว่าวันไหนมีข้อมูลจาก SEC เท่าไหร่
    latest = {}
    total_records = 0
    d = start_date
    while d <= end_date:
        if d.weekday() < 5:  # เสาร์-อาทิตย์ไม่มี NAV
            try:
                items, pages = fetch_all_pages(
                    "/v2/fund/daily-info/nav",
                    {
                        "start_nav_date": d.isoformat(),
                        "end_nav_date": d.isoformat(),
                        "page_size": PAGE_SIZE,
                    },
                )
            except Exception as e:  # วันนี้ดึงไม่ได้ ข้ามไปวันอื่น ไม่ให้ทั้งงานล้ม
                msg = f"{d} ERROR {e}"
                print("  " + msg)
                debug.append(msg)
                d += timedelta(days=1)
                continue
            dates = sorted({i.get("nav_date") for i in items if i.get("nav_date")})
            msg = f"{d} records={len(items)} pages={pages} nav_dates={dates[:3]}"
            print("  " + msg)
            debug.append(msg)
            total_records += len(items)
            for item in items:
                if not item.get("nav_date"):
                    continue
                key = (item.get("proj_id"), item.get("fund_class_name"))
                if key not in latest or item["nav_date"] > latest[key]["nav_date"]:
                    latest[key] = item
        d += timedelta(days=1)
    print(f"  {total_records} NAV records fetched in total")

    new_rows = {}
    for (proj_id, fund_class), item in latest.items():
        profile = profile_by_id.get(proj_id, {})
        if profile.get("fund_status") != "Registered":
            continue
        abbr = profile.get("proj_abbr_name") or proj_id
        fund_name = build_fund_name(abbr, fund_class)
        new_rows[(proj_id, fund_name)] = {
            "fund_name": fund_name,
            "nav_date": item.get("nav_date"),
            "nav_value": item.get("last_val"),
            "sell_price": item.get("sell_price"),
            "buy_price": item.get("buy_price"),
            "net_asset": item.get("net_asset") or 0,
            "proj_id": proj_id,
            "comp_name_th": profile.get("comp_name_th"),
        }

    # รวมกับรอบก่อน: กองที่รอบนี้ไม่ได้ข้อมูลใหม่ ให้คงค่าล่าสุดเดิมไว้
    # (ไม่หายจากหน้าเว็บ) ยกเว้นแถวที่เก่าเกิน KEEP_OLD_ROWS_DAYS หรือกองที่
    # ไม่ใช่ Registered แล้ว
    cutoff = (end_date - timedelta(days=KEEP_OLD_ROWS_DAYS)).isoformat()
    kept_old = 0
    merged = dict(new_rows)
    for key, r in prev_rows.items():
        profile = profile_by_id.get(r["proj_id"], {})
        if profile and profile.get("fund_status") != "Registered":
            continue
        if r["nav_date"] < cutoff:
            continue
        if key not in merged:
            merged[key] = r
            kept_old += 1
        elif r["nav_date"] > merged[key]["nav_date"]:
            merged[key] = r  # ของเดิมใหม่กว่า ไม่ให้ถอยหลัง

    rows = sorted(merged.values(), key=lambda r: r["fund_name"])
    new_max = max((r["nav_date"] for r in rows), default="")
    summary = (
        f"funds_new={len(new_rows)} kept_from_previous={kept_old} total={len(rows)} "
        f"prev_max_nav_date={prev_max} new_max_nav_date={new_max}"
    )
    print(summary)
    debug.append(summary)

    # ถ้าดึงไม่ได้เลยสักวัน (เช่น API ล่มทั้งหมด) อย่าเขียนทับของเดิม
    if not new_rows:
        msg = "NO NEW NAV DATA from SEC in this window - keeping previous nav_latest files unchanged"
        print(msg)
        debug.append(msg)
        write_debug(debug)
        return

    write_csv(rows)
    updated_at_th = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Bangkok"))
    write_html(rows, updated_at_th)
    write_debug(debug)
    print("Done: nav_latest.csv, nav_latest.html, nav_debug.txt")


def write_debug(lines):
    ts = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Bangkok"))
    with open("nav_debug.txt", "w", encoding="utf-8") as f:
        f.write(f"run at {ts:%Y-%m-%d %H:%M} (Bangkok)\n")
        f.write("\n".join(lines) + "\n")


def write_csv(rows):
    with open("nav_latest.csv", "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "fund_name",
                "nav_date",
                "nav_value",
                "sell_price",
                "buy_price",
                "net_asset",
                "proj_id",
                "comp_name_th",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)


def write_html(rows, updated_at_th):
    updated = updated_at_th.strftime("%Y-%m-%d %H:%M น. (เวลาไทย)")
    table_rows = "\n".join(
        f"<tr><td>{r['fund_name']}</td><td>{r['nav_date']}</td>"
        f"<td>{r['nav_value']}</td><td>{r['sell_price']}</td><td>{r['buy_price']}</td>"
        f"<td>{r['net_asset']:,.2f}</td><td>{r['proj_id']}</td></tr>"
        for r in rows
    )
    html = f"""<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="utf-8">
<title>Thai Fund NAV — Latest ({updated})</title>
<style>
body {{ font-family: -apple-system, sans-serif; margin: 2rem; }}
table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
th, td {{ border: 1px solid #ddd; padding: 6px 10px; text-align: right; }}
th:first-child, td:first-child {{ text-align: left; }}
th {{ background: #f4f4f4; position: sticky; top: 0; }}
#search {{ margin-bottom: 1rem; padding: 8px; width: 320px; font-size: 14px; }}
</style>
</head>
<body>
<h1>Thai Mutual Fund NAV — ล่าสุดรายกอง</h1>
<p>อัปเดต: {updated} | จำนวน {len(rows)} กอง/ชนิดหน่วยลงทุน | ข้อมูลจาก SEC Open Data (ก.ล.ต.) | อัปเดตอัตโนมัติทุกวัน</p>
<input id="search" placeholder="ค้นหาชื่อกองทุน...">
<table id="navtable">
<thead><tr><th>Fund Name</th><th>NAV Date</th><th>NAV</th><th>Sell</th><th>Buy</th><th>Net Asset (THB)</th><th>Proj ID</th></tr></thead>
<tbody>
{table_rows}
</tbody>
</table>
<script>
document.getElementById('search').addEventListener('input', function () {{
  var q = this.value.toUpperCase();
  document.querySelectorAll('#navtable tbody tr').forEach(function (tr) {{
    tr.style.display = tr.children[0].textContent.toUpperCase().includes(q) ? '' : 'none';
  }});
}});
</script>
</body>
</html>
"""
    with open("nav_latest.html", "w", encoding="utf-8") as f:
        f.write(html)
    # เขียนซ้ำเป็น index.html ด้วย เพื่อให้ GitHub Pages แสดงตารางที่หน้า
    # แรกของเว็บได้เลย (เช่น https://<user>.github.io/<repo>/)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main()
