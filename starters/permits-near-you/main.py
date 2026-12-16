"""What's being built near you: City of San Antonio building permits around a point.

The City publishes every permit it issues, with the work, the dates, the declared
value and the square footage. This asks its open-data API, in plain SQL, for the
permits issued near a point (Geekdom's corner, unless you give another), and
prints them biggest first, with how long each took to issue.

    python3 main.py
    python3 main.py --near 29.4216,-98.4767 --meters 60
    python3 main.py --since 2020-01-01 --near 29.4216,-98.4767
    python3 main.py --since 2026-01-01
    python3 main.py --json

Data: City of San Antonio Open Data, CC BY 4.0
"""
import argparse
import datetime
import json
import math
import re
import statistics
import urllib.parse
import urllib.request

API = "https://data.sanantonio.gov/api/3/action/datastore_search_sql"
ISSUED = "c21106f9-3ef5-4f3a-8604-f992b4db7512"          # PERMITS ISSUED, 2025 to date
ARCHIVE = "c22b1ef2-dcf8-4d77-be1a-ee3638092aab"         # PERMITS ISSUED 2020-2024 (EPSG:2278, US survey feet)
ARCHIVE_CUTOFF = "2025-01-01"
GEEKDOM = (29.42637, -98.49337)                          # Houston and Soledad
FT_US_PER_M = 3937.0 / 1200.0
# Not building: left out, as on devsa.community/localhost.
NOT_BUILDING = ["Garage Sale", "Tree Affidavit Permit", "Tree Permit", "On Premise Sign", "Across the Street Banner",
                "Temporary Weekend Sign", "Feather Sign", "Avenue Sign", "Event Sign", "Inflatable Sign",
                "Off Premise Billboard", "Billboard Demolition"]
# Every permit also names a PRIMARY CONTACT, often a private person. This never asks for it.
FIELDS = '"PERMIT TYPE","WORK TYPE","PROJECT NAME","ADDRESS","DATE SUBMITTED","DATE ISSUED","DECLARED VALUATION","AREA (SF)"'


def to_state_plane(lat, lon):
    """Convert lat, lon to Texas State Plane South Central (EPSG:2278, US survey feet).

    >>> tuple(round(v, 1) for v in to_state_plane(29.42458, -98.49351))  # Main Plaza
    (2129726.7, 13702264.5)
    """
    a, f = 6378137.0, 1.0 / 298.257222101                # GRS80 ellipsoid
    e = math.sqrt(2 * f - f * f)
    p1, p2 = math.radians(28 + 23 / 60), math.radians(30 + 17 / 60)
    p0, l0 = math.radians(27 + 50 / 60), math.radians(-99.0)
    p, l = math.radians(lat), math.radians(lon)
    m = lambda phi: math.cos(phi) / math.sqrt(1 - (e * math.sin(phi)) ** 2)
    t = lambda phi: math.tan(math.pi / 4 - phi / 2) / ((1 - e * math.sin(phi)) / (1 + e * math.sin(phi))) ** (e / 2)
    n = (math.log(m(p1)) - math.log(m(p2))) / (math.log(t(p1)) - math.log(t(p2)))
    F = m(p1) / (n * t(p1) ** n)
    r0, r = a * F * t(p0) ** n, a * F * t(p) ** n
    theta = n * (l - l0)
    easting_m = 600000.0 + r * math.sin(theta)
    northing_m = 4000000.0 + r0 - r * math.cos(theta)
    return easting_m * FT_US_PER_M, northing_m * FT_US_PER_M


def sql(lat, lon, meters, since):
    dx, dy = meters / (111_320 * math.cos(math.radians(lat))), meters / 111_320
    return f'''SELECT {FIELDS} FROM "{ISSUED}"
WHERE "X_COORD" <> '' AND "Y_COORD" <> ''
  AND CAST("X_COORD" AS float) BETWEEN {lon - dx:.5f} AND {lon + dx:.5f}
  AND CAST("Y_COORD" AS float) BETWEEN {lat - dy:.5f} AND {lat + dy:.5f}
  AND "DATE ISSUED" >= '{since}'
  AND "PERMIT TYPE" NOT IN ({", ".join(f"'{t}'" for t in NOT_BUILDING)})'''


def archive_sql(lat, lon, meters, since):
    x, y = to_state_plane(lat, lon)
    d = meters * FT_US_PER_M
    return f'''SELECT {FIELDS} FROM "{ARCHIVE}"
WHERE "X_COORD" IS NOT NULL AND "Y_COORD" IS NOT NULL
  AND "X_COORD" NOT IN ('', 'NULL') AND "Y_COORD" NOT IN ('', 'NULL')
  AND CAST("X_COORD" AS float) BETWEEN {x - d:.2f} AND {x + d:.2f}
  AND CAST("Y_COORD" AS float) BETWEEN {y - d:.2f} AND {y + d:.2f}
  AND "DATE ISSUED" >= '{since}'
  AND "PERMIT TYPE" NOT IN ({", ".join(f"'{t}'" for t in NOT_BUILDING)})'''


