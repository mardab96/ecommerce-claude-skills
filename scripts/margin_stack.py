#!/usr/bin/env python3
"""Build the contribution margin stack per SKU from a CSV export.

Used by: contribution-margin-check-ecommerce

Why this exists: the margin skill multiplies and subtracts across six or seven
cost lines for every SKU in the catalog. A language model doing that by eye is
guessing, and a margin number that is quietly wrong is worse than no number,
because the owner will act on it. This does the arithmetic exactly and leaves
the judgement to the skill.

Input: one CSV with a row per SKU, all in ONE currency (a currency column with
more than one code stops the run). Column names are matched case-insensitively
and several common export spellings are accepted (see COLUMNS).

  sku, units                   required
  gross sales or net sales     required (see "Revenue basis")
  discounts                    optional, either sign accepted, magnitude is subtracted
  returns                      optional, either sign accepted, magnitude is subtracted
  cogs_unit or cogs_total      optional
  shipping_cost                optional, what the carrier charged you
  shipping_charged             optional, what the customer paid you (blank = none)
  packaging_cost               optional
  ad_spend                     optional, spend attributed to this SKU
  orders                       optional, orders containing the SKU (for a fixed fee)

Revenue basis. A column named "net sales" or "net revenue" is already net of
discounts and returns, so they are NOT subtracted again. "gross sales", "revenue",
"sales" and "total sales" are read as BEFORE discounts and returns, which are then
subtracted. A generic name such as "revenue" could be either, so the run says so;
pass --revenue-basis net when it is already net.

Nothing is invented. A cost line that is not in the file, or is blank for a SKU,
is MISSING, not zero: the SKU is flagged, its margin percentage and breakeven
ROAS are withheld (a percentage over an incomplete stack is not a margin), and it
is left out of the CM2 total. The lines that must be present are COGS, shipping,
packaging and both fees. Fee rates are passed as flags because they are usually a
rate, not a column:
  --payment-fee-pct 2.9 --payment-fee-fixed 0.30 --platform-fee-pct 2.0
A fee you did not pass is missing, not 0%; pass 0 to say there is none. A fixed
per-order fee needs an orders column or --units-per-order, otherwise it would be
charged once per unit, so it is missing too. If a line is truly nil for you, say so
with --assume-zero shipping_cost,packaging_cost,ad_spend.

A row with a blank or unreadable units or revenue is counted and left out, never
turned into zero. Amounts such as 1,234 are settled by the rest of the file or by
--number-format.

usage:
  python3 scripts/margin_stack.py products.csv --payment-fee-pct 2.9 --platform-fee-pct 0
  python3 scripts/margin_stack.py products.csv --json

exit 0 = ran, 2 = could not run (missing file or required columns).
"""
import argparse
import csv
import json
import re
import sys

COLUMNS = {
    "sku": ["sku", "variant sku", "product sku", "id", "product id", "handle"],
    "name": ["name", "title", "product title", "product name"],
    "units": ["units", "quantity", "qty", "units sold", "net quantity", "items sold"],
    "gross": ["gross sales", "revenue", "total sales", "sales"],
    "net": ["net sales", "net revenue"],
    "discounts": ["discounts", "discount", "total discounts", "discount amount"],
    "returns": ["returns", "refunds", "returned value", "refund amount"],
    "cogs_unit": ["cogs unit", "cogs_unit", "unit cost", "cost per item", "cost per unit", "landed cost"],
    "cogs_total": ["cogs", "cogs total", "cogs_total", "total cost", "cost of goods"],
    "shipping_cost": ["shipping cost", "shipping_cost", "fulfilment cost", "fulfillment cost", "carrier cost"],
    "shipping_charged": ["shipping charged", "shipping_charged", "shipping revenue", "shipping collected"],
    "packaging_cost": ["packaging", "packaging cost", "packaging_cost"],
    "ad_spend": ["ad spend", "ad_spend", "spend", "marketing cost", "amount spent"],
    "orders": ["orders", "order count", "orders count", "number of orders"],
}
NUMERIC = ["units", "gross", "net", "discounts", "returns", "cogs_unit", "cogs_total",
           "shipping_cost", "shipping_charged", "packaging_cost", "ad_spend", "orders"]
