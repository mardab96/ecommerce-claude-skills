#!/usr/bin/env python3
"""Measure a promo against a baseline, including the period after it.

Used by: promo-discount-impact-review-ecommerce

Why this exists: the promo week always beats an ordinary week, so the promo
always looks like it worked. The question is what the surrounding weeks did.
This computes the baseline, the window, and the recovery period on the same
footing, so a dip after the promo shows up as the negative number it is instead
of being left out of the story. It measures the dip; it does not say why it
happened.

Input: one CSV with a row per DAY (or per order; days are aggregated), all in ONE
currency (a currency column with more than one code stops the run).

  date, revenue      required
  orders             optional, gives AOV and orders per day
  ad_spend           optional, so budget-driven lift is not credited to the discount
  discount           optional, total discount given that day

Slash dates such as 03/04/2026 can be day-first or month-first. The file settles
it when it holds a date like 13/04/2026; otherwise pass --date-order, or those
rows are counted and left out. Amounts such as 1,234 are settled the same way,
or with --number-format. A value that cannot be read is counted and left out,
never turned into zero.

usage:
  python3 scripts/promo_impact.py daily.csv --promo-start 2026-11-27 --promo-end 2026-12-01
  python3 scripts/promo_impact.py daily.csv --promo-start ... --promo-end ... --json

Baseline defaults to the 28 days before the promo, recovery to the same number
of days as the promo itself. Both are overridable. A day with no row in the file
is skipped by default (per-day figures use the days that are present); pass
--missing-days zero when a missing day really means no sales.

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta

ALIASES = {
    "date": ["date", "day", "order date", "created at", "processed at"],
    "revenue": ["revenue", "net sales", "total sales", "sales", "total"],
    "orders": ["orders", "order count", "number of orders"],
    "ad_spend": ["ad spend", "spend", "amount spent", "marketing cost"],
    "discount": ["discount", "discounts", "discount amount", "total discounts"],
}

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

def window_stats(days, start, end, missing_zero):
    rows = [d for d in days.values() if start <= d["date"] <= end]
    n = (end - start).days + 1
    present = len(rows)
    denom = n if missing_zero else present
    rev = sum(r["revenue"] for r in rows)
    orders = sum(r["orders"] for r in rows)
    spend = sum(r["ad_spend"] for r in rows)
    disc = sum(r["discount"] for r in rows)

    def per_day(x):
        return round(x / denom, 2) if denom else None

    return {
        "days": n, "days_with_data": present,
        "revenue": round(rev, 2), "revenue_per_day": per_day(rev),
        "orders": round(orders, 2), "orders_per_day": per_day(orders),
        "aov": round(rev / orders, 2) if orders else None,
        "ad_spend": round(spend, 2), "ad_spend_per_day": per_day(spend),
        "discount_given": round(disc, 2),
    }


def fmt_money(x):
    return "-" if x is None else "%.2f" % x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--promo-start", required=True)
    ap.add_argument("--promo-end", required=True)
    ap.add_argument("--baseline-days", type=int, default=28)
    ap.add_argument("--recovery-days", type=int, default=None)
    ap.add_argument("--missing-days", choices=("skip", "zero"), default="skip",
                    help="skip (default): per-day figures use days present in the file; "
                         "zero: a day with no row counts as zero sales")
    ap.add_argument("--spend-rise-pct", type=float, default=10.0,
                    help="warn when ad spend per day rose by more than this percent (default 10)")
    ap.add_argument("--date-order", choices=("dmy", "mdy"), default=None,
                    help="how to read slash dates such as 03/04/2026 when the file does not settle it")
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.baseline_days < 1:
        print("--baseline-days must be at least 1", file=sys.stderr)
        return 2
    if args.recovery_days is not None and args.recovery_days < 0:
        print("--recovery-days must be 0 or more", file=sys.stderr)
        return 2

    p_start = parse_date(args.promo_start, args.date_order)
    p_end = parse_date(args.promo_end, args.date_order)
    if p_start is AMBIGUOUS or p_end is AMBIGUOUS:
        print("promo date such as 03/04/2026 could be day-first or month-first; write it "
              "as YYYY-MM-DD or pass --date-order", file=sys.stderr)
        return 2
    if not p_start or not p_end or p_end < p_start:
        print("promo start/end must be valid dates with end on or after start", file=sys.stderr)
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
    for req in ("date", "revenue"):
        if req not in cm:
            print("missing required column: %s" % req, file=sys.stderr)
            print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
            return 2

    codes = currency_codes(rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); amounts cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2

    order = args.date_order or infer_date_order(r.get(cm["date"]) for r in rows)
    if order == "conflict":
        print("the date column mixes day-first and month-first slash dates; pass --date-order "
              "dmy or mdy after checking the export", file=sys.stderr)
        return 2
    amount_keys = [k for k in ("revenue", "orders", "ad_spend", "discount") if cm.get(k)]
    fmt = args.number_format or infer_number_format(
        r.get(cm[k]) for r in rows for k in amount_keys)
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    days = {}
    bad_date = ambiguous_date = bad_revenue = ambiguous_amount = 0
    optional_bad = {"orders": 0, "ad_spend": 0, "discount": 0}
    for row in rows:
        d = parse_date(row.get(cm["date"]), order)
        if d is AMBIGUOUS:
            ambiguous_date += 1
            continue
        if d is None:
            bad_date += 1
            continue
        revenue, r_status = parse_number(row.get(cm["revenue"]), fmt)
        if r_status == "ambiguous":
            ambiguous_amount += 1
            continue
        if r_status != "ok":
            bad_revenue += 1
            continue
        rec = days.setdefault(d, {"date": d, "revenue": 0.0, "orders": 0.0,
                                  "ad_spend": 0.0, "discount": 0.0})
        rec["revenue"] += revenue
        for key in ("orders", "ad_spend", "discount"):
            if cm.get(key):
                value, status = parse_number(row.get(cm[key]), fmt)
                if status == "ok":
                    rec[key] += value
                else:
                    optional_bad[key] += 1
    if not days:
        print("no parseable dates and revenue (%d bad dates, %d ambiguous slash dates, %d unreadable "
              "revenue cells, %d ambiguous amounts). For slash dates pass --date-order dmy or mdy; "
              "for amounts like 1,234 pass --number-format."
              % (bad_date, ambiguous_date, bad_revenue, ambiguous_amount), file=sys.stderr)
        return 2

    missing_zero = args.missing_days == "zero"
    promo_len = (p_end - p_start).days + 1
    rec_len = args.recovery_days if args.recovery_days is not None else promo_len

    base = window_stats(days, p_start - timedelta(days=args.baseline_days),
                        p_start - timedelta(days=1), missing_zero)
    promo = window_stats(days, p_start, p_end, missing_zero)
    after = (window_stats(days, p_end + timedelta(days=1), p_end + timedelta(days=rec_len),
                          missing_zero) if rec_len else None)

    for w in (base, promo, after):
        if w is not None:
            # a column that is not in the file is "not given", not zero
            for key, fields in (("orders", ("orders", "orders_per_day")),
                                ("ad_spend", ("ad_spend", "ad_spend_per_day")),
                                ("discount", ("discount_given",))):
                if not cm.get(key):
                    for f in fields:
                        w[f] = None

    if not base["days_with_data"]:
        print("the file has no rows in the %d days before the promo (%s to %s), so there is no "
              "baseline to compare with" % (args.baseline_days,
                                            p_start - timedelta(days=args.baseline_days),
                                            p_start - timedelta(days=1)), file=sys.stderr)
        return 2
    if not promo["days_with_data"]:
        print("the file has no rows inside the promo window %s to %s" % (p_start, p_end),
              file=sys.stderr)
        return 2

    base_pd = base["revenue_per_day"]
    uplift = promo["revenue_per_day"] - base_pd
    has_after = after is not None and after["days_with_data"] > 0
    trough = (after["revenue_per_day"] - base_pd) if has_after else None
    combined_gain = (uplift * promo_len + trough * rec_len) if has_after else None

    spend_known = cm.get("ad_spend") and not optional_bad["ad_spend"]
    spend_rose = bool(
        spend_known and base["ad_spend_per_day"]
        and promo["ad_spend_per_day"] > base["ad_spend_per_day"] * (1 + args.spend_rise_pct / 100.0))

    windows = [("baseline", base), ("promo", promo)] + ([("recovery", after)] if after else [])
    coverage_warnings = []
    for label, w in windows:
        if w["days_with_data"] < w["days"]:
            # every gappy window matters: a missing baseline invalidates the
            # uplift, a missing recovery hides the dip. Collect them all
            # rather than letting the last one overwrite the rest.
            coverage_warnings.append(
                "%s window has %d of %d days present in the file"
                % (label, w["days_with_data"], w["days"]))
    if after is not None and not has_after:
        coverage_warnings.append("recovery window has no rows in the file, so the dip after the "
                                 "promo cannot be measured")
    complete = not coverage_warnings or missing_zero

    result = {
        "baseline": base, "promo": promo, "recovery": after,
        "promo_days": promo_len, "recovery_days": rec_len,
        "uplift_per_day_vs_baseline": round(uplift, 2),
        "trough_per_day_vs_baseline": None if trough is None else round(trough, 2),
        "net_revenue_vs_baseline_over_both_windows": None if combined_gain is None else round(combined_gain, 2),
        "discount_given_in_window": promo["discount_given"],
        "ad_spend_rose_during_promo": spend_rose,
        "missing_days": args.missing_days,
        "currency": codes[0] if codes else None,
        "date_order": order, "number_format": fmt,
        "rows_excluded": {"unreadable_date": bad_date, "ambiguous_slash_date": ambiguous_date,
                          "unreadable_revenue": bad_revenue, "ambiguous_amount": ambiguous_amount},
        "optional_cells_unreadable": optional_bad,
        "rows_skipped": bad_date + ambiguous_date + bad_revenue + ambiguous_amount,
        "coverage_warnings": coverage_warnings,
        "read_withheld": not complete,
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print("promo %s to %s (%d days), baseline %d days before, recovery %d days after%s"
          % (p_start, p_end, promo_len, args.baseline_days, rec_len,
             "   currency: %s" % codes[0] if codes else ""))
    print("file covers %s to %s" % (min(days), max(days)))
    for warning in coverage_warnings:
        print("WARNING: %s" % warning)
    notes = []
    if bad_date:
        notes.append("%d rows with an unreadable date" % bad_date)
    if ambiguous_date:
        notes.append("%d rows with a slash date that could be day-first or month-first "
                     "(pass --date-order)" % ambiguous_date)
    if bad_revenue:
        notes.append("%d rows with a blank or unreadable revenue" % bad_revenue)
    if ambiguous_amount:
        notes.append("%d rows with a revenue such as 1,234 that could be a thousand or a decimal "
                     "(pass --number-format)" % ambiguous_amount)
    if notes:
        print("NOTE: left out of every figure below: " + "; ".join(notes) + ".")
    for key, n in optional_bad.items():
        if n and cm.get(key):
            print("NOTE: %d blank or unreadable %s cells were not counted, so %s figures are a "
                  "lower bound." % (n, key.replace("_", " "), key.replace("_", " ")))
    print()
    print("%-12s %7s %12s %12s %10s %12s"
          % ("window", "days", "rev/day", "orders/day", "AOV", "spend/day"))
    for label, w in windows:
        print("%-12s %7s %12s %12s %10s %12s"
              % (label, "%d/%d" % (w["days_with_data"], w["days"]),
                 fmt_money(w["revenue_per_day"]),
                 fmt_money(w["orders_per_day"]) if cm.get("orders") else "-",
                 fmt_money(w["aov"]),
                 fmt_money(w["ad_spend_per_day"]) if cm.get("ad_spend") else "-"))
    print()
    print("uplift during promo:      %+12.2f per day" % uplift)
    if has_after:
        print("change after promo:       %+12.2f per day" % trough)
        print("net across both windows:  %+12.2f total" % combined_gain)
    if promo["discount_given"]:
        print("discount given away:      %12.2f" % promo["discount_given"])
    print()
    if not has_after:
        print("READ withheld: there is no recovery period in the file, so only the promo-window "
              "uplift is known.")
    elif not complete:
        print("READ withheld: at least one window is incomplete (see WARNING). Per-day figures "
              "use the days that are present; pass --missing-days zero only if a missing day "
              "means no sales.")
    elif trough < 0 and combined_gain <= 0:
        print("READ: the promo window plus its recovery period did not beat the baseline per day. "
              "The file shows the dip but not its cause (earlier buying, season, stock, ad changes).")
    elif trough < 0:
        print("READ: revenue per day after the promo was below the baseline. The gain over both "
              "windows is smaller than the promo window alone suggests.")
    if spend_rose:
        print("WARNING: ad spend per day rose %.0f%% during the promo. Lift cannot be "
              "credited to the discount without separating the two."
              % ((promo["ad_spend_per_day"] / base["ad_spend_per_day"] - 1) * 100))
    if not cm.get("ad_spend"):
        print("NOTE: no ad spend column, so budget-driven lift cannot be ruled out at all.")
    elif optional_bad["ad_spend"]:
        print("NOTE: ad spend has unreadable cells, so the spend comparison is withheld.")
    print("NOTE: the baseline is a plain average of the days before the promo. It does not adjust "
          "for weekday mix, season or another promo inside that window.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
