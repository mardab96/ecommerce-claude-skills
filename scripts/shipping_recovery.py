#!/usr/bin/env python3
"""Compare shipping charged against shipping paid, by zone and order value.

Used by: shipping-economics-review-ecommerce

Why this exists: the shipping gap is invisible in aggregate and obvious once you
band it. A store recovering 92% overall can still lose money on every order under
a threshold, and that is the finding. Banding, per-zone recovery and the
threshold test against the real order distribution are all counting problems, so
they belong here rather than in an estimate.

Input: one CSV with a row per ORDER, all in ONE currency (a currency column with
more than one code stops the run; split the file per currency).

  order_value, shipping_charged, shipping_cost   required
  zone or country                                optional, gives per-zone recovery

A blank shipping_charged is NOT read as free shipping, because that would turn
every missing cell into a loss. Those rows are counted and left out; write 0 where
delivery really was free. Amounts such as 1,234 or 1.234 can be a thousand or a
decimal; the file settles it when it also holds 1.234,56 or 1,234.56, otherwise
pass --number-format. A value that cannot be read is counted and left out, never
turned into zero.

usage:
  python3 scripts/shipping_recovery.py orders.csv
  python3 scripts/shipping_recovery.py orders.csv --threshold 50 --json
  python3 scripts/shipping_recovery.py orders.csv --number-format eu

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import json
import re
import sys

ALIASES = {
    "order_value": ["order value", "order_value", "subtotal", "total", "net sales", "revenue"],
    "shipping_charged": ["shipping charged", "shipping_charged", "shipping", "shipping revenue",
                         "shipping collected", "shipping price"],
    "shipping_cost": ["shipping cost", "shipping_cost", "carrier cost", "fulfilment cost",
                      "fulfillment cost", "postage"],
    "zone": ["zone", "country", "shipping country", "region", "destination"],
}
BANDS = [(0, 25), (25, 50), (50, 75), (75, 100), (100, 150), (150, 250), (250, None)]

CURRENCY_HEADERS = ("currency", "currency code", "presentment currency", "shop currency")


TOTAL_LABELS = {"total", "totals", "grand total"}


def is_total_row(row, *name_cols):
    """True for an export's own totals line. Counting it next to the rows it
    sums would double every figure."""
    for cell in [next(iter(row.values()), "")] + [row.get(c) for c in name_cols]:
        label = str(cell or "").strip().casefold()
        if label in TOTAL_LABELS or label.startswith("total:"):
            print("NOTE: totals row left out: %s" % cell, file=sys.stderr)
            return True
    return False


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

def band_label(lo, hi):
    return "%d-%d" % (lo, hi) if hi is not None else "%d+" % lo


def median(sorted_values):
    n = len(sorted_values)
    mid = n // 2
    return sorted_values[mid] if n % 2 else (sorted_values[mid - 1] + sorted_values[mid]) / 2.0


def summarise(rows):
    charged = sum(r["charged"] for r in rows)
    cost = sum(r["cost"] for r in rows)
    return {
        "orders": len(rows),
        "charged": round(charged, 2),
        "cost": round(cost, 2),
        "gap": round(charged - cost, 2),
        "recovery_pct": round(charged / cost * 100.0, 1) if cost else None,
        "gap_per_order": round((charged - cost) / len(rows), 2) if rows else 0.0,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--threshold", type=float, default=None,
                    help="current free shipping threshold, tested against the real distribution")
    ap.add_argument("--near-pct", type=float, default=15.0,
                    help="how far above the threshold counts as 'just above' (percent, default 15)")
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.threshold is not None and args.threshold <= 0:
        print("--threshold must be above 0", file=sys.stderr)
        return 2
    if args.near_pct < 0:
        print("--near-pct must be 0 or more", file=sys.stderr)
        return 2

    try:
        with open(args.csv_path, newline="", encoding="utf-8-sig") as fh:
            raw_rows = list(csv.DictReader(fh))
    except OSError as exc:
        print("could not read %s: %s" % (args.csv_path, exc), file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        print("could not read %s as UTF-8 text; save the export as CSV UTF-8" % args.csv_path,
              file=sys.stderr)
        return 2
    if not raw_rows:
        print("no rows", file=sys.stderr)
        return 2

    header = {norm(h): h for h in raw_rows[0].keys() if h}
    cm = {}
    for key, aliases in ALIASES.items():
        for alias in aliases:
            if alias in header:
                cm[key] = header[alias]
                break
    missing = [k for k in ("order_value", "shipping_charged", "shipping_cost") if k not in cm]
    if missing:
        print("missing required columns: %s" % ", ".join(missing), file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in raw_rows[0].keys() if h), file=sys.stderr)
        return 2

    raw_rows = [r for r in raw_rows if not is_total_row(r, cm.get("zone"))]

    codes = currency_codes(raw_rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); amounts cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2

    fmt = args.number_format or infer_number_format(
        row.get(cm[k]) for row in raw_rows
        for k in ("order_value", "shipping_charged", "shipping_cost"))
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    orders = []
    unreadable = ambiguous = charged_blank = negative_rows = negative_shipping = 0
    for row in raw_rows:
        value, v_status = parse_number(row.get(cm["order_value"]), fmt)
        cost, c_status = parse_number(row.get(cm["shipping_cost"]), fmt)
        charged, s_status = parse_number(row.get(cm["shipping_charged"]), fmt)
        statuses = (v_status, c_status, s_status)
        if "ambiguous" in statuses:
            ambiguous += 1
            continue
        if v_status != "ok" or c_status != "ok":
            unreadable += 1
            continue
        if s_status == "blank":
            charged_blank += 1
            continue
        if s_status != "ok":
            unreadable += 1
            continue
        if value < 0:
            # refund and adjustment rows carry a negative order value. They
            # belong to no value band, so counting them in the total while
            # dropping them from every band makes the two disagree silently.
            negative_rows += 1
            continue
        if cost < 0 or charged < 0:
            negative_shipping += 1
            continue
        orders.append({
            "value": value,
            "cost": cost,
            "charged": charged,
            "zone": (str(row.get(cm["zone"]) or "").strip() or "(unknown)") if cm.get("zone") else "(all)",
        })
    if not orders:
        print("no usable orders (%d rows had a blank shipping_charged, %d an unreadable amount, "
              "%d an ambiguous amount)" % (charged_blank, unreadable, ambiguous), file=sys.stderr)
        return 2

    overall = summarise(orders)

    by_band = []
    for lo, hi in BANDS:
        sel = [o for o in orders if o["value"] >= lo and (hi is None or o["value"] < hi)]
        if not sel:
            continue
        s = summarise(sel)
        s["band"] = band_label(lo, hi)
        by_band.append(s)

    by_zone = []
    if cm.get("zone"):
        zones = {}
        for o in orders:
            zones.setdefault(o["zone"], []).append(o)
        for z, sel in sorted(zones.items(), key=lambda kv: -len(kv[1])):
            s = summarise(sel)
            s["zone"] = z
            by_zone.append(s)

    median_value = median(sorted(o["value"] for o in orders))
    threshold_read = None
    if args.threshold is not None:
        below = [o for o in orders if o["value"] < args.threshold]
        above = [o for o in orders if o["value"] >= args.threshold]
        near_limit = args.threshold * (1 + args.near_pct / 100.0)
        just_above = [o for o in above if o["value"] < near_limit]
        threshold_read = {
            "threshold": args.threshold,
            "orders_below": len(below),
            "orders_above": len(above),
            "share_above_pct": round(len(above) / len(orders) * 100.0, 1),
            "near_pct": args.near_pct,
            "orders_just_above_pct": round(len(just_above) / len(orders) * 100.0, 1),
            "gap_on_orders_above": summarise(above)["gap"] if above else 0.0,
            "median_order_value": round(median_value, 2),
        }

    excluded = {
        "unreadable_amount": unreadable,
        "ambiguous_amount": ambiguous,
        "shipping_charged_blank": charged_blank,
        "negative_order_value": negative_rows,
        "negative_shipping_amount": negative_shipping,
    }
    result = {"overall": overall, "by_band": by_band, "by_zone": by_zone,
              "threshold": threshold_read, "currency": codes[0] if codes else None,
              "number_format": fmt, "rows_excluded": excluded,
              "rows_skipped": unreadable + ambiguous + charged_blank,
              "negative_value_rows_excluded": negative_rows}

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print("orders: %d   charged: %.2f   carrier cost: %.2f   gap: %+.2f   recovery: %s%s"
          % (overall["orders"], overall["charged"], overall["cost"], overall["gap"],
             "-" if overall["recovery_pct"] is None else "%.1f%%" % overall["recovery_pct"],
             "   currency: %s" % codes[0] if codes else ""))
    if unreadable:
        print("NOTE: %d rows left out because an order value or shipping amount could not be read." % unreadable)
    if ambiguous:
        print("NOTE: %d rows left out because an amount such as 1,234 could be a thousand or a "
              "decimal. Pass --number-format us or eu once you know which the export uses." % ambiguous)
    if charged_blank:
        print("NOTE: %d rows left out because shipping_charged is blank. A blank is not free "
              "shipping; write 0 for orders that really shipped free and run again." % charged_blank)
    if negative_rows:
        print("NOTE: %d rows excluded as refunds or adjustments (negative order value)." % negative_rows)
    if negative_shipping:
        print("NOTE: %d rows left out because a shipping amount is negative (credit or adjustment)."
              % negative_shipping)
    print()
    print("%-10s %8s %12s %12s %12s %10s" % ("band", "orders", "charged", "cost", "gap", "gap/order"))
    for b in by_band:
        print("%-10s %8d %12.2f %12.2f %12.2f %10.2f"
              % (b["band"], b["orders"], b["charged"], b["cost"], b["gap"], b["gap_per_order"]))
    if by_zone:
        print()
        print("%-18s %8s %12s %10s" % ("zone", "orders", "gap", "recovery"))
        for z in by_zone[:12]:
            print("%-18s %8d %12.2f %10s"
                  % (z["zone"][:18], z["orders"], z["gap"],
                     "-" if z["recovery_pct"] is None else "%.1f%%" % z["recovery_pct"]))

    losing = [b for b in by_band if b["gap"] < 0]
    if losing:
        print()
        print("Bands losing money on delivery: %s"
              % ", ".join("%s (%d orders, %+.2f)" % (b["band"], b["orders"], b["gap"]) for b in losing))

    if threshold_read:
        t = threshold_read
        print()
        print("Threshold %.2f: %d orders below, %d above (%.1f%% of orders)."
              % (t["threshold"], t["orders_below"], t["orders_above"], t["share_above_pct"]))
        print("Median order value is %.2f." % t["median_order_value"])
        print("%.1f%% of orders sit within %.0f%% above the threshold (--near-pct)."
              % (t["orders_just_above_pct"], t["near_pct"]))
        if t["median_order_value"] > t["threshold"]:
            print("NOTE: the median order is already above the threshold, so most orders get free "
                  "delivery. Whether the threshold changed any basket cannot be seen in one file of "
                  "orders; compare with orders from before it was set.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