ZERO_OK = ("shipping_cost", "packaging_cost", "ad_spend", "cogs", "payment_fee", "platform_fee")
COST_LINES = ("cogs", "shipping_cost", "packaging", "payment_fee", "platform_fee")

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

def build_map(header):
    seen = {norm(h): h for h in header if h}
    out = {}
    for key, aliases in COLUMNS.items():
        for alias in aliases:
            if alias in seen:
                out[key] = seen[alias]
                break
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--payment-fee-pct", type=float, default=None,
                    help="payment processor percentage fee; pass 0 if there is none")
    ap.add_argument("--payment-fee-fixed", type=float, default=None,
                    help="per-ORDER fixed fee; pass 0 if there is none. Needs an orders column, "
                         "or --units-per-order, so it is not charged once per unit")
    ap.add_argument("--units-per-order", type=float, default=None,
                    help="average units per order, used to convert the fixed fee "
                         "when the export has no orders column (1 = one unit per order)")
    ap.add_argument("--platform-fee-pct", type=float, default=None,
                    help="platform percentage fee; pass 0 if there is none")
    ap.add_argument("--revenue-basis", choices=("gross", "net"), default=None,
                    help="net = the revenue column is already net of discounts and returns")
    ap.add_argument("--assume-zero", default="",
                    help="comma list of cost lines that are genuinely nil: "
                         + ", ".join(ZERO_OK))
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    for flag, lo, hi in (("payment_fee_pct", 0, 100), ("platform_fee_pct", 0, 100)):
        v = getattr(args, flag)
        if v is not None and not lo <= v <= hi:
            print("--%s must be between %d and %d" % (flag.replace("_", "-"), lo, hi), file=sys.stderr)
            return 2
    if args.payment_fee_fixed is not None and args.payment_fee_fixed < 0:
        print("--payment-fee-fixed must be 0 or more", file=sys.stderr)
        return 2
    if args.units_per_order is not None and args.units_per_order <= 0:
        print("--units-per-order must be above 0", file=sys.stderr)
        return 2
    zero_lines = {x.strip() for x in args.assume_zero.split(",") if x.strip()}
    unknown_lines = sorted(zero_lines - set(ZERO_OK))
    if unknown_lines:
        print("--assume-zero: unknown line(s) %s; choose from %s"
              % (", ".join(unknown_lines), ", ".join(ZERO_OK)), file=sys.stderr)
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
        print("no rows in %s" % args.csv_path, file=sys.stderr)
        return 2

    colmap = build_map(rows[0].keys())
    header = {norm(h): h for h in rows[0].keys() if h}
    revenue_key = "net" if "net" in colmap else ("gross" if "gross" in colmap else None)
    missing_required = [k for k in ("sku", "units") if k not in colmap]
    if revenue_key is None:
        missing_required.append("gross sales or net sales")
    if missing_required:
        print("missing required columns: %s" % ", ".join(missing_required), file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
        return 2

    rows = [r for r in rows if not is_total_row(r, colmap["sku"])]

    codes = currency_codes(rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); amounts cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2
    fmt = args.number_format or infer_number_format(
        r.get(colmap[k]) for r in rows for k in NUMERIC if colmap.get(k))
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    if revenue_key == "net":
        basis, basis_guessed = "net", False
    elif args.revenue_basis:
        basis, basis_guessed = args.revenue_basis, False
    else:
        basis = "gross"
        basis_guessed = norm(colmap["gross"]) != "gross sales"

    unreadable = {}
    ambiguous = {}

    def num(row, key):
        """(value, state): value None unless state 'ok'; state also 'absent' (no
        such column), 'blank', 'unreadable' or 'ambiguous'."""
        col = colmap.get(key)
        if not col:
            return None, "absent"
        raw = row.get(col)
        if norm(raw) in ("n/a", "na", "none", "-", "null"):
            return None, "blank"
        value, state = parse_number(raw, fmt)
        if state == "unreadable":
            unreadable[key] = unreadable.get(key, 0) + 1
        elif state == "ambiguous":
            ambiguous[key] = ambiguous.get(key, 0) + 1
        return value, state

    # lines that are absent from the whole file
    absent = [k for k in ("discounts", "returns", "shipping_cost", "packaging_cost", "ad_spend")
              if k not in colmap]
    if "cogs_unit" not in colmap and "cogs_total" not in colmap:
        absent.insert(0, "cogs")
    # Fee inputs. Each one that was not passed is missing, not zero; "payment_fee"
    # or "platform_fee" in --assume-zero says the whole fee is nil.
    fixed_blocked = bool(args.payment_fee_fixed) and not colmap.get("orders") and not args.units_per_order
    fee_missing = []
    if "payment_fee" not in zero_lines:
        if args.payment_fee_pct is None:
            fee_missing.append("payment_fee_pct")
        if args.payment_fee_fixed is None:
            fee_missing.append("payment_fee_fixed")
        elif fixed_blocked:
            fee_missing.append("payment_fee_fixed (needs an orders column or --units-per-order)")
    if "platform_fee" not in zero_lines and args.platform_fee_pct is None:
        fee_missing.append("platform_fee_pct")

    out = []
    incomplete = 0
    negative_outflows = False
    left_out = {"blank_or_unreadable_units_or_revenue": 0, "no_sku": 0}
    for row in rows:
        sku = row.get(colmap["sku"], "")
        if not str(sku).strip():
            left_out["no_sku"] += 1
            continue
        units, u_state = num(row, "units")
        revenue, r_state = num(row, revenue_key)
        if u_state != "ok" or r_state != "ok":
            left_out["blank_or_unreadable_units_or_revenue"] += 1
            continue

        # Discounts and returns are money leaving the business. Exports disagree
        # about the sign: some write 120, some write -120, some write (120).
        # Taking the magnitude means both conventions subtract. Trusting the
        # sign would silently ADD a negative discount back to revenue and
        # inflate every margin below it. A blank cell in an existing column
        # means none.
        discounts_raw = num(row, "discounts")[0] or 0.0
        returns_raw = num(row, "returns")[0] or 0.0
        if discounts_raw < 0 or returns_raw < 0:
            negative_outflows = True
        discounts = abs(discounts_raw)
        returns = abs(returns_raw)

        cogs, _ = num(row, "cogs_total")
        if cogs is None:
            unit_cost, _ = num(row, "cogs_unit")
            cogs = unit_cost * units if unit_cost is not None else None
        orders_col_value, _ = num(row, "orders")
        ship_cost, _ = num(row, "shipping_cost")
        ship_charged = num(row, "shipping_charged")[0] or 0.0
        packaging, _ = num(row, "packaging_cost")
        ad_spend, _ = num(row, "ad_spend")
        if cogs is None and "cogs" in zero_lines:
            cogs = 0.0
        if ship_cost is None and "shipping_cost" in zero_lines:
            ship_cost = 0.0
        if packaging is None and "packaging_cost" in zero_lines:
            packaging = 0.0
        if ad_spend is None and "ad_spend" in zero_lines:
            ad_spend = 0.0

        if basis == "net":
            net_revenue = revenue + ship_charged
        else:
            net_revenue = revenue - discounts - returns + ship_charged

        # A fixed transaction fee is charged once per ORDER, not once per unit.
        # Multiplying it by units overstates the fee on every multi-unit basket
        # and understates the margin of exactly the products people buy in twos.
        if orders_col_value is not None and orders_col_value > 0:
            fee_orders = orders_col_value
        elif args.units_per_order:
            fee_orders = units / args.units_per_order
        else:
            fee_orders = None

        payment_fee = platform_fee = None
        if "payment_fee" in zero_lines:
            payment_fee = 0.0
        elif (args.payment_fee_pct is not None and args.payment_fee_fixed is not None
              and not fixed_blocked):
            payment_fee = net_revenue * (args.payment_fee_pct / 100.0)
            if args.payment_fee_fixed:
                payment_fee += args.payment_fee_fixed * fee_orders
        if "platform_fee" in zero_lines:
            platform_fee = 0.0
        elif args.platform_fee_pct is not None:
            platform_fee = net_revenue * (args.platform_fee_pct / 100.0)

        missing = [label for label, value in (
            ("cogs", cogs), ("shipping_cost", ship_cost), ("packaging", packaging),
            ("payment_fee", payment_fee), ("platform_fee", platform_fee),
            ("ad_spend", ad_spend)) if value is None]
        if missing:
            incomplete += 1
        stack_incomplete = any(m in COST_LINES for m in missing)

        cm2 = (net_revenue - (cogs or 0.0) - (payment_fee or 0.0) - (platform_fee or 0.0)
               - (ship_cost or 0.0) - (packaging or 0.0))
        cm3 = None if ad_spend is None else cm2 - ad_spend
        # A margin percentage computed on a stack that is missing a cost line is
        # not a margin, it is an artefact. Withhold the derived figures rather
        # than printing a clean number and hoping the caveat column gets read.
        cm2_pct = None if stack_incomplete else ((cm2 / net_revenue * 100.0) if net_revenue else None)
        # breakeven ROAS = revenue needed per unit of ad spend to cover variable cost
        breakeven_roas = None if stack_incomplete else ((net_revenue / cm2) if cm2 > 0 else None)

        out.append({
            "sku": str(sku).strip(),
            "name": row.get(colmap["name"], "") if colmap.get("name") else "",
            "units": round(units, 2),
            "net_revenue": round(net_revenue, 2),
            "cm2": round(cm2, 2),
            "cm2_complete": not stack_incomplete,
            "cm2_pct": round(cm2_pct, 1) if cm2_pct is not None else None,
            "cm3": round(cm3, 2) if cm3 is not None else None,
            "breakeven_roas": round(breakeven_roas, 2) if breakeven_roas else None,
            "missing_cost_lines": missing,
            "derived_figures_withheld": stack_incomplete,
        })

    if not out:
        print("no usable SKU rows (%d without a SKU, %d with a blank or unreadable units or "
              "revenue). For amounts like 1,234 pass --number-format."
              % (left_out["no_sku"], left_out["blank_or_unreadable_units_or_revenue"]), file=sys.stderr)
        return 2

    out.sort(key=lambda r: r["cm2"])
    complete = [r for r in out if r["cm2_complete"]]
    negative_before_ads = [r for r in out if r["cm2"] < 0]
    negative_after_ads = [r for r in out if r["cm2"] >= 0 and r["cm3"] is not None and r["cm3"] < 0]
    with_ads = [r for r in complete if r["cm3"] is not None]

    summary = {
        "skus": len(out),
        "assumed_zero_lines": sorted(zero_lines),
        "skus_with_complete_cm2_stack": len(complete),
        "skus_with_missing_cost_lines": incomplete,
        "cost_columns_absent_from_export": absent,
        "fee_flags_missing": fee_missing,
        "revenue_basis": basis,
        "revenue_basis_guessed": basis_guessed,
        "rows_left_out": left_out,
        "unreadable_cells": unreadable,
        "ambiguous_cells": ambiguous,
        "currency": codes[0] if codes else None,
        "number_format": fmt,
        "negative_outflow_values_normalised": negative_outflows,
        "total_cm2_complete_skus": round(sum(r["cm2"] for r in complete), 2),
        "total_cm3_complete_skus_with_ad_spend": round(sum(r["cm3"] for r in with_ads), 2) if with_ads else None,
        "negative_before_ad_spend": len(negative_before_ads),
        "negative_only_after_ad_spend": len(negative_after_ads),
    }

    if args.json:
        print(json.dumps({"summary": summary, "skus": out}, indent=2))
        return 0

    print("SKUs: %d   with a complete CM2 stack: %d   CM2 total (complete SKUs only): %s   "
          "CM3 total (complete, with ad spend): %s%s"
          % (summary["skus"], len(complete),
             "%.2f" % summary["total_cm2_complete_skus"] if complete else "-",
             "-" if summary["total_cm3_complete_skus_with_ad_spend"] is None
             else "%.2f" % summary["total_cm3_complete_skus_with_ad_spend"],
             "   currency: %s" % codes[0] if codes else ""))
    if left_out["blank_or_unreadable_units_or_revenue"] or left_out["no_sku"]:
        print("NOTE: left out: %d rows with a blank or unreadable units or revenue, %d without a SKU."
              % (left_out["blank_or_unreadable_units_or_revenue"], left_out["no_sku"]))
    if unreadable or ambiguous:
        parts = (["%s: %d unreadable" % kv for kv in sorted(unreadable.items())]
                 + ["%s: %d ambiguous (such as 1,234; pass --number-format)" % kv
                    for kv in sorted(ambiguous.items())])
        print("NOTE: cells that could not be read were treated as missing: %s." % "; ".join(parts))
    if basis == "net" and revenue_key == "net":
        print("NOTE: revenue is the net sales column, already net of discounts and returns; "
              "they were not subtracted again.")
    elif basis == "net":
        print("NOTE: --revenue-basis net: discounts and returns were not subtracted again.")
    elif basis_guessed:
        print("NOTE: the revenue column '%s' is read as BEFORE discounts and returns, which are "
              "subtracted. If it is already net, pass --revenue-basis net." % colmap["gross"])
    if zero_lines:
        print("NOTE: --assume-zero says these lines are nil, so a missing value counts as 0: %s."
              % ", ".join(sorted(zero_lines)))
    if fee_missing:
        print("MISSING FEE INPUTS (not assumed to be 0; CM2 percentage withheld): %s. Pass the "
              "rate, or 0 if there is none." % ", ".join(fee_missing))
    if any(r["derived_figures_withheld"] for r in out):
        print("NOTE: margin % and breakeven ROAS are withheld wherever a cost line was missing "
              "(see the last column). A percentage over an incomplete stack is not a margin; "
              "CM2 shown with * leaves those lines out.")
    if negative_outflows:
        print("NOTE: discount/return values were negative in the export; "
              "magnitudes used so they subtract rather than add.")
    if absent:
        print("COLUMNS ABSENT FROM THE EXPORT (excluded from the stack, findings are assumptions): %s"
              % ", ".join(absent))
    print("negative before ad spend: %d   negative only after ad spend: %d"
          % (summary["negative_before_ad_spend"], summary["negative_only_after_ad_spend"]))
    print()
    print("%-22s %8s %12s %11s %8s %12s  %s"
          % ("sku", "units", "net_revenue", "cm2", "cm2_%", "breakeven", "missing"))
    for r in out[:40]:
        print("%-22s %8.0f %12.2f %11s %8s %12s  %s"
              % (r["sku"], r["units"], r["net_revenue"],
                 "%.2f%s" % (r["cm2"], "" if r["cm2_complete"] else "*"),
                 "-" if r["cm2_pct"] is None else "%.1f" % r["cm2_pct"],
                 "-" if r["breakeven_roas"] is None else "%.2f" % r["breakeven_roas"],
                 ",".join(r["missing_cost_lines"]) or "-"))
    if len(out) > 40:
        print("... %d more rows, use --json for the full set" % (len(out) - 40))
    return 0


if __name__ == "__main__":
    sys.exit(main())
