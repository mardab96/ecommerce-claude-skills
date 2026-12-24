#!/usr/bin/env python3
"""Build customer cohorts from a raw order export.

Used by: ltv-cohort-read-ecommerce

Why this exists: cohort maths is where confident nonsense comes from. Grouping
customers by first-order month, tracking cumulative value at day 30/90/180/365,
and refusing to report a horizon the data has not reached yet are all mechanical
steps, and all three are easy for a model to fudge. This does them exactly and
prints the cohort size next to every number so nothing gets compared without it.

Input: one CSV, all in ONE currency (a currency column with more than one code
stops the run).

  customer, order_date, order_value   required
  order_id                            required unless --rows-are-orders is passed (a
                                      Shopify-style "Name" column such as #1001 counts)
  source                              optional, acquisition source of the customer
  first_product                       optional

Column names are matched case-insensitively with common export spellings.

Orders. A row is not an order. Rows sharing an order id are ONE order (a line-item
export has one row per product), with one customer and one date; an id that carries
two customers or two dates stops the run. An order is never inferred from customer
and date: two real orders by one customer on one day are two orders, and with no
order id the script cannot tell them from two lines of one basket. So a file with
no order id column, or with a blank id on a usable row, stops with needs_data. The
one exception is a normalized export you declare with --rows-are-orders: every row
is then exactly one order carrying its order total, and an order id that repeats
stops the run.

Value. The value column is read as the ORDER TOTAL and counted once per order id,
so a total repeated on every line (or blank on all but the first line, as Shopify
writes it) is not doubled; two different values under one id stop the run. If the
column is the revenue of each line, pass --value-grain line-revenue and the lines
of an order are summed. The grain used is printed.

Unknown value. A blank, unreadable or ambiguous value does not erase the purchase:
the order still counts and still sets the customer's first date, the cohort, the
repeat rate and the gap to the second order. Only its money is unknown. A customer
with such an order inside a horizon is left out of that horizon's average, and the
output shows both counts ("8 of 10"); when none is known the cell is n/a.

Refunds. A row with a negative order value is a refund or adjustment, not an
order. It is left out of order counts and cohort value and its total is printed;
pass --net-refunds to subtract it from the customer's value on its own date.

Dates. Slash dates such as 03/04/2026 can be day-first or month-first. The file
settles it when it holds a date like 13/04/2026; otherwise pass --date-order. Rows
whose date stays ambiguous are counted and left out, and a file that mixes both
orders stops the run. Dates are taken as written: no time zone conversion.

Amounts such as 1,234 or 1.234 can be a thousand or a decimal; the file settles it
when it also holds 1.234,56 or 1,234.56, otherwise pass --number-format. A blank or
unreadable amount is unknown, never turned into zero.

Each horizon is averaged over the customers old enough to have reached it,
measured against the reference date, and the count of those customers is printed
next to the value. A horizon nobody has reached prints "-", never a zero.
Maturity is judged per customer rather than per group, because a segment like a
channel keeps acquiring and would otherwise be blanked out by its youngest member.

The reference date ("as of") is the file's newest order unless you pass --as-of,
and it is NOT today. A stale export makes every cohort look more mature than it
is, so check the printed "as of" date against the calendar, or pass the export
date with --as-of, before quoting anything.

usage:
  python3 scripts/cohort_read.py orders.csv
  python3 scripts/cohort_read.py orders.csv --by source --json
  python3 scripts/cohort_read.py normalized.csv --rows-are-orders
  python3 scripts/cohort_read.py lines.csv --value-grain line-revenue
  python3 scripts/cohort_read.py orders.csv --date-order dmy --as-of 2026-10-01

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import json
import re
import sys
from collections import Counter
from datetime import date, datetime

COLUMNS = {
    "customer": ["customer", "customer id", "customer_id", "email", "customer email", "buyer"],
    "order_date": ["order date", "order_date", "date", "created at", "processed at", "day"],
    "order_value": ["order value", "order_value", "total", "net sales", "revenue", "amount", "total price"],
    "order_id": ["order id", "order_id", "order number", "order no", "order name", "order", "name"],
    "source": ["source", "acquisition source", "utm_source", "channel", "referring channel"],
    "first_product": ["first product", "product", "product title", "first_product"],
}
HORIZONS = [30, 90, 180, 365]

AMBIGUOUS = object()
SLASH_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%d.%m.%Y", "%d-%m-%Y"]


def clean_date(raw):
    s = str(raw or "").strip()
    return s.split("T")[0].split(" ")[0] if s else ""


def slash_parts(raw):
    match = SLASH_DATE.match(clean_date(raw))
    return tuple(int(g) for g in match.groups()) if match else None


def parse_date(raw, order=None):
    """A date, None when blank or unreadable, or AMBIGUOUS when a slash date could
    be day-first or month-first and nothing says which."""
    s = clean_date(raw)
    if not s:
        return None
    parts = slash_parts(s)
    if parts:
        a, b, year = parts
        if a > 12 and b <= 12:
            day, month = a, b
        elif b > 12 and a <= 12:
            day, month = b, a
        elif a == b:
            day, month = a, b
        elif a <= 12 and b <= 12:
            if order is None:
                return AMBIGUOUS
            day, month = (a, b) if order == "dmy" else (b, a)
        else:
            return None
        try:
            return date(year, month, day)
        except ValueError:
            return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def infer_date_order(raws):
    """'dmy' or 'mdy' when the file shows exactly one, 'conflict' when it shows
    both, else None."""
    dmy = mdy = False
    for raw in raws:
        parts = slash_parts(raw)
        if parts:
            dmy = dmy or (parts[0] > 12 and parts[1] <= 12)
            mdy = mdy or (parts[1] > 12 and parts[0] <= 12)
    return "conflict" if dmy and mdy else "dmy" if dmy else "mdy" if mdy else None

CURRENCY_HEADERS = ("currency", "currency code", "presentment currency", "shop currency")


def norm(s):
    return " ".join(str(s or "").strip().lower().replace("_", " ").split())


def number_text(raw):
    """(negative, digits-and-separators) or None when the cell is not a number."""
    s = str(raw or "").strip()
    neg = s.startswith("(") and s.endswith(")")
    for ch in "()$£€\u00a0 ":
        s = s.replace(ch, "")
    if s.startswith("-"):
        neg, s = True, s[1:]
    return (neg, s) if re.fullmatch(r"[0-9]+([.,][0-9]+)*", s) else None


def number_style(s):
    """'us' (comma thousands, point decimal), 'eu' (point thousands, comma
    decimal), 'plain' (no separator) or 'ambiguous' (one separator, three digits
    after it: 1,234 or 1.234)."""
    comma, dot = "," in s, "." in s
    if comma and dot:
        return "eu" if s.rfind(",") > s.rfind(".") else "us"
    if comma:
        return "us" if s.count(",") > 1 else ("ambiguous" if len(s.split(",")[1]) == 3 else "eu")
    if dot:
        return "eu" if s.count(".") > 1 else ("ambiguous" if len(s.split(".")[1]) == 3 else "us")
    return "plain"


def infer_number_format(raws):
    """'us', 'eu', 'conflict' or None (nothing in the file settles it)."""
    seen = set()
    for raw in raws:
        parsed = number_text(raw)
        if parsed:
            style = number_style(parsed[1])
            if style in ("us", "eu"):
                seen.add(style)
    return "conflict" if len(seen) == 2 else (seen.pop() if seen else None)


def parse_number(raw, file_format=None):
    """(value, status). value is None unless status is 'ok'; status is 'blank',
    'unreadable' or 'ambiguous' (1,234 or 1.234 and the file does not say which
    style it uses). A cell is read as a number or it is counted, never turned
    into zero."""
    if not str(raw or "").strip():
        return None, "blank"
    parsed = number_text(raw)
    if not parsed:
        return None, "unreadable"
    neg, s = parsed
    style = number_style(s)
    if style == "ambiguous":
        if file_format not in ("us", "eu"):
            return None, "ambiguous"
        style = file_format
    s = s.replace(".", "").replace(",", ".") if style == "eu" else s.replace(",", "")
    try:
        v = float(s)
    except ValueError:
        return None, "unreadable"
    return (-v if neg else v), "ok"


def currency_codes(rows, header):
    """Distinct currency codes in an optional currency column (empty list when
    there is no such column)."""
    col = next((header[h] for h in CURRENCY_HEADERS if h in header), None)
    if not col:
        return []
    return sorted({str(r.get(col) or "").strip().upper() for r in rows} - {""})

def build_map(header):
    seen = {norm(h): h for h in header if h}
    out = {}
    for key, aliases in COLUMNS.items():
        for alias in aliases:
            if alias in seen:
                out[key] = seen[alias]
                break
    return out


def median(sorted_values):
    n = len(sorted_values)
    mid = n // 2
    return sorted_values[mid] if n % 2 else (sorted_values[mid - 1] + sorted_values[mid]) / 2.0


def refuse(message):
    print(message, file=sys.stderr)
    return 2


def sample(ids, limit=3):
    shown = ", ".join(sorted(ids)[:limit])
    return shown + (" and %d more" % (len(ids) - limit) if len(ids) > limit else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--by", choices=["cohort", "source", "first_product"], default="cohort")
    ap.add_argument("--rows-are-orders", action="store_true",
                    help="declare that every row of this file is exactly one order with its order total "
                         "(a normalized one-row-per-order export); required when there is no order id column")
    ap.add_argument("--value-grain", choices=("order-total", "line-revenue"), default=None,
                    help="order-total (default): the value column is the order total, so rows sharing an "
                         "order id count it once; line-revenue: it is the revenue of each line, summed per order")
    ap.add_argument("--date-order", choices=("dmy", "mdy"), default=None,
                    help="how to read slash dates such as 03/04/2026 when the file does not settle it")
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--as-of", default=None, help="reference date YYYY-MM-DD (default: newest order in the file)")
    ap.add_argument("--net-refunds", action="store_true",
                    help="subtract negative-value rows from the customer's value on their own date")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.rows_are_orders and args.value_grain == "line-revenue":
        return refuse("--rows-are-orders says every row is one order, so there are no lines to sum; "
                      "drop --value-grain line-revenue or drop --rows-are-orders")
    value_grain = "order-total" if args.value_grain is None else args.value_grain

    as_of_arg = None
    if args.as_of:
        as_of_arg = parse_date(args.as_of)
        if as_of_arg is None or as_of_arg is AMBIGUOUS:
            print("--as-of must be a date written YYYY-MM-DD", file=sys.stderr)
            return 2

    try:
        with open(args.csv_path, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
    except OSError as exc:
        print("could not read %s: %s" % (args.csv_path, exc), file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        print("could not read %s as UTF-8 text; save the export as CSV UTF-8" % args.csv_path,
              file=sys.stderr)
        return 2
    if not rows:
        print("no rows", file=sys.stderr)
        return 2

    cm = build_map(rows[0].keys())
    missing = [k for k in ("customer", "order_date", "order_value") if k not in cm]
    if missing:
        print("missing required columns: %s" % ", ".join(missing), file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
        return 2
    if args.by != "cohort" and args.by not in cm:
        print("cannot segment by %s: column not in the export" % args.by, file=sys.stderr)
        return 2
    has_id = "order_id" in cm
    if not has_id and not args.rows_are_orders:
        return refuse(
            "needs_data: no order id column. Without a real order id this script cannot tell one "
            "order with several lines from two orders on the same day, and it never infers an order "
            "from customer and date. Add the order id column (a Shopify export has Name), or, if every "
            "row of this file is already exactly one order, pass --rows-are-orders.")

    header = {norm(h): h for h in rows[0].keys() if h}
    codes = currency_codes(rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); order values cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2
    order_fmt = args.date_order or infer_date_order(r.get(cm["order_date"]) for r in rows)
    if order_fmt == "conflict":
        print("the date column mixes day-first and month-first slash dates; pass --date-order "
              "dmy or mdy after checking the export", file=sys.stderr)
        return 2
    fmt = args.number_format or infer_number_format(r.get(cm["order_value"]) for r in rows)
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    # A row needs a customer and a readable date to be placed at all. A blank,
    # unreadable or ambiguous VALUE does not remove the row: the purchase and its
    # date are known, so it still counts as an order and sets the cohort and the
    # repeat rate; only its money is unknown.
    lines = []
    no_customer = bad_date = ambiguous_date = blank_id = 0
    refund_rows = []
    for row in rows:
        cust = str(row.get(cm["customer"]) or "").strip().lower()
        d = parse_date(row.get(cm["order_date"]), order_fmt)
        if not cust:
            no_customer += 1
            continue
        if d is AMBIGUOUS:
            ambiguous_date += 1
            continue
        if d is None:
            bad_date += 1
            continue
        value, v_status = parse_number(row.get(cm["order_value"]), fmt)
        rec = {
            "customer": cust, "date": d, "value": value, "vstatus": v_status,
            "oid": str(row.get(cm["order_id"]) or "").strip() if has_id else "",
            "source": str(row.get(cm["source"]) or "").strip() if cm.get("source") else "",
            "first_product": str(row.get(cm["first_product"]) or "").strip() if cm.get("first_product") else "",
        }
        if value is not None and value < 0:
            refund_rows.append(rec)
            continue
        if has_id and not args.rows_are_orders and not rec["oid"]:
            blank_id += 1
        lines.append(rec)
    skipped = no_customer + bad_date + ambiguous_date

    if blank_id:
        return refuse("needs_data: %d row(s) have a customer and a date but no order id, so they cannot "
                      "be assigned to an order. The id is never inferred from customer and date. Fill "
                      "the order id for every row, or, if each row is already one order, pass "
                      "--rows-are-orders." % blank_id)
    if not lines:
        return refuse("no usable orders (%d rows without a customer, %d with an unreadable date, %d "
                      "with an ambiguous slash date). For slash dates pass --date-order."
                      % (no_customer, bad_date, ambiguous_date))
    if args.rows_are_orders and has_id:
        seen = Counter(r["oid"] for r in lines if r["oid"])
        repeated = {i for i, n in seen.items() if n > 1}
        if repeated:
            return refuse("--rows-are-orders says every row is one order, but order id(s) %s appear on "
                          "more than one row. Those are lines of one order: drop --rows-are-orders."
                          % sample(repeated))

    # One row is not one order. Rows sharing an order id are ONE order; an order
    # has one customer and one date. Its value is the order total counted once
    # (default) or the sum of declared line revenue.
    if args.rows_are_orders:
        orders = [dict(r, lines=1) for r in sorted(lines, key=lambda r: r["date"])]
    else:
        by_id = {}
        for r in sorted(lines, key=lambda r: r["date"]):
            by_id.setdefault(r["oid"], []).append(r)
        clash = {oid for oid, rs in by_id.items()
                 if len({r["customer"] for r in rs}) > 1 or len({r["date"] for r in rs}) > 1}
        if clash:
            return refuse("needs_data: order id(s) %s carry more than one customer or date. An order "
                          "has one customer and one date, so the id is not a stable order key in "
                          "this export." % sample(clash))
        orders, conflicts = [], set()
        for oid, rs in by_id.items():
            known = [r["value"] for r in rs if r["value"] is not None]
            if value_grain == "order-total":
                distinct = sorted({round(v, 2) for v in known})
                if len(distinct) > 1:
                    conflicts.add(oid)
                    continue
                value = distinct[0] if distinct else None
            else:
                value = round(sum(known), 2) if len(known) == len(rs) else None
            orders.append(dict(rs[0], value=value, lines=len(rs)))
        if conflicts:
            return refuse("needs_data: order id(s) %s have different values on their rows, which an order "
                          "total cannot. If the value column is the revenue of each line, pass "
                          "--value-grain line-revenue; if it is a total, the export mixes grains."
                          % sample(conflicts))
        orders.sort(key=lambda o: o["date"])
    merged_rows = len(lines) - len(orders)

    if as_of_arg:
        after = [o for o in orders if o["date"] > as_of_arg]
        orders = [o for o in orders if o["date"] <= as_of_arg]
        refund_rows = [r for r in refund_rows if r["date"] <= as_of_arg]
    else:
        after = []
    if not orders:
        return refuse("no orders on or before --as-of %s" % as_of_arg)
    unknown_value_orders = sum(1 for o in orders if o["value"] is None)
    unknown_value_rows = {"blank": 0, "unreadable": 0, "ambiguous": 0}
    for r in lines:
        if r["value"] is None:
            unknown_value_rows[r["vstatus"]] += 1

    as_of = as_of_arg or orders[-1]["date"]

    customers = {}
    for o in orders:
        c = customers.setdefault(o["customer"], {"first": o["date"], "orders": [], "refunds": []})
        c["orders"].append(o)
    for c in customers.values():
        c["first"] = c["orders"][0]["date"]
        c["source"] = c["orders"][0]["source"]
        c["first_product"] = c["orders"][0]["first_product"]
    refunds_total = round(sum(r["value"] for r in refund_rows), 2)
    refunds_unmatched = 0
    for r in refund_rows:
        c = customers.get(r["customer"])
        if c is None:
            refunds_unmatched += 1
        elif args.net_refunds:
            c["refunds"].append(r)

    def key_for(c):
        if args.by == "cohort":
            return c["first"].strftime("%Y-%m")
        return c[args.by] or "(unknown)"

    groups = {}
    for c in customers.values():
        groups.setdefault(key_for(c), []).append(c)

    second_gaps = sorted((c["orders"][1]["date"] - c["first"]).days
                         for c in customers.values() if len(c["orders"]) > 1)
    median_gap = median(second_gaps) if second_gaps else None

    report = []
    for name in sorted(groups):
        members = groups[name]
        n = len(members)
        row = {"group": name, "customers": n}
        repeat = sum(1 for c in members if len(c["orders"]) > 1)
        row["repeat_rate_pct"] = round(repeat / n * 100.0, 1)
        for hz in HORIZONS:
            # Maturity is a property of the CUSTOMER, not of the group. A monthly
            # cohort is uniform, but a segment like "meta" or "the blue hoodie"
            # keeps acquiring, so it always contains someone who signed up
            # yesterday. Gating the whole group on its youngest member would
            # blank out a channel with thousands of mature customers because one
            # arrived this morning, which is exactly what makes the payback
            # comparison this script exists for impossible.
            mature = [c for c in members if (as_of - c["first"]).days >= hz]
            row["d%d_mature" % hz] = len(mature)
            # A customer with an order of unknown value inside the horizon has an
            # unknown cumulative value there: they stay in the mature count and
            # out of the average, and both counts are printed.
            totals = []
            for c in mature:
                inside = [o for o in c["orders"] if (o["date"] - c["first"]).days <= hz]
                if any(o["value"] is None for o in inside):
                    continue
                total = sum(o["value"] for o in inside)
                total += sum(r["value"] for r in c["refunds"] if (r["date"] - c["first"]).days <= hz)
                totals.append(total)
            row["d%d_value_known" % hz] = len(totals)
            row["d%d" % hz] = round(sum(totals) / len(totals), 2) if totals else None
        report.append(row)

    summary = {
        "orders_parsed": len(orders),
        "rows_read": len(lines),
        "rows_merged_into_orders": merged_rows,
        "order_grain": "row is one order (declared)" if args.rows_are_orders else "order id",
        "value_grain": "order total, one row per order (declared)" if args.rows_are_orders
        else ("order total, counted once per order id" if value_grain == "order-total"
              else "line revenue, summed per order id"),
        "order_id_column": has_id,
        "rows_skipped": skipped,
        "rows_skipped_detail": {"no_customer": no_customer, "unreadable_date": bad_date,
                                "ambiguous_slash_date": ambiguous_date},
        "orders_value_unknown": unknown_value_orders,
        "rows_value_unknown_detail": unknown_value_rows,
        "refund_rows": len(refund_rows),
        "refund_value": refunds_total,
        "refunds_netted": bool(args.net_refunds),
        "orders_after_as_of_excluded": len(after),
        "customers": len(customers),
        "as_of": as_of.isoformat(),
        "as_of_source": "--as-of" if as_of_arg else "newest order in the file",
        "currency": codes[0] if codes else None,
        "date_order": order_fmt, "number_format": fmt,
        "median_days_to_second_order": median_gap,
        "repeat_customers": sum(1 for c in customers.values() if len(c["orders"]) > 1),
        "segmented_by": args.by,
    }

    if args.json:
        print(json.dumps({"summary": summary, "groups": report}, indent=2))
        return 0

    print("orders: %d   customers: %d   skipped rows: %d   as of: %s (%s)%s"
          % (summary["orders_parsed"], summary["customers"], skipped, as_of, summary["as_of_source"],
             "   currency: %s" % codes[0] if codes else ""))
    print("order grain: %s; value: %s" % (summary["order_grain"], summary["value_grain"]))
    print("median days to second order: %s   repeat customers: %d"
          % ("no repeat orders in file" if median_gap is None else
             ("%g" % median_gap), summary["repeat_customers"]))
    if skipped:
        print("NOTE: skipped %d rows: %d without a customer, %d with an unreadable date, %d with a "
              "slash date that could be day-first or month-first (pass --date-order)."
              % (skipped, no_customer, bad_date, ambiguous_date))
    if unknown_value_orders:
        print("PARTIAL VALUE: %d of %d orders have no readable value (%d blank, %d unreadable, %d "
              "such as 1,234 that could be a thousand or a decimal: pass --number-format). They still "
              "count as orders, so cohorts, repeat rates and gaps use them. A customer with one inside "
              "a horizon is left out of that horizon's average, shown as (known of mature)."
              % (unknown_value_orders, len(orders), unknown_value_rows["blank"],
                 unknown_value_rows["unreadable"], unknown_value_rows["ambiguous"]))
    if merged_rows:
        print("NOTE: %d line rows were folded into their orders by order id." % merged_rows)
    if refund_rows:
        print("NOTE: %d negative-value rows (refunds) totalling %.2f %s%s."
              % (len(refund_rows), refunds_total,
                 "were subtracted from cohort value on their dates" if args.net_refunds
                 else "are NOT in the cohort values below (pass --net-refunds to subtract them)",
                 "; %d belong to customers with no order in the file" % refunds_unmatched
                 if refunds_unmatched else ""))
    if after:
        print("NOTE: %d orders dated after --as-of were left out." % len(after))
    print()
    print("%-14s %10s %9s %17s %17s %17s %17s"
          % (args.by, "customers", "repeat_%", "d30 (n)", "d90 (n)", "d180 (n)", "d365 (n)"))
    for r in report:
        cells = []
        for hz in HORIZONS:
            v = r["d%d" % hz]
            m = r["d%d_mature" % hz]
            k = r["d%d_value_known" % hz]
            if m == 0:
                cells.append("-")
            elif v is None:
                cells.append("n/a (0 of %d)" % m)
            elif k < m:
                cells.append("%.2f (%d of %d)" % (v, k, m))
            else:
                cells.append("%.2f (%d)" % (v, m))
        print("%-14s %10d %9.1f %17s %17s %17s %17s"
              % (r["group"], r["customers"], r["repeat_rate_pct"], *cells))
    print()
    print("Each horizon is averaged over the customers OLD ENOUGH to have reached it,")
    print("and (n) is how many that was, measured against %s. A dash means nobody in" % as_of)
    print("that group has reached the horizon yet. It is not a zero, and a small (n)")
    print("is not a comparable number: say the n whenever you quote the value.")
    print("(known of mature) means some of those customers had an order of unknown value")
    print("in the window and are not in the average; n/a means none had a known value.")
    print("repeat_% counts every customer in the group, including recent ones, so it")
    print("understates a young group; compare it only between groups of similar age.")
    if (as_of - orders[0]["date"]).days < 365:
        print()
        print("NOTE: this export spans %d days, so no 365-day horizon can exist in it."
              % (as_of - orders[0]["date"]).days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
