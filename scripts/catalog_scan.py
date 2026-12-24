#!/usr/bin/env python3
"""Score a whole product catalog for content gaps.

Used by: catalog-content-audit-ecommerce

Why this exists: this is the one skill in the pack that breaks at scale. A model
handed an 800-row catalog export reads the rows it happens to attend to and then
reports that as catalog coverage. The percentages come out confident and wrong.
Counting is mechanical, so it belongs in a script; the judgement about what to
fix first stays in the skill.

Input: one CSV with a row per product (or per variant, with a handle column).

  handle, product id or sku      required, identifies the product
  title                          required
  description                    optional but this is the point; without the column the
                                 thin, empty and duplicate counts are not measured
  category or product type       optional, gaps cluster by category
  images or image count          optional; a count, or image URLs (Shopify "Image Src")
  revenue, sessions              optional; revenue weights the work queue, sessions
                                 break ties. One currency per file.
  gtin, brand, mpn, size, colour, material   optional, checked if present

Product key. A handle (or product id) groups rows into one product. A Shopify-style
export with one row per variant and per extra image is collapsed to one record per
handle before anything is counted: the first non-empty value of each field, the
longest description, the number of DISTINCT image URLs (or the highest image count),
and revenue and sessions summed across the rows. With only a SKU column there is
nothing that links variants to a product, so a row with a SKU but no title is
counted and left out, not read as a product with an empty description.
Attributes are checked per product: present if any row of the product has a value.

A blank revenue or sessions cell is "unknown", not zero; a cell that cannot be read
(or an amount such as 1,234 that may be a thousand or a decimal and the file does not
say, see --number-format) is counted and left out.

Duplicate detection is exact-match on a normalised description of at least
--dup-min-words words, which is what catches supplier copy pasted across every
reseller. Identical one-line descriptions are thin, not copied. Near-duplicate
detection is deliberately not attempted here: a wrong fuzzy match is worse than none.

usage:
  python3 scripts/catalog_scan.py catalog.csv
  python3 scripts/catalog_scan.py catalog.csv --thin-words 40 --json

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import hashlib
import json
import re
import sys

KEY_ALIASES = ["handle", "product handle", "product id", "id", "sku", "variant sku"]
GROUPING_KEYS = {"handle", "product handle", "product id", "id"}
ALIASES = {
    "title": ["title", "name", "product title", "product name"],
    "description": ["description", "body html", "body (html)", "product description", "content"],
    "category": ["category", "product type", "type", "product category", "collection"],
    "images": ["images", "image count", "image src", "images count", "number of images"],
    "revenue": ["revenue", "net sales", "total sales", "sales"],
    "sessions": ["sessions", "visits", "pageviews", "views"],
}
ATTRIBUTES = ["gtin", "barcode", "brand", "mpn", "size", "colour", "color", "material", "age group", "condition"]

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

def strip_html(s):
    return re.sub(r"<[^>]+>", " ", str(s or ""))


def words(s):
    return len([w for w in re.split(r"\s+", strip_html(s).strip()) if w])


def image_refs(cell):
    """(count, urls): a plain number is a count; anything else is a list of image
    references split on whitespace, commas, semicolons or pipes."""
    s = str(cell or "").strip()
    if not s:
        return None, set()
    if re.fullmatch(r"\d+(\.0+)?", s):
        return int(float(s)), set()
    return None, {u for u in re.split(r"[\s,;|]+", s) if u}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--thin-words", type=int, default=40,
                    help="descriptions under this word count count as thin (default 40)")
    ap.add_argument("--min-images", type=int, default=3)
    ap.add_argument("--dup-min-words", type=int, default=10,
                    help="shorter descriptions are never reported as duplicate copy (default 10)")
    ap.add_argument("--number-format", choices=("us", "eu"), default=None,
                    help="us = 1,234.56 and eu = 1.234,56; settles a lone 1,234 when the file does not")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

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
    key_name = next((a for a in KEY_ALIASES if a in header), None)
    attr_cols = {a: header[a] for a in ATTRIBUTES if a in header}

    if key_name is None or "title" not in cm:
        print("missing required columns: handle/product id/sku and title", file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
        return 2
    key_col = header[key_name]
    grouped = key_name in GROUPING_KEYS

    rows = [r for r in rows if not is_total_row(r, key_col)]

    codes = currency_codes(rows, header)
    if len(codes) > 1:
        print("the file mixes currencies (%s); revenue cannot be added across them. "
              "Split it per currency and run each part." % ", ".join(codes), file=sys.stderr)
        return 2
    amount_cols = [cm[k] for k in ("revenue", "sessions") if cm.get(k)]
    fmt = args.number_format or infer_number_format(r.get(c) for r in rows for c in amount_cols)
    if fmt == "conflict":
        print("the file mixes 1,234.56 and 1.234,56 styles; pass --number-format us or eu "
              "after checking the export", file=sys.stderr)
        return 2

    # Shopify's native product export writes one row per VARIANT and per extra
    # image, with title and description populated only on the first row of each
    # handle. Treating those continuation rows as products would report a
    # catalog several times its real size and count every continuation row as an
    # empty description. Collapse to one record per handle first.
    merged = {}
    order = []
    no_key = no_title_rows = unreadable = ambiguous = 0
    for raw in rows:
        key = str(raw.get(key_col) or "").strip()
        if not key:
            no_key += 1
            continue
        if not grouped and not str(raw.get(cm["title"]) or "").strip():
            no_title_rows += 1
            continue
        rec = merged.get(key)
        if rec is None:
            rec = {"fields": {}, "urls": set(), "img_num": 0, "revenue": None, "sessions": None,
                   "rows": 0, "revenue_rows": 0}
            merged[key] = rec
            order.append(key)
        rec["rows"] += 1
        for col, val in raw.items():
            sval = str(val or "").strip()
            if not col or not sval:
                continue
            existing = str(rec["fields"].get(col) or "").strip()
            if not existing:
                rec["fields"][col] = val
            elif cm.get("description") and col == cm["description"] and len(sval) > len(existing):
                rec["fields"][col] = val
        if cm.get("images"):
            count, urls = image_refs(raw.get(cm["images"]))
            rec["urls"] |= urls
            rec["img_num"] = max(rec["img_num"], count or 0)
        for name in ("revenue", "sessions"):
            if cm.get(name):
                value, status = parse_number(raw.get(cm[name]), fmt)
                if status == "ok":
                    rec[name] = (rec[name] or 0.0) + value
                    if name == "revenue":
                        rec["revenue_rows"] += 1
                elif status == "ambiguous":
                    ambiguous += 1
                elif status == "unreadable":
                    unreadable += 1
    collapsed = sum(r["rows"] - 1 for r in merged.values())
    summed_revenue = sum(1 for r in merged.values() if r["revenue_rows"] > 1)

    if not merged:
        print("no usable product rows (%d without a %s, %d without a title)"
              % (no_key, key_name, no_title_rows), file=sys.stderr)
        return 2

    has_desc = bool(cm.get("description"))
    products = []
    desc_hashes = {}
    for key in order:
        rec = merged[key]
        row = rec["fields"]
        desc = row.get(cm["description"], "") if has_desc else ""
        wc = words(desc)
        flat = norm(strip_html(desc))
        dhash = hashlib.sha1(flat.encode("utf-8")).hexdigest() if flat and wc >= args.dup_min_words else None
        if dhash:
            desc_hashes.setdefault(dhash, []).append(key)

        images = max(rec["img_num"], len(rec["urls"])) if cm.get("images") else None
        missing_attrs = [a for a, col in attr_cols.items() if not str(row.get(col) or "").strip()]
        category = (str(row.get(cm["category"]) or "").strip() or "(uncategorised)") if cm.get("category") else "(uncategorised)"

        products.append({
            "sku": key,
            "title": str(row.get(cm["title"]) or "").strip(),
            "category": category,
            "words": wc if has_desc else None,
            "thin": (wc < args.thin_words) if has_desc else None,
            "empty": (wc == 0) if has_desc else None,
            "images": images,
            "image_gap": (images < args.min_images) if images is not None else None,
            "missing_attributes": missing_attrs,
            "revenue": None if rec["revenue"] is None else round(rec["revenue"], 2),
            "sessions": None if rec["sessions"] is None else round(rec["sessions"], 2),
            "desc_hash": dhash,
        })

    dupes = {h: keys for h, keys in desc_hashes.items() if len(keys) > 1}
    duped_skus = {s for keys in dupes.values() for s in keys}
    title_of = {p["sku"]: p["title"] for p in products}

    by_cat = {}
    for p in products:
        c = by_cat.setdefault(p["category"], {
            "products": 0, "thin": 0, "empty": 0, "image_gap": 0,
            "missing_attr_products": 0, "duplicate": 0, "revenue": 0.0})
        c["products"] += 1
        c["thin"] += 1 if p["thin"] else 0
        c["empty"] += 1 if p["empty"] else 0
        c["image_gap"] += 1 if p["image_gap"] else 0
        c["missing_attr_products"] += 1 if p["missing_attributes"] else 0
        c["duplicate"] += 1 if p["sku"] in duped_skus else 0
        c["revenue"] += p["revenue"] or 0.0

    attr_gap_counts = {}
    for attr in attr_cols:
        attr_gap_counts[attr] = sum(1 for p in products if attr in p["missing_attributes"])

    def defect_score(p):
        return ((1 if p["empty"] else 0) * 3 + (1 if p["thin"] else 0) * 2
                + (1 if p["sku"] in duped_skus else 0) * 2
                + (1 if p["image_gap"] else 0) + len(p["missing_attributes"]))

    queue = sorted((p for p in products if defect_score(p) > 0),
                   key=lambda p: (-(p["revenue"] or 0.0), -(p["sessions"] or 0.0), -defect_score(p)))

    revenue_unknown = sum(1 for p in products if p["revenue"] is None) if cm.get("revenue") else 0
    summary = {
        "products": len(products),
        "attributes_checked": sorted(attr_cols.keys()) or ["none present in export"],
        "description_column_present": has_desc,
        "thin_descriptions": sum(1 for p in products if p["thin"]) if has_desc else None,
        "empty_descriptions": sum(1 for p in products if p["empty"]) if has_desc else None,
        "duplicate_description_products": len(duped_skus) if has_desc else None,
        "duplicate_description_clusters": len(dupes) if has_desc else None,
        "products_missing_attributes": sum(1 for p in products if p["missing_attributes"]),
        "attribute_gap_counts": attr_gap_counts,
        "revenue_column_present": bool(cm.get("revenue")),
        "products_revenue_unknown": revenue_unknown,
        "variant_rows_collapsed": collapsed,
        "rows_without_key": no_key,
        "rows_without_title_left_out": no_title_rows,
        "revenue_cells_unreadable": unreadable,
        "revenue_cells_ambiguous": ambiguous,
        "currency": codes[0] if codes else None,
        "number_format": fmt,
    }

    if args.json:
        print(json.dumps({
            "summary": summary,
            "by_category": by_cat,
            "work_queue_top50": queue[:50],
            "duplicate_clusters": [{"skus": s, "titles": [title_of[k] for k in s]}
                                   for s in list(dupes.values())[:50]],
        }, indent=2))
        return 0

    if has_desc:
        print("products: %d   thin: %d   empty: %d   duplicate copy: %d products in %d clusters"
              % (summary["products"], summary["thin_descriptions"], summary["empty_descriptions"],
                 summary["duplicate_description_products"], summary["duplicate_description_clusters"]))
    else:
        print("products: %d   (no description column: thin, empty and duplicate copy not measured)"
              % summary["products"])
    if collapsed:
        print("NOTE: %d continuation rows (extra variants/images sharing a handle) "
              "collapsed into their parent product." % collapsed)
    if no_key:
        print("NOTE: %d rows have no %s and were left out." % (no_key, key_name))
    if no_title_rows:
        print("NOTE: %d rows have a %s but no title and nothing (no handle column) links them to "
              "a product; left out. They are usually variant rows. Add a handle column to group them."
              % (no_title_rows, key_name))
    if unreadable or ambiguous:
        print("NOTE: %d revenue/sessions cells could not be read and %d (such as 1,234) could be a "
              "thousand or a decimal; none were counted. Pass --number-format us or eu to settle "
              "the second kind." % (unreadable, ambiguous))
    if summed_revenue:
        print("NOTE: revenue and sessions were SUMMED across the rows of %d products. If your file "
              "repeats one product-level figure on every row, they are overstated." % summed_revenue)
    print("attributes checked: %s" % ", ".join(summary["attributes_checked"]))
    if attr_gap_counts:
        print("attribute gaps: %s"
              % ", ".join("%s=%d" % (a, n) for a, n in sorted(attr_gap_counts.items(), key=lambda x: -x[1]) if n))
    if not summary["revenue_column_present"]:
        print("NOTE: no revenue column, so the work queue is not commercially weighted.")
    elif revenue_unknown:
        print("NOTE: %d products have no readable revenue; they sort after the others." % revenue_unknown)
    print()
    print("%-28s %9s %7s %7s %7s %10s %12s"
          % ("category", "products", "thin", "empty", "dupes", "img_gap", "revenue"))
    for cat, c in sorted(by_cat.items(), key=lambda kv: -kv[1]["revenue"]):
        print("%-28s %9d %7d %7d %7d %10d %12.2f"
              % (cat[:28], c["products"], c["thin"], c["empty"], c["duplicate"],
                 c["image_gap"], c["revenue"]))
    print()
    print("top of the work queue (revenue first):")
    for p in queue[:15]:
        flags = []
        if p["empty"]:
            flags.append("empty")
        elif p["thin"]:
            flags.append("thin(%dw)" % p["words"])
        if p["sku"] in duped_skus:
            flags.append("duplicate")
        if p["image_gap"]:
            flags.append("images=%d" % p["images"])
        if p["missing_attributes"]:
            flags.append("missing:" + ",".join(p["missing_attributes"][:3]))
        print("  %-22s %10s  %s" % (p["sku"][:22],
                                    "-" if p["revenue"] is None else "%.2f" % p["revenue"],
                                    " ".join(flags)))
    if len(queue) > 15:
        print("  ... %d more, use --json for the full queue" % (len(queue) - 15))
    return 0


if __name__ == "__main__":
    sys.exit(main())
