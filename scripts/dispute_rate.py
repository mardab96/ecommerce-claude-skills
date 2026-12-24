#!/usr/bin/env python3
"""Rate and cluster disputes against the period they belong to.

Used by: chargeback-fraud-pattern-review-ecommerce

Why this exists: the dispute rate is almost always computed against the wrong
denominator. A dispute filed in March belongs to the transaction that happened
in January, so dividing this month's disputes by this month's orders understates
a rising problem and overstates a falling one. Getting that right is arithmetic,
not judgement, and doing it by hand is how a store reassures itself into a
provider warning.

Input: one CSV with a row per DISPUTE, all in ONE currency (a currency column
with more than one code stops the run).

  amount, reason                      required
  transaction_date                    strongly recommended, the ORIGINAL sale date
  filed_date                          optional, when the dispute was raised
  outcome                             optional, won / lost / pending

Order volume for the same period is passed as a flag, because it lives in a
different export. Write whole numbers; a thousands separator is fine, and a
month or count that cannot be read stops the run instead of being skipped:
  --orders-per-month "2026-01=1,200,2026-02=1310"

Rates use ONLY disputes with a transaction date, grouped by the month of the sale,
so numerator and denominator describe the same orders. A dispute with only a filing
date is listed separately by filing month, without a rate, because a filing month
is not a sale month. A dispute with neither date is counted as undated.

Maturity. Disputes arrive weeks after the sale, so a recent month's rate is still
filling up. A month that ended less than --window-days before the reference date
(--as-of, else the newest date in the file) is marked immature with a "*" and its
rate is a floor, not the final figure. 120 days is a typical card-network filing
window; use the one your processor states.

Slash dates such as 03/04/2026 can be day-first or month-first. The file settles it
when it holds a date like 13/04/2026; otherwise pass --date-order, or those rows are
counted as undated. Amounts such as 1,234 are settled the same way, or with
--number-format. A blank or unreadable amount is counted, never turned into zero.

usage:
  python3 scripts/dispute_rate.py disputes.csv
  python3 scripts/dispute_rate.py disputes.csv --orders-per-month "2026-01=1200" --json

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta

ALIASES = {
    "amount": ["amount", "disputed amount", "value", "total"],
    "reason": ["reason", "reason code", "dispute reason", "category"],
    "transaction_date": ["transaction date", "charge date", "order date", "created",
                         "transaction_date", "sale date"],
    "filed_date": ["filed date", "dispute date", "opened", "filed_date"],
    "outcome": ["outcome", "status", "result", "resolution"],
}

# Reason codes vary by scheme and change; these families are what the analysis
# turns on, and anything unmatched stays visible rather than being forced.
FAMILIES = [
    ("not_received", re.compile(r"not received|non.?receipt|undelivered|never arrived|13\.1", re.I)),
    ("not_as_described", re.compile(r"not as described|defect|damaged|quality|misrepresent|13\.3|13\.5", re.I)),
    ("subscription", re.compile(r"recurring|subscription|cancel|13\.2", re.I)),
    ("duplicate_or_error", re.compile(r"duplicate|processing error|incorrect amount|12\.", re.I)),
    ("fraud", re.compile(r"fraud|unauthori[sz]ed|10\.", re.I)),
]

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

def family_of(reason):
    for name, pattern in FAMILIES:
        if pattern.search(reason or ""):
            return name
    return "unclassified"


def parse_volumes(text):
    """{'YYYY-MM': orders} from a flag value, or (None, message) when a part cannot
    be read. Parts are split on a comma or semicolon only when a new YYYY-MM= follows,
    so a thousands separator in a count is not mistaken for a separator between parts."""
    volumes = {}
    parts = [p for p in re.split(r"[,;]\s*(?=\d{4}-\d{2}\s*=)", text.strip()) if p.strip()]
    for part in parts:
        match = re.fullmatch(r"\s*(\d{4}-(?:0[1-9]|1[0-2]))\s*=\s*(\S+)\s*", part)
        if not match:
            return None, "cannot read %r; write it as YYYY-MM=count" % part.strip()
        month, count = match.groups()
        if re.fullmatch(r"\d{1,3}([,.\u00a0]\d{3})+|\d+", count):
            number = int(re.sub(r"[,.\u00a0]", "", count))
        else:
            return None, "cannot read the order count %r for %s; use a whole number" % (count, month)
        if number <= 0:
            return None, "the order count for %s must be above 0" % month
        if month in volumes:
            return None, "%s appears twice in --orders-per-month" % month
        volumes[month] = number
    return volumes, None


def month_end(month):
    y, m = int(month[:4]), int(month[5:7])
    return (date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--orders-per-month", default="",
                    help='e.g. "2026-01=1200,2026-02=1310"')
    ap.add_argument("--window-days", type=int, default=120,
                    help="a month that ended less than this many days before the reference date "
                         "is marked immature (default 120, a typical card-network filing window)")
    ap.add_argument("--as-of", default=None,
                    help="reference date YYYY-MM-DD (default: newest date in the file)")
    ap.add_argument("--date-order", choices=("dmy", "mdy"), default=None,
                    help="how to read slash dates such as 03/04/2026 when the file does not settle it")
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    volumes, problem = parse_volumes(args.orders_per_month)
    if problem:
        print("--orders-per-month: %s" % problem, file=sys.stderr)
        return 2
    if args.window_days < 0:
        print("--window-days must be 0 or more", file=sys.stderr)
        return 2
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

    header = {norm(h): h for h in rows[0].keys() if h}
    cm = {}
    for key, aliases in ALIASES.items():
        for alias in aliases:
            if alias in header:
                cm[key] = header[alias]
                break
    missing = [k for k in ("amount", "reason") if k not in cm]
    if missing:
        print("missing required columns: %s" % ", ".join(missing), file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
        return 2

    rows = [r for r in rows if not is_total_row(
        r, cm["reason"], cm.get("transaction_date"), cm.get("filed_date"))]

    codes = currency_codes(rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); amounts cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2
    date_cols = [cm[k] for k in ("transaction_date", "filed_date") if cm.get(k)]
    order = args.date_order or infer_date_order(r.get(c) for r in rows for c in date_cols)
    if order == "conflict":
        print("the date columns mix day-first and month-first slash dates; pass --date-order "
              "dmy or mdy after checking the export", file=sys.stderr)
        return 2
    fmt = args.number_format or infer_number_format(r.get(cm["amount"]) for r in rows)
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    disputes = []
    amount_blank = amount_unreadable = amount_ambiguous = ambiguous_dates = 0
    for row in rows:
        reason = str(row.get(cm["reason"]) or "").strip()
        tdate = fdate = None
        for name in ("transaction_date", "filed_date"):
            if not cm.get(name):
                continue
            d = parse_date(row.get(cm[name]), order)
            if d is AMBIGUOUS:
                ambiguous_dates += 1
                d = None
            if name == "transaction_date":
                tdate = d
            else:
                fdate = d
        amount, status = parse_number(row.get(cm["amount"]), fmt)
        if status == "blank":
            amount_blank += 1
        elif status == "unreadable":
            amount_unreadable += 1
        elif status == "ambiguous":
            amount_ambiguous += 1
        disputes.append({
            "amount": None if amount is None else abs(amount),
            "reason": reason,
            "family": family_of(reason),
            "sale_month": tdate.strftime("%Y-%m") if tdate else None,
            "filed_month": fdate.strftime("%Y-%m") if (fdate and not tdate) else None,
            "dates": [x for x in (tdate, fdate) if x],
            "outcome": norm(row.get(cm["outcome"])) if cm.get("outcome") else "",
        })
    amount_unknown = amount_blank + amount_unreadable + amount_ambiguous

    all_dates = [x for d in disputes for x in d["dates"]]
    as_of = as_of_arg or (max(all_dates) if all_dates else None)

    def value(d):
        return d["amount"] or 0.0

    fams = {}
    for d in disputes:
        f = fams.setdefault(d["family"], {"count": 0, "value": 0.0})
        f["count"] += 1
        f["value"] += value(d)

    by_month = {}
    for d in disputes:
        if not d["sale_month"]:
            continue
        m = by_month.setdefault(d["sale_month"], {"count": 0, "value": 0.0, "rate_pct": None})
        m["count"] += 1
        m["value"] += value(d)
    for month, m in by_month.items():
        if month in volumes:
            m["rate_pct"] = round(m["count"] / volumes[month] * 100.0, 3)
        m["immature"] = bool(as_of and (as_of - month_end(month)).days < args.window_days)

    by_filed_month = {}
    for d in disputes:
        if d["filed_month"]:
            m = by_filed_month.setdefault(d["filed_month"], {"count": 0, "value": 0.0})
            m["count"] += 1
            m["value"] += value(d)
    undated = sum(1 for d in disputes if not d["sale_month"] and not d["filed_month"])
    filing_only = sum(1 for d in disputes if d["filed_month"])
    outcomes = {}
    for d in disputes:
        if d["outcome"]:
            outcomes[d["outcome"]] = outcomes.get(d["outcome"], 0) + 1

    total_value = sum(value(d) for d in disputes)
    result = {
        "disputes": len(disputes),
        "total_value": round(total_value, 2),
        "amount_unknown_disputes": amount_unknown,
        "dated_by_transaction_date": sum(1 for d in disputes if d["sale_month"]),
        "filing_date_only": filing_only,
        "undated": undated,
        "ambiguous_slash_dates": ambiguous_dates,
        "as_of": as_of.isoformat() if as_of else None,
        "window_days": args.window_days,
        "currency": codes[0] if codes else None,
        "date_order": order, "number_format": fmt,
        "families": {k: {"count": v["count"], "value": round(v["value"], 2),
                         "share_pct": round(v["count"] / len(disputes) * 100.0, 1)}
                     for k, v in sorted(fams.items(), key=lambda kv: -kv[1]["count"])},
        "outcomes": outcomes,
        "by_month": {k: {"count": v["count"], "value": round(v["value"], 2),
                         "rate_pct": v["rate_pct"], "immature": v["immature"]}
                     for k, v in sorted(by_month.items())},
        "by_filing_month_no_sale_date": {k: {"count": v["count"], "value": round(v["value"], 2)}
                                         for k, v in sorted(by_filed_month.items())},
        "months_without_order_volume": sorted(m for m in by_month if m not in volumes),
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print("disputes: %d   total value: %.2f%s%s"
          % (result["disputes"], result["total_value"],
             "   currency: %s" % codes[0] if codes else "",
             "   as of: %s" % as_of if as_of else ""))
    if amount_unknown:
        print("NOTE: %d disputes have a blank, unreadable or ambiguous amount (such as 1,234; pass "
              "--number-format). They are counted but add nothing to any value, so values are a "
              "lower bound." % amount_unknown)
    if not cm.get("transaction_date"):
        print("WARNING: no transaction date column, so no monthly rate can be computed. A filing "
              "month is not a sale month, and rating by it understates a rising problem. This is "
              "the single most common way a dispute rate reads better than it is.")
    if filing_only:
        print("NOTE: %d disputes have no transaction date. They are NOT in the monthly rates below; "
              "see the filing-month table." % filing_only)
    if undated:
        print("NOTE: %d disputes have no usable date at all and appear in no month%s."
              % (undated, " (%d slash dates were ambiguous; pass --date-order)" % ambiguous_dates
                 if ambiguous_dates else ""))
    print()
    print("%-20s %8s %12s %9s" % ("reason family", "count", "value", "share"))
    for name, f in result["families"].items():
        print("%-20s %8d %12.2f %8.1f%%" % (name, f["count"], f["value"], f["share_pct"]))
    if "unclassified" in result["families"]:
        print("  unclassified reasons stay visible rather than being forced into a "
              "family. Read them before drawing conclusions.")
    print("  a family is the reason the cardholder or scheme recorded; it is not a verified cause.")
    if outcomes:
        print("outcomes: " + ", ".join("%s %d" % kv for kv in sorted(outcomes.items(), key=lambda kv: -kv[1])))
    print()
    print("%-10s %8s %12s %10s" % ("month", "count", "value", "rate"))
    immature_shown = False
    for month, m in result["by_month"].items():
        rate = "-" if m["rate_pct"] is None else "%.3f%%%s" % (m["rate_pct"], "*" if m["immature"] else "")
        immature_shown = immature_shown or (m["immature"] and m["rate_pct"] is not None)
        print("%-10s %8d %12.2f %10s" % (month, m["count"], m["value"], rate))
    if immature_shown:
        print("* month ended less than %d days before %s: more disputes can still arrive, so this "
              "rate is a floor." % (args.window_days, as_of))
    if result["months_without_order_volume"]:
        print()
        print("No order volume supplied for: %s. A count without a denominator is "
              "not a rate, so those months show a dash."
              % ", ".join(result["months_without_order_volume"]))
    if by_filed_month:
        print()
        print("disputes with no transaction date, by FILING month (no rate possible):")
        for month, m in sorted(by_filed_month.items()):
            print("%-10s %8d %12.2f" % (month, m["count"], m["value"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
