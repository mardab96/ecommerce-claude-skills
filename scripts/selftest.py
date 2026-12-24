#!/usr/bin/env python3
"""Regression tests for the seven analysis scripts.

    python3 scripts/selftest.py

Every case below is a bug that actually shipped and was caught by someone
running the scripts against a fixture rather than reading them: a blank turned
into zero, a European decimal misread, an ambiguous date guessed, a row count
standing in for an order count. They are here so the same bug cannot come back
quietly. If you change a script, run this first.

The pack's whole claim is that these scripts do not produce confidently wrong
numbers. That claim is only worth what this file checks.

exit 0 = all guarantees hold, 1 = a guarantee broke.
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
FAILURES = []


def write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(rows)


def run(script, *args):
    proc = subprocess.run([sys.executable, os.path.join(HERE, script)] + list(args),
                          capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def run_json(script, *args):
    rc, out, err = run(script, *(args + ("--json",)))
    if rc != 0:
        return rc, None, err
    return rc, json.loads(out), err


def run_text(script, *args):
    rc, out, err = run(script, *args)
    return rc, out + err


def check(name, condition, detail=""):
    if condition:
        print("  pass  %s" % name)
    else:
        print("  FAIL  %s %s" % (name, detail))
        FAILURES.append(name)


MARGIN_FEES = ["--payment-fee-pct", "0", "--payment-fee-fixed", "0", "--platform-fee-pct", "0"]
MARGIN_NIL = ["--assume-zero", "shipping_cost,packaging_cost,ad_spend"]


def margin_by_sku(tmp, name, rows, *flags):
    path = os.path.join(tmp, name)
    write_csv(path, rows)
    rc, data, err = run_json("margin_stack.py", path, *flags)
    return rc, data, err


def test_margin(tmp):
    print("margin_stack.py")
    # A discount written as -100 must subtract exactly like one written as 100.
    rc, data, err = margin_by_sku(tmp, "sign.csv", [
        ["SKU", "Units", "Gross sales", "Discounts", "Cost per item", "Shipping cost", "Packaging cost"],
        ["POS", 100, 1000, 100, 3, 50, 10],
        ["NEG", 100, 1000, -100, 3, 50, 10],
    ], *MARGIN_FEES, "--assume-zero", "ad_spend")
    if rc != 0:
        return check("negative discounts subtract", False, err)
    by = {r["sku"]: r for r in data["skus"]}
    check("negative discounts subtract, they do not add back",
          by["POS"]["cm2"] == by["NEG"]["cm2"] == 540.0,
          "POS=%s NEG=%s" % (by["POS"]["cm2"], by["NEG"]["cm2"]))

    # A "net sales" column is already net: discounts and returns are not taken twice.
    rc, data, _ = margin_by_sku(tmp, "net.csv", [
        ["SKU", "Units", "Gross sales", "Discounts", "Returns", "Net sales", "Cost per item"],
        ["A", 10, 1000, 100, 50, 850, 30],
    ], *MARGIN_FEES, *MARGIN_NIL)
    check("a net sales column is not reduced by discounts and returns again",
          data["skus"][0]["net_revenue"] == 850.0 and data["skus"][0]["cm2"] == 550.0,
          data["skus"][0])

    # A generic revenue column is read as gross, and the run says it guessed.
    rc, data, _ = margin_by_sku(tmp, "generic.csv", [
        ["SKU", "Units", "Revenue", "Discounts", "Cost per item"], ["A", 10, 1000, 100, 30]],
        *MARGIN_FEES, *MARGIN_NIL)
    check("a generic revenue column is read as gross and flagged",
          data["skus"][0]["net_revenue"] == 900.0 and data["summary"]["revenue_basis_guessed"],
          data["summary"])
    rc, data, _ = margin_by_sku(tmp, "generic_net.csv", [
        ["SKU", "Units", "Revenue", "Discounts", "Cost per item"], ["A", 10, 1000, 100, 30]],
        *MARGIN_FEES, *MARGIN_NIL, "--revenue-basis", "net")
    check("--revenue-basis net stops discounts being subtracted again",
          data["skus"][0]["net_revenue"] == 1000.0, data["skus"][0])

    # A stack with no COGS column must not print a margin percentage.
    rc, data, err = margin_by_sku(tmp, "nocogs.csv", [["SKU", "Units", "Net sales"], ["A", 10, 500]],
                                  *MARGIN_FEES, *MARGIN_NIL)
    row = data["skus"][0]
    check("no margin percentage is derived when COGS is absent",
          row["cm2_pct"] is None and row["breakeven_roas"] is None,
          "cm2_pct=%s breakeven=%s" % (row["cm2_pct"], row["breakeven_roas"]))

    # Missing shipping or packaging withholds the percentage too, until the owner says nil.
    rows = [["SKU", "Units", "Net sales", "Cost per item"], ["A", 10, 500, 5]]
    rc, data, _ = margin_by_sku(tmp, "noship.csv", rows, *MARGIN_FEES)
    row = data["skus"][0]
    check("missing shipping and packaging withhold the margin percentage",
          row["cm2_pct"] is None and not row["cm2_complete"]
          and "shipping_cost" in row["missing_cost_lines"] and data["summary"]["skus_with_complete_cm2_stack"] == 0,
          row)
    rc, data, _ = margin_by_sku(tmp, "noship_zero.csv", rows, *MARGIN_FEES, *MARGIN_NIL)
    check("--assume-zero is how the owner says a line is nil",
          data["skus"][0]["cm2_pct"] == 90.0, data["skus"][0])

    # Fees that were not passed are missing, not 0%.
    rc, data, _ = margin_by_sku(tmp, "nofee.csv", rows, *MARGIN_NIL)
    row = data["skus"][0]
    check("fees that were not passed are flagged, not read as zero",
          row["cm2_pct"] is None and "payment_fee" in row["missing_cost_lines"]
          and "platform_fee" in row["missing_cost_lines"]
          and "platform_fee_pct" in data["summary"]["fee_flags_missing"], row)

    # A fixed per-order fee must not be charged once per unit.
    rc, with_orders, _ = margin_by_sku(tmp, "fee.csv", [
        ["SKU", "Units", "Orders", "Net sales", "Cost per item"], ["A", 300, 100, 3000, 5]],
        "--payment-fee-pct", "0", "--payment-fee-fixed", "0.30", "--platform-fee-pct", "0", *MARGIN_NIL)
    check("a fixed fee uses the orders column when it exists",
          with_orders["skus"][0]["cm2"] == 1470.0, with_orders["skus"][0]["cm2"])
    rc, without, _ = margin_by_sku(tmp, "fee_nounits.csv", [
        ["SKU", "Units", "Net sales", "Cost per item"], ["A", 300, 3000, 5]],
        "--payment-fee-pct", "0", "--payment-fee-fixed", "0.30", "--platform-fee-pct", "0", *MARGIN_NIL)
    check("a fixed fee with no orders column and no --units-per-order is missing, not per unit",
          without["skus"][0]["cm2_pct"] is None
          and "payment_fee" in without["skus"][0]["missing_cost_lines"], without["skus"][0])
    rc, conv, _ = margin_by_sku(tmp, "fee_conv.csv", [
        ["SKU", "Units", "Net sales", "Cost per item"], ["A", 300, 3000, 5]],
        "--payment-fee-pct", "0", "--payment-fee-fixed", "0.30", "--platform-fee-pct", "0",
        "--units-per-order", "3", *MARGIN_NIL)
    check("--units-per-order converts units to orders for the fixed fee",
          conv["skus"][0]["cm2"] == 1470.0, conv["skus"][0]["cm2"])

    # A blank units or revenue cell is not zero: the row is counted and left out.
    rc, data, _ = margin_by_sku(tmp, "blank.csv", [
        ["SKU", "Units", "Revenue", "Cost per item"], ["A", "", 1000, 30], ["B", 10, 1000, 30]],
        *MARGIN_FEES, *MARGIN_NIL)
    check("a row with blank units is counted and left out, not read as zero units",
          [r["sku"] for r in data["skus"]] == ["B"]
          and data["summary"]["rows_left_out"]["blank_or_unreadable_units_or_revenue"] == 1, data["summary"])

    # European decimals.
    rc, data, _ = margin_by_sku(tmp, "eu.csv", [
        ["SKU", "Units", "Revenue", "Cost per item"], ["A", 10, "1.234,50", "3,50"]],
        *MARGIN_FEES, *MARGIN_NIL)
    check("1.234,50 and 3,50 are read as 1234.5 and 3.5",
          data["skus"][0]["net_revenue"] == 1234.5 and data["skus"][0]["cm2"] == 1199.5, data["skus"][0])

    rc, _, err = run("margin_stack.py", os.path.join(tmp, "does-not-exist.csv"))
    check("a missing file exits 2", rc == 2, "rc=%d" % rc)


def test_cohort(tmp):
    print("cohort_read.py")
    # One brand-new customer must not blank out a segment full of mature ones.
    path = os.path.join(tmp, "orders.csv")
    today = date(2026, 7, 27)
    rows = [["Customer", "Order date", "Total", "Source"]]
    for i in range(200):
        first = today - timedelta(days=400)
        rows.append(["m%03d" % i, first.isoformat(), 100, "meta"])
        rows.append(["m%03d" % i, (first + timedelta(days=60)).isoformat(), 80, "meta"])
    rows.append(["newbie", (today - timedelta(days=1)).isoformat(), 50, "meta"])
    write_csv(path, rows)
    rc, data, err = run_json("cohort_read.py", path, "--by", "source", "--rows-are-orders")
    if rc != 0:
        return check("segment maturity is per customer", False, err)
    meta = [g for g in data["groups"] if g["group"] == "meta"][0]
    check("one new customer does not blank a mature segment",
          meta["d365"] is not None, "d365=%s" % meta["d365"])
    check("the mature count is reported next to the horizon",
          meta["d365_mature"] == 200, "mature=%s" % meta["d365_mature"])

    # A horizon nobody has reached must be absent, not zero.
    path = os.path.join(tmp, "young.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a", (today - timedelta(days=10)).isoformat(), 50]])
    rc, data, _ = run_json("cohort_read.py", path, "--rows-are-orders")
    check("an unreached horizon is null, never zero",
          data["groups"][0]["d365"] is None, data["groups"][0]["d365"])

    # Line items of one order are one order, not three repeat purchases.
    path = os.path.join(tmp, "lines.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#1", "a@x.com", "2026-01-05", 100],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#2", "b@x.com", "2026-02-01", 50]])
    rc, data, _ = run_json("cohort_read.py", path)
    s = data["summary"]
    check("rows sharing an order id are one order, not repeat purchases",
          s["orders_parsed"] == 2 and s["repeat_customers"] == 0
          and s["median_days_to_second_order"] is None and s["rows_merged_into_orders"] == 2, s)
    # Two real orders by one customer on one day, no order id: never merged, never guessed.
    path = os.path.join(tmp, "lines_noid.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a@x.com", "2026-01-05", 100], ["a@x.com", "2026-01-05", 60],
                     ["b@x.com", "2026-02-01", 50]])
    rc, out = run_text("cohort_read.py", path)
    check("no order id column: two same-day orders are not merged, the run needs data",
          rc == 2 and "needs_data" in out and "never infers" in out, out)
    rc, data, _ = run_json("cohort_read.py", path, "--rows-are-orders")
    check("a declared one-row-per-order file counts both same-day orders",
          data["summary"]["orders_parsed"] == 3 and data["summary"]["repeat_customers"] == 1
          and data["summary"]["order_grain"].startswith("row is one order"), data["summary"])
    path = os.path.join(tmp, "blank_id.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["", "a@x.com", "2026-01-05", 60]])
    rc, out = run_text("cohort_read.py", path)
    check("a usable row with a blank order id stops instead of being merged",
          rc == 2 and "needs_data" in out and "no order id" in out, out)
    path = os.path.join(tmp, "two_ids_same_day.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#2", "a@x.com", "2026-01-05", 60]])
    rc, data, _ = run_json("cohort_read.py", path)
    check("two order ids on one day are two orders and a repeat customer",
          data["summary"]["orders_parsed"] == 2 and data["summary"]["repeat_customers"] == 1,
          data["summary"])
    path = os.path.join(tmp, "id_two_customers.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#1", "b@x.com", "2026-01-05", 100]])
    rc, out = run_text("cohort_read.py", path)
    check("one order id on two customers is not a stable key and stops",
          rc == 2 and "needs_data" in out, out)
    path = os.path.join(tmp, "rows_are_orders_dupid.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#1", "a@x.com", "2026-01-05", 100]])
    rc, out = run_text("cohort_read.py", path, "--rows-are-orders")
    check("--rows-are-orders with a repeated order id stops", rc == 2 and "#1" in out, out)

    # Value grain: an order total repeated on every line is counted once.
    path = os.path.join(tmp, "grain_total.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#1", "a@x.com", "2026-01-05", 100],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#2", "b@x.com", "2026-01-06", 50]])
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31")
    g = data["groups"][0]
    check("an order total repeated on three lines is counted once, not tripled",
          g["d30"] == 75.0 and data["summary"]["value_grain"].startswith("order total"), g)
    path = os.path.join(tmp, "grain_shopify.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 100], ["#1", "a@x.com", "2026-01-05", ""],
                     ["#2", "b@x.com", "2026-01-06", 50]])
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31")
    check("a total written on the first line only is counted once and nothing is unknown",
          data["groups"][0]["d30"] == 75.0 and data["summary"]["orders_value_unknown"] == 0, data)
    path = os.path.join(tmp, "grain_lines.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", 60], ["#1", "a@x.com", "2026-01-05", 40],
                     ["#2", "b@x.com", "2026-01-06", 50]])
    rc, out = run_text("cohort_read.py", path)
    check("different values under one order id stop unless line revenue is declared",
          rc == 2 and "--value-grain line-revenue" in out, out)
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31",
                           "--value-grain", "line-revenue")
    check("declared line revenue is summed per order",
          data["groups"][0]["d30"] == 75.0 and data["summary"]["orders_parsed"] == 2, data)

    # Unknown money keeps the purchase, the cohort and the repeat rate.
    path = os.path.join(tmp, "unknown_money.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", ""], ["#2", "a@x.com", "2026-02-01", 40],
                     ["#3", "b@x.com", "2026-01-06", 30], ["#4", "b@x.com", "2026-06-01", 20]])
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31")
    g = data["groups"][0]
    check("a blank value keeps the order, its cohort and the repeat rate",
          data["summary"]["orders_parsed"] == 4 and g["customers"] == 2
          and g["repeat_rate_pct"] == 100.0 and data["summary"]["orders_value_unknown"] == 1
          and data["summary"]["median_days_to_second_order"] == 86.5, data)
    check("the unknown-value customer is out of the average and both counts are shown",
          g["d30_mature"] == 2 and g["d30_value_known"] == 1 and g["d30"] == 30.0, g)
    rc, out = run_text("cohort_read.py", path, "--as-of", "2026-12-31")
    check("the text report says the value is partial", "PARTIAL VALUE" in out and "1 of 2" in out, out)
    path = os.path.join(tmp, "unknown_all.csv")
    write_csv(path, [["Name", "Customer", "Order date", "Total"],
                     ["#1", "a@x.com", "2026-01-05", ""], ["#2", "a@x.com", "2026-02-01", ""]])
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31")
    check("when no value is known the cell is null, never zero, and repeat still counts",
          rc == 0 and data["groups"][0]["d30"] is None and data["groups"][0]["d30_mature"] == 1
          and data["groups"][0]["repeat_rate_pct"] == 100.0, data)

    # Refunds are not orders and not silently netted.
    path = os.path.join(tmp, "refund.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a@x.com", "2026-01-05", 100], ["a@x.com", "2026-01-20", -100],
                     ["b@x.com", "2026-06-01", 50]])
    rc, data, _ = run_json("cohort_read.py", path, "--rows-are-orders")
    jan = [g for g in data["groups"] if g["group"] == "2026-01"][0]
    check("a refund row is not an order and is reported",
          data["summary"]["orders_parsed"] == 2 and data["summary"]["refund_rows"] == 1
          and data["summary"]["refund_value"] == -100.0 and jan["d30"] == 100.0, data["summary"])
    rc, data, _ = run_json("cohort_read.py", path, "--net-refunds", "--rows-are-orders")
    jan = [g for g in data["groups"] if g["group"] == "2026-01"][0]
    check("--net-refunds subtracts the refund on its own date", jan["d30"] == 0.0, jan)

    # Slash dates: the file can settle the order, a mixed file stops, a lone ambiguous one is counted.
    path = os.path.join(tmp, "dates_mdy.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a", "03/04/2026", 100], ["b", "04/13/2026", 100]])
    rc, data, _ = run_json("cohort_read.py", path, "--rows-are-orders")
    check("a file that shows month-first once is read month-first throughout",
          data["summary"]["date_order"] == "mdy"
          and sorted(g["group"] for g in data["groups"]) == ["2026-03", "2026-04"], data)
    path = os.path.join(tmp, "dates_mixed.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a", "13/04/2026", 100], ["b", "04/13/2026", 100]])
    rc, out = run_text("cohort_read.py", path, "--rows-are-orders")
    check("a file that mixes day-first and month-first stops", rc == 2 and "--date-order" in out, out)
    path = os.path.join(tmp, "dates_amb.csv")
    write_csv(path, [["Customer", "Order date", "Total"], ["a", "03/04/2026", 100]])
    rc, out = run_text("cohort_read.py", path, "--rows-are-orders")
    check("an ambiguous slash date is not guessed", rc == 2 and "--date-order" in out, out)
    rc, data, _ = run_json("cohort_read.py", path, "--date-order", "dmy", "--rows-are-orders")
    check("--date-order settles it", data["groups"][0]["group"] == "2026-04", data)

    # Amounts: European decimals read right, a blank value is counted not zeroed.
    path = os.path.join(tmp, "eu.csv")
    write_csv(path, [["Customer", "Order date", "Total"],
                     ["a", "2026-01-05", "1.234,56"], ["b", "2026-01-06", ""],
                     ["c", "2026-06-01", "10,00"]])
    rc, data, _ = run_json("cohort_read.py", path, "--rows-are-orders")
    g = [x for x in data["groups"] if x["group"] == "2026-01"][0]
    check("1.234,56 is read as 1234.56 and a blank value is unknown, not zero, and the buyer still counts",
          g["customers"] == 2 and g["d30"] == 1234.56 and g["d30_value_known"] == 1
          and data["summary"]["orders_value_unknown"] == 1 and data["summary"]["rows_skipped"] == 0, data)

    # --as-of anchors maturity to the export date instead of the newest order.
    path = os.path.join(tmp, "asof.csv")
    write_csv(path, [["Customer", "Order date", "Total"], ["a", "2026-01-05", 100]])
    rc, data, _ = run_json("cohort_read.py", path, "--as-of", "2026-12-31", "--rows-are-orders")
    check("--as-of makes a stale file's cohort mature on the export date",
          data["groups"][0]["d365"] is None and data["groups"][0]["d180"] == 100.0
          and data["summary"]["as_of_source"] == "--as-of", data)

    path = os.path.join(tmp, "currency.csv")
    write_csv(path, [["Customer", "Order date", "Total", "Currency"],
                     ["a", "2026-01-05", 100, "EUR"], ["b", "2026-01-05", 100, "USD"]])
    rc, out = run_text("cohort_read.py", path, "--rows-are-orders")
    check("a file that mixes currencies stops", rc == 2 and "currenc" in out, out)


def test_catalog(tmp):
    print("catalog_scan.py")
    # Shopify writes one row per variant. Products must not be counted per row,
    # and the image count must be the product's, not the first row's.
    path = os.path.join(tmp, "catalog.csv")
    rows = [["Handle", "Title", "Body (HTML)", "Product type", "Image count", "Revenue"]]
    for i in range(30):
        rows.append(["p%02d" % i, "Product %d" % i,
                     "<p>" + ("Real sentence number %d. " % i) * 20 + "</p>", "Tees", 1, 500])
        rows.append(["p%02d" % i, "", "", "", 8, ""])
        rows.append(["p%02d" % i, "", "", "", 4, ""])
    write_csv(path, rows)
    rc, data, err = run_json("catalog_scan.py", path)
    if rc != 0:
        return check("variant rows collapse", False, err)
    s = data["summary"]
    check("variant rows collapse into one product each",
          s["products"] == 30, "products=%d" % s["products"])
    check("continuation rows are not counted as empty descriptions",
          s["empty_descriptions"] == 0, "empty=%d" % s["empty_descriptions"])
    check("the highest image count across variants wins",
          s.get("variant_rows_collapsed") == 60
          and not any(p["image_gap"] for p in data["work_queue_top50"]),
          "collapsed=%s" % s.get("variant_rows_collapsed"))
    check("revenue on the first row is the product's revenue, blank rows add nothing",
          data["by_category"]["Tees"]["revenue"] == 15000.0, data["by_category"])

    # Shopify "Image Src": one URL per row. The product's images are the DISTINCT URLs.
    path = os.path.join(tmp, "imgsrc.csv")
    long_copy = "word " * 50
    write_csv(path, [["Handle", "Title", "Body (HTML)", "Image Src"],
                     ["mug", "Mug", long_copy + "mug", "https://x/1.jpg"],
                     ["mug", "", "", "https://x/2.jpg"], ["mug", "", "", "https://x/3.jpg"],
                     ["mug", "", "", "https://x/4.jpg"],
                     ["pan", "Pan", long_copy + "pan", "https://x/p1.jpg"]])
    rc, data, _ = run_json("catalog_scan.py", path)
    imgs = {p["sku"]: p for p in data["work_queue_top50"]}
    check("distinct image URLs are counted per product: four is not a gap, one is",
          "mug" not in imgs and imgs["pan"]["images"] == 1 and imgs["pan"]["image_gap"], imgs)

    # With only a SKU column nothing links variants to a product: not empty products.
    path = os.path.join(tmp, "skuvar.csv")
    write_csv(path, [["sku", "title", "description"],
                     ["A-S", "Mug", long_copy], ["A-M", "", ""], ["A-L", "", ""]])
    rc, data, _ = run_json("catalog_scan.py", path)
    check("title-less SKU rows are left out and counted, not read as empty-description products",
          data["summary"]["products"] == 1 and data["summary"]["empty_descriptions"] == 0
          and data["summary"]["rows_without_title_left_out"] == 2, data["summary"])

    # A revenue of 1.234,56 is not 1.23.
    path = os.path.join(tmp, "eu.csv")
    write_csv(path, [["sku", "title", "description", "revenue"],
                     ["A", "Mug", long_copy + "a", "1.234,56"], ["B", "Pan", "short", ""]])
    rc, data, _ = run_json("catalog_scan.py", path)
    by = {p["sku"]: p for p in data["work_queue_top50"]}
    check("1.234,56 revenue is read as 1234.56 and a blank revenue is unknown, not 0",
          data["by_category"]["(uncategorised)"]["revenue"] == 1234.56
          and by["B"]["revenue"] is None and data["summary"]["products_revenue_unknown"] == 1, data)

    # No description column: the description counts are not measured, not 100% empty.
    path = os.path.join(tmp, "nodesc.csv")
    write_csv(path, [["sku", "title"], ["A", "Mug"]])
    rc, data, _ = run_json("catalog_scan.py", path)
    check("without a description column thin and empty are not measured",
          data["summary"]["empty_descriptions"] is None and data["summary"]["thin_descriptions"] is None
          and data["summary"]["description_column_present"] is False, data["summary"])

    # Duplicate copy needs real copy: identical one-liners are thin, not duplicates.
    path = os.path.join(tmp, "dups.csv")
    write_csv(path, [["sku", "title", "description"],
                     ["A", "Mug", "Great product"], ["B", "Pan", "Great product"],
                     ["C", "Cup", long_copy], ["D", "Bowl", long_copy]])
    rc, data, _ = run_json("catalog_scan.py", path)
    check("identical short descriptions are not duplicate copy, identical long ones are",
          data["summary"]["duplicate_description_products"] == 2
          and sorted(data["duplicate_clusters"][0]["skus"]) == ["C", "D"], data["summary"])


def test_promo(tmp):
    print("promo_impact.py")
    # Two gappy windows must both be reported, not just the last one.
    path = os.path.join(tmp, "daily.csv")
    rows = [["Date", "Revenue"]]
    for d in range(1, 8):
        rows.append([date(2026, 11, d).isoformat(), 100])
    for d in range(10, 14):
        rows.append([date(2026, 11, d).isoformat(), 300])
    rows.append([date(2026, 11, 15).isoformat(), 100])
    write_csv(path, rows)
    rc, data, err = run_json("promo_impact.py", path, "--baseline-days", "14",
                             "--promo-start", "2026-11-15", "--promo-end", "2026-11-16",
                             "--recovery-days", "4")
    if rc != 0:
        return check("coverage warnings accumulate", False, err)
    check("every gappy window is reported, not only the last",
          len(data["coverage_warnings"]) >= 2, "warnings=%s" % data["coverage_warnings"])
    check("a half-missing baseline is averaged over the days present, not halved",
          data["baseline"]["revenue_per_day"] == round((7 * 100 + 4 * 300) / 11.0, 2)
          and data["read_withheld"] is True, data["baseline"])

    # A promo whose trough cancels the peak must be measured as a dip.
    path = os.path.join(tmp, "pullforward.csv")
    rows = [["Date", "Revenue"]]
    start = date(2026, 10, 1)
    for i in range(90):
        d = start + timedelta(days=i)
        if date(2026, 11, 1) <= d <= date(2026, 11, 5):
            rev = 5000
        elif date(2026, 11, 6) <= d <= date(2026, 11, 10):
            rev = 100
        else:
            rev = 1000
        rows.append([d.isoformat(), rev])
    write_csv(path, rows)
    rc, data, _ = run_json("promo_impact.py", path,
                           "--promo-start", "2026-11-01", "--promo-end", "2026-11-05")
    check("the dip after a promo is measured and negative",
          data["trough_per_day_vs_baseline"] < 0 and data["read_withheld"] is False,
          "trough=%s" % data["trough_per_day_vs_baseline"])
    check("columns that are not in the file are null, not zero",
          data["baseline"]["orders_per_day"] is None and data["promo"]["ad_spend_per_day"] is None,
          data["baseline"])
    rc, out = run_text("promo_impact.py", path, "--promo-start", "2026-11-01", "--promo-end", "2026-11-05")
    check("the read does not claim a cause", "pull-forward, not growth" not in out, out)

    # No baseline rows: no verdict, not a zero baseline.
    path = os.path.join(tmp, "nobase.csv")
    write_csv(path, [["Date", "Revenue"], ["2026-11-27", 500], ["2026-11-28", 500]])
    rc, out = run_text("promo_impact.py", path, "--promo-start", "2026-11-27", "--promo-end", "2026-11-28")
    check("a file with no baseline days stops instead of reading a zero baseline",
          rc == 2 and "baseline" in out, out)

    # Month-first dates in the file are settled by the file.
    path = os.path.join(tmp, "mdy.csv")
    rows = [["Date", "Revenue"]] + [["11/%02d/2026" % d, 100] for d in range(1, 31)]
    write_csv(path, rows)
    rc, data, _ = run_json("promo_impact.py", path, "--baseline-days", "10",
                           "--promo-start", "2026-11-15", "--promo-end", "2026-11-16")
    check("slash dates the file shows to be month-first are read that way",
          data["date_order"] == "mdy" and data["promo"]["days_with_data"] == 2, data)

    # European decimals in revenue.
    path = os.path.join(tmp, "eu.csv")
    rows = [["Date", "Revenue"]] + [["2026-11-%02d" % d, "1.000,50"] for d in range(1, 11)]
    write_csv(path, rows)
    rc, data, _ = run_json("promo_impact.py", path, "--baseline-days", "5",
                           "--promo-start", "2026-11-06", "--promo-end", "2026-11-07")
    check("1.000,50 is read as 1000.5", data["baseline"]["revenue_per_day"] == 1000.5, data["baseline"])


def test_shipping(tmp):
    print("shipping_recovery.py")
    # Refund rows carry a negative order value and belong to no band. The
    # overall total and the band table must not disagree about them.
    path = os.path.join(tmp, "ship.csv")
    write_csv(path, [
        ["Order value", "Shipping charged", "Shipping cost"],
        [30, 4.95, 6.0],
        [80, 0, 7.0],
        [-30, 0, 0],
    ])
    rc, data, err = run_json("shipping_recovery.py", path)
    if rc != 0:
        return check("negative order values", False, err)
    banded = sum(b["orders"] for b in data["by_band"])
    check("refund rows are excluded from the total, not just from the bands",
          banded == data["overall"]["orders"],
          "banded=%d overall=%d" % (banded, data["overall"]["orders"]))
    check("excluded refund rows are reported",
          data["negative_value_rows_excluded"] == 1,
          data["negative_value_rows_excluded"])

    # A blank shipping_charged is not free shipping.
    path = os.path.join(tmp, "blank.csv")
    write_csv(path, [["Order value", "Shipping charged", "Shipping cost"],
                     [60, 5, 5], [70, "", 8], [80, 0, 6]])
    rc, data, _ = run_json("shipping_recovery.py", path)
    check("a blank shipping_charged is counted and left out, an explicit 0 is kept",
          data["overall"]["orders"] == 2 and data["rows_excluded"]["shipping_charged_blank"] == 1
          and data["overall"]["charged"] == 5.0, data)

    # European decimals and ambiguous thousands.
    path = os.path.join(tmp, "eu.csv")
    write_csv(path, [["Order value", "Shipping charged", "Shipping cost"],
                     ["1.234,50", "4,95", "6,00"], ["80,00", "0", "7,25"]])
    rc, data, _ = run_json("shipping_recovery.py", path)
    check("4,95 is read as 4.95 and 1.234,50 as 1234.5",
          data["overall"]["charged"] == 4.95 and data["overall"]["cost"] == 13.25, data["overall"])
    path = os.path.join(tmp, "amb.csv")
    write_csv(path, [["Order value", "Shipping charged", "Shipping cost"],
                     [80, "1,234", 7], [90, 5, 6]])
    rc, data, _ = run_json("shipping_recovery.py", path)
    check("1,234 with nothing to settle it is left out and counted, not guessed",
          data["overall"]["orders"] == 1 and data["rows_excluded"]["ambiguous_amount"] == 1, data)
    rc, data, _ = run_json("shipping_recovery.py", path, "--number-format", "eu")
    check("--number-format settles it", data["overall"]["orders"] == 2 and data["overall"]["charged"] == 6.23,
          data["overall"])

    # The median of an even number of orders is the middle pair's mean.
    path = os.path.join(tmp, "median.csv")
    write_csv(path, [["Order value", "Shipping charged", "Shipping cost"],
                     [40, 5, 5], [60, 5, 5], [80, 5, 5], [100, 5, 5]])
    rc, data, _ = run_json("shipping_recovery.py", path, "--threshold", "50")
    check("an even count has a true median", data["threshold"]["median_order_value"] == 70.0, data["threshold"])
    rc, out = run_text("shipping_recovery.py", path, "--threshold", "50")
    check("the threshold read does not claim the free delivery is subsidy",
          "subsidy" not in out and "basket building" not in out, out)


def test_subscription(tmp):
    print("subscription_survival.py")
    # A trialing subscriber who never billed is not a cancellation.
    path = os.path.join(tmp, "subs.csv")
    write_csv(path, [
        ["Subscriber", "Status", "Cycles", "Reason"],
        ["a", "trialing", 0, ""],
        ["b", "cancelled", 3, "too expensive"],
        ["c", "cancelled", 2, "payment failed - card declined"],
    ])
    rc, data, err = run_json("subscription_survival.py", path)
    if rc != 0:
        return check("trialing is not churn", False, err)
    check("a trialing subscriber is not counted as a cancellation",
          data["ended"] == 2, "ended=%d" % data["ended"])
    check("voluntary and involuntary are split, not blended",
          data["split"]["voluntary"] == 1 and data["split"]["involuntary"] == 1,
          data["split"])

    # Someone who never completed a cycle cannot have churned out of one.
    path = os.path.join(tmp, "neverbilled.csv")
    write_csv(path, [["Subscriber", "Status", "Cycles"], ["a", "cancelled", 0], ["b", "cancelled", 2]])
    rc, data, _ = run_json("subscription_survival.py", path)
    check("a subscriber who never billed is not churn",
          data["ended"] == 1 and data["rows_never_billed_excluded_from_churn"] == 1,
          "ended=%d" % data["ended"])

    # "Inactive", "Deactivated" and "Delivered" contain "activ"/"live" but are not active.
    path = os.path.join(tmp, "status.csv")
    write_csv(path, [["Subscriber", "Status", "Cycles"],
                     ["a", "Active", 2], ["b", "Inactive", 2], ["c", "Deactivated", 3],
                     ["d", "Delivered", 3], ["e", "Paused", 2]])
    rc, data, _ = run_json("subscription_survival.py", path)
    check("inactive, deactivated and delivered are not read as active",
          data["ended"] == 3 and data["status_mapping"]["Inactive"]["bucket"] == "ended", data["status_mapping"])
    check("a paused subscriber is not churn", data["paused_now"] == 1 and data["split"]["voluntary"] == 3, data)

    # Someone still active at cycle N has not survived N yet: not in the churn denominator.
    path = os.path.join(tmp, "censored.csv")
    rows = [["Subscriber", "Status", "Cycles"]]
    rows += [["c%d" % i, "cancelled", 1] for i in range(10)]
    rows += [["s%d" % i, "active", 3] for i in range(10)]
    write_csv(path, rows)
    rc, data, _ = run_json("subscription_survival.py", path)
    by = {r["cycle"]: r for r in data["survival"]}
    check("an active subscriber is not counted as having survived their latest cycle",
          by[1]["churn_at_cycle_pct"] == 50.0 and by[3]["churn_at_cycle_pct"] is None
          and by[3]["open_at_this_cycle"] == 10, by)

    # "card budget" is not a payment failure.
    path = os.path.join(tmp, "reason.csv")
    write_csv(path, [["Subscriber", "Status", "Cycles", "Reason"],
                     ["a", "cancelled", 2, "too expensive for my card budget"],
                     ["b", "cancelled", 2, "card declined at renewal"],
                     ["c", "cancelled", 2, "not needed"]])
    rc, data, _ = run_json("subscription_survival.py", path)
    check("a card budget reason is voluntary, a declined card is involuntary",
          data["split"] == {"voluntary": 2, "involuntary": 1}, data["split"])
    rc, out = run_text("subscription_survival.py", path)
    check("an inferred split is labelled in the read", "inferred" in out.lower(), out)

    # A cycle count that is not a whole number is skipped, not parsed as 15.
    path = os.path.join(tmp, "cycles.csv")
    write_csv(path, [["Subscriber", "Status", "Cycles"], ["a", "cancelled", "1,5"], ["b", "cancelled", 2]])
    rc, data, _ = run_json("subscription_survival.py", path)
    check("1,5 cycles is skipped, not read as 15",
          data["subscribers"] == 1 and data["rows_skipped_detail"]["cycles_not_a_whole_number"] == 1, data)


def test_disputes(tmp):
    print("dispute_rate.py")
    # A dispute belongs to the month of the SALE, not the month it was filed.
    path = os.path.join(tmp, "disputes.csv")
    write_csv(path, [
        ["Amount", "Reason", "Transaction date", "Filed date"],
        [100, "Fraud - unauthorized", "2026-01-15", "2026-03-02"],
        [100, "Product not received", "2026-01-20", "2026-03-04"],
    ])
    rc, data, err = run_json("dispute_rate.py", path, "--orders-per-month", "2026-01=1000")
    if rc != 0:
        return check("disputes date to the transaction", False, err)
    check("disputes are dated to the sale, not to the filing",
          "2026-01" in data["by_month"] and "2026-03" not in data["by_month"],
          list(data["by_month"]))
    check("a month with order volume gets a rate",
          data["by_month"]["2026-01"]["rate_pct"] == 0.2,
          data["by_month"]["2026-01"]["rate_pct"])

    # A month with no order volume must show no rate rather than a fake one.
    rc, data, _ = run_json("dispute_rate.py", path)
    check("a count without a denominator is not reported as a rate",
          data["by_month"]["2026-01"]["rate_pct"] is None,
          data["by_month"]["2026-01"]["rate_pct"])

    # A thousands separator in the volume is not a separator between months.
    rc, data, _ = run_json("dispute_rate.py", path, "--orders-per-month", "2026-01=1,000,2026-02=900")
    check("2026-01=1,000 is a thousand orders", data["by_month"]["2026-01"]["rate_pct"] == 0.2, data["by_month"])
    # A pair that cannot be read stops the run instead of being dropped.
    rc, out = run_text("dispute_rate.py", path, "--orders-per-month", "2026-01=1000,2026-02=lots")
    check("an unreadable order volume stops the run", rc == 2 and "2026-02" in out, out)
    rc, out = run_text("dispute_rate.py", path, "--orders-per-month", "January=1000")
    check("a month that is not YYYY-MM stops the run", rc == 2, out)

    # Disputes with only a filing date are not rated against a sale month.
    path = os.path.join(tmp, "filing.csv")
    write_csv(path, [["Amount", "Reason", "Transaction date", "Filed date"],
                     [100, "Fraud", "2026-01-15", "2026-03-02"],
                     [100, "Fraud", "", "2026-03-04"],
                     [100, "Fraud", "", ""]])
    rc, data, _ = run_json("dispute_rate.py", path, "--orders-per-month", "2026-01=100")
    check("a filing-only dispute is not in a monthly rate, and an undated one is counted",
          data["by_month"]["2026-01"]["count"] == 1 and data["filing_date_only"] == 1
          and data["by_filing_month_no_sale_date"]["2026-03"]["count"] == 1 and data["undated"] == 1, data)
    rc, out = run_text("dispute_rate.py", path, "--orders-per-month", "2026-01=100")
    check("the undated disputes are named in the text output too", "no usable date at all" in out, out)

    # Recent months are still filling up.
    path = os.path.join(tmp, "maturity.csv")
    write_csv(path, [["Amount", "Reason", "Transaction date", "Filed date"],
                     [100, "Fraud", "2026-01-15", "2026-02-02"],
                     [100, "Fraud", "2026-06-15", "2026-07-02"]])
    rc, data, _ = run_json("dispute_rate.py", path, "--orders-per-month", "2026-01=100,2026-06=100")
    check("a month younger than the filing window is marked immature, an old one is not",
          data["by_month"]["2026-06"]["immature"] is True and data["by_month"]["2026-01"]["immature"] is False,
          data["by_month"])

    # A blank amount is not zero.
    path = os.path.join(tmp, "amount.csv")
    write_csv(path, [["Amount", "Reason", "Transaction date"],
                     [100, "Fraud", "2026-01-15"], ["", "Fraud", "2026-01-16"], ["1.234,50", "Fraud", "2026-01-17"]])
    rc, data, _ = run_json("dispute_rate.py", path)
    check("a blank amount is counted as unknown, not zero, and 1.234,50 is read right",
          data["amount_unknown_disputes"] == 1 and data["total_value"] == 1334.5 and data["disputes"] == 3, data)

    # A response deadline is not a filing date.
    path = os.path.join(tmp, "dueby.csv")
    write_csv(path, [["Amount", "Reason", "Due by"], [50, "Fraud", "2026-02-10"]])
    rc, data, _ = run_json("dispute_rate.py", path)
    check("a 'due by' column is not read as the filing date",
          data["undated"] == 1 and data["filing_date_only"] == 0, data)


def test_totals_row(tmp):
    print("totals row")
    # A spreadsheet export often ends with its own sum. Counted as one more
    # order, dispute, product or subscriber it doubles the figures.
    cases = [
        ("shipping_recovery.py", ["Zone", "Order value", "Shipping charged", "Shipping cost"],
         [["US", 20, 5, 8], ["US", 60, 0, 8], ["DE", 100, 5, 4]], ["Total", 180, 10, 20],
         lambda d: d["overall"]["orders"] == 3 and d["overall"]["charged"] == 10.0),
        ("dispute_rate.py", ["Amount", "Reason", "Transaction date"],
         [[50, "Fraud", "2026-01-10"], [30, "Fraud", "2026-01-12"]], [80, "Total", ""],
         lambda d: d["disputes"] == 2 and d["total_value"] == 80.0),
        ("catalog_scan.py", ["Handle", "Title", "Description", "Revenue"],
         [["a", "A", "one two", 100], ["b", "B", "", 50]], ["Total", "", "", 150],
         lambda d: d["summary"]["products"] == 2 and d["summary"]["empty_descriptions"] == 1),
    ]
    for script, header, rows, total, good in cases:
        path = os.path.join(tmp, "totals.csv")
        write_csv(path, [header] + rows + [total])
        rc, data, err = run_json(script, path)
        check("%s leaves the totals row out and says so" % script,
              rc == 0 and good(data) and "totals row left out" in err, (data, err))
    path = os.path.join(tmp, "totals_subs.csv")
    write_csv(path, [["ID", "Status", "Cycles"], [1, "active", 2], [2, "cancelled", 1], ["", "Total", 3]])
    rc, out = run_text("subscription_survival.py", path)
    check("subscription_survival.py leaves the totals row out", rc == 0 and "subscribers: 2 " in out, out)
    path = os.path.join(tmp, "totals_margin.csv")
    write_csv(path, [["SKU", "Units", "Gross sales", "COGS"], ["A", 10, 1000, 40], ["Total", 10, 1000, 40]])
    rc, out = run_text("margin_stack.py", path)
    check("margin_stack.py leaves the totals row out", rc == 0 and "SKUs: 1 " in out, out)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        for fn in (test_margin, test_cohort, test_catalog,
                   test_promo, test_shipping, test_subscription, test_disputes, test_totals_row):
            fn(tmp)
            print()
    if FAILURES:
        print("FAIL: %d guarantee(s) broken: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("OK: every documented guarantee holds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