def fetch(query):
    with urllib.request.urlopen(f"{API}?{urllib.parse.urlencode({'sql': query})}", timeout=60) as res:
        body = json.load(res)
    if not body.get("success"):
        raise SystemExit(f"The City's API said no: {body.get('error')}")
    return [{k: (None if v == "NULL" else v) for k, v in r.items()} for r in body["result"]["records"]]


def fetch_permits(lat, lon, meters, since):
    rows = fetch(sql(lat, lon, meters, since))
    if since < ARCHIVE_CUTOFF:
        rows.extend(fetch(archive_sql(lat, lon, meters, since)))
    return rows


def value(r):
    raw = r["DECLARED VALUATION"]
    if raw in (None, ""):
        return 0.0
    try:
        return float(str(raw).replace(",", ""))
    except ValueError:
        return 0.0


def project(r):
    """ "AFF - 1231 E COMMERCE ST - Central at Commerce" -> "Central at Commerce". Commercial permits only."""
    raw = (r["PROJECT NAME"] or "").strip()
    if not (r["PERMIT TYPE"] or "").startswith("Comm") or re.search(r"building no|bldg|unit no", raw, re.I):
        return ""
    address = (r["ADDRESS"] or "").split(",")[0].strip().upper()
    parts = [p.strip() for p in re.split(r"\s+-\s*|-(?=[A-Z][a-z]|\d)", raw) if p.strip()]
    keep = [p for p in parts if not re.fullmatch(r"aff|sp|spl|sch|express|phased|complex plans|special projects?|minor structures", p, re.I)
            and not p[0].isdigit() and not address.startswith(p.upper())]
    return keep[-1] if keep else ""


def place(r):
    """Commercial permits by address; anything else by its block, since it may be someone's home."""
    street = (r["ADDRESS"] or "").split(",")[0].strip().title()
    if (r["PERMIT TYPE"] or "").startswith("Comm"):
        return street
    number, _, rest = street.partition(" ")
    return f"{int(number) // 100 * 100} block of {rest}" if number.isdigit() else street


def days(r):
    try:
        a, b = (datetime.date.fromisoformat(r[k][:10]) for k in ("DATE SUBMITTED", "DATE ISSUED"))
        return (b - a).days
    except (TypeError, ValueError):
        return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--near", help="lat,lon (default: Geekdom, Houston and Soledad)")
    ap.add_argument("--meters", type=int, default=150, help="how far to look, each way (default 150)")
    ap.add_argument("--since", default="2025-01-01",
                    help="issued on or after, YYYY-MM-DD (default 2025-01-01; dates before 2025 also query the 2020-2024 archive)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a list")
    args = ap.parse_args()
    try:
        datetime.date.fromisoformat(args.since)
    except ValueError:
        ap.error(f"invalid --since date {args.since!r}, expected YYYY-MM-DD")
    lat, lon = map(float, args.near.split(",")) if args.near else GEEKDOM

    rows = fetch_permits(lat, lon, args.meters, args.since)
    rows.sort(key=lambda r: (-value(r), (r["DATE ISSUED"] or "")[:10]))   # biggest first, then oldest
    if args.json:
        waits = [d for r in rows if (d := days(r)) is not None]
        print(json.dumps({
            "near": {"lat": lat, "lon": lon, "meters": args.meters}, "since": args.since, "count": len(rows),
            "permits": [{"issued": (r["DATE ISSUED"] or "")[:10], "type": r["PERMIT TYPE"], "work": r["WORK TYPE"] or None,
                         "place": place(r), "project": project(r) or None, "value": value(r) or None,
                         "square_feet": r["AREA (SF)"] or None, "days_to_issue": days(r)} for r in rows],
            "median_days_to_issue": statistics.median(waits) if waits else None,
            "credit": "Data: City of San Antonio Open Data, CC BY 4.0"}, indent=2))
        raise SystemExit
    print(f"{len(rows)} building permits within {args.meters} m of {lat:.5f}, {lon:.5f}, issued since {args.since}:\n")
    for r in rows[:15]:
        name = project(r)
        d = days(r)
        print(f"  {(r['DATE ISSUED'] or '')[:10]}  {(r['PERMIT TYPE'] or '').removesuffix(' Permit')}"
              + (f"  ${value(r):,.0f}" if value(r) else "") + f"  · {place(r)}"
              + (f"  · {name}" if name else "")
              + (f"  · issued in {d} days" if d is not None and d > 0 else "  · issued the day it was filed" if d == 0 else ""))
    if len(rows) > 15:
        print(f"  … and {len(rows) - 15} more")

    waits = [d for r in rows if (d := days(r)) is not None]
    if waits:
        print(f"\nMedian wait from filing to permit: {statistics.median(waits):.0f} days. "
              f"Declared value: ${sum(map(value, rows)):,.0f}.")
    print("Data: City of San Antonio Open Data, CC BY 4.0")
