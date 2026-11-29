"""
DATA GHOST — Autonomous Database Incident Investigator
Run: python data_ghost.py
Dependencies: Python standard library only.
Creates data_ghost.db and DATA_GHOST_Investigation_Report.json.
"""

import sqlite3
import statistics
import json
from datetime import date, timedelta
from pathlib import Path

DB_FILE = Path("data_ghost.db")
REPORT_FILE = Path("DATA_GHOST_Investigation_Report.json")
THRESHOLD_PERCENT = -40.0


def setup_database(db):
    db.executescript("""
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS products (
        product_id TEXT PRIMARY KEY,
        product_name TEXT NOT NULL,
        unit_price REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS regions (
        region_id TEXT PRIMARY KEY,
        region_name TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS orders (
        order_id INTEGER PRIMARY KEY,
        order_date TEXT NOT NULL,
        product_id TEXT NOT NULL REFERENCES products(product_id),
        region_id TEXT NOT NULL REFERENCES regions(region_id),
        quantity INTEGER NOT NULL,
        unit_price REAL NOT NULL,
        revenue REAL NOT NULL,
        source_system TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_orders_date ON orders(order_date);
    CREATE INDEX IF NOT EXISTS idx_orders_product_region
        ON orders(product_id, region_id);

    CREATE TABLE IF NOT EXISTS investigation_log (
        incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
        detected_at TEXT NOT NULL,
        entity TEXT NOT NULL,
        metric TEXT NOT NULL,
        baseline_value REAL NOT NULL,
        current_value REAL NOT NULL,
        severity TEXT NOT NULL,
        finding TEXT NOT NULL
    );
    """)
    db.commit()


def seed_demo_data(db, today):
    """Reset and populate a reproducible synthetic demonstration dataset."""
    db.execute("DELETE FROM investigation_log")
    db.execute("DELETE FROM orders")
    db.execute("DELETE FROM products")
    db.execute("DELETE FROM regions")

    products = [
        ("P101", "Smart Watch", 2500.0),
        ("P102", "Wireless Earbuds", 1800.0),
        ("P103", "Laptop Stand", 1200.0),
        ("P104", "Power Bank", 1500.0),
    ]
    regions = [
        ("R01", "North"),
        ("R02", "South"),
        ("R03", "East"),
        ("R04", "West"),
    ]
    db.executemany("INSERT INTO products VALUES (?, ?, ?)", products)
    db.executemany("INSERT INTO regions VALUES (?, ?)", regions)

    base_qty = {"P101": 30, "P102": 25, "P103": 20, "P104": 28}
    order_id = 1
    first_day = today - timedelta(days=14)

    # Fourteen days of historical data.
    for day_no in range(14):
        day = first_day + timedelta(days=day_no)
        for region_no, (region_id, _) in enumerate(regions):
            for product_no, (product_id, _, price) in enumerate(products):
                variation = ((day_no + region_no + product_no) % 7) - 3
                qty = max(1, base_qty[product_id] + variation - region_no * 2)
                db.execute(
                    """INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (order_id, day.isoformat(), product_id, region_id,
                     qty, price, qty * price, "ERP_SYSTEM"),
                )
                order_id += 1

    # Current-day data. One pair is deliberately abnormal for the demo.
    for region_no, (region_id, _) in enumerate(regions):
        for product_id, _, price in products:
            qty = max(1, base_qty[product_id] - region_no * 2)
            if region_id == "R02" and product_id == "P104":
                qty = 2
            db.execute(
                """INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (order_id, today.isoformat(), product_id, region_id,
                 qty, price, qty * price, "ERP_SYSTEM"),
            )
            order_id += 1
    db.commit()


def discover_schema(db):
    print("\n[1] DATABASE SCHEMA DISCOVERY")
    tables = db.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
    """).fetchall()
    for (table_name,) in tables:
        columns = db.execute(f"PRAGMA table_info('{table_name}')").fetchall()
        print(f"  {table_name}: " + ", ".join(col["name"] for col in columns))


def calculate_baseline(db, today):
    rows = db.execute("""
        SELECT product_id, region_id,
               AVG(revenue) AS avg_revenue,
               AVG(quantity) AS avg_quantity,
               COUNT(*) AS observations
        FROM orders
        WHERE order_date < ?
        GROUP BY product_id, region_id
    """, (today.isoformat(),)).fetchall()

    return {
        (r["product_id"], r["region_id"]): {
            "revenue": float(r["avg_revenue"]),
            "quantity": float(r["avg_quantity"]),
            "observations": int(r["observations"]),
        }
        for r in rows
    }


def detect_anomalies(db, today, baseline):
    rows = db.execute("""
        SELECT o.product_id, p.product_name, o.region_id, r.region_name,
               SUM(o.quantity) AS quantity,
               SUM(o.revenue) AS revenue,
               COUNT(*) AS order_count
        FROM orders o
        JOIN products p ON p.product_id = o.product_id
        JOIN regions r ON r.region_id = o.region_id
        WHERE o.order_date = ?
        GROUP BY o.product_id, p.product_name, o.region_id, r.region_name
    """, (today.isoformat(),)).fetchall()

    incidents = []
    for row in rows:
        key = (row["product_id"], row["region_id"])
        old = baseline.get(key)
        if not old or old["revenue"] <= 0:
            continue

        actual = float(row["revenue"])
        change = (actual - old["revenue"]) / old["revenue"] * 100

        history = db.execute("""
            SELECT revenue FROM orders
            WHERE product_id=? AND region_id=? AND order_date < ?
        """, (row["product_id"], row["region_id"], today.isoformat())).fetchall()
        values = [float(x["revenue"]) for x in history]
        std = statistics.stdev(values) if len(values) > 1 else 0.0
        z_score = (actual - old["revenue"]) / std if std else 0.0

        if change <= THRESHOLD_PERCENT:
            incidents.append({
                "product_id": row["product_id"],
                "product": row["product_name"],
                "region_id": row["region_id"],
                "region": row["region_name"],
                "expected_revenue": round(old["revenue"], 2),
                "actual_revenue": round(actual, 2),
                "expected_quantity": round(old["quantity"], 2),
                "actual_quantity": int(row["quantity"]),
                "change_percent": round(change, 2),
                "z_score": round(z_score, 2),
                "severity": "CRITICAL" if change <= -70 else "HIGH",
                "order_count": int(row["order_count"]),
            })
    return incidents


def investigate(db, today, incidents):
    print("\n[3] EVIDENCE-BASED INVESTIGATION")
    evidence = {}

    for incident in incidents:
        records = db.execute("""
            SELECT order_id, order_date, quantity, unit_price,
                   revenue, source_system
            FROM orders
            WHERE product_id=? AND region_id=? AND order_date=?
            ORDER BY order_id
        """, (incident["product_id"], incident["region_id"],
              today.isoformat())).fetchall()

        key = incident["product_id"] + "_" + incident["region_id"]
        evidence[key] = [dict(r) for r in records]

        qty_change = (
            (incident["actual_quantity"] - incident["expected_quantity"])
            / incident["expected_quantity"] * 100
            if incident["expected_quantity"] else 0
        )
        finding = (
            f"Revenue changed {incident['change_percent']:.2f}%; "
            f"quantity changed {qty_change:.2f}% versus historical average. "
            "Root cause is not established."
        )

        db.execute("""
            INSERT INTO investigation_log
            (detected_at, entity, metric, baseline_value,
             current_value, severity, finding)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            today.isoformat(),
            f"{incident['product']} - {incident['region']}",
            "Revenue",
            incident["expected_revenue"],
            incident["actual_revenue"],
            incident["severity"],
            finding,
        ))

        print(f"\n  {incident['severity']}: {incident['product']} / {incident['region']}")
        print(f"  Expected revenue: ₹{incident['expected_revenue']:,.2f}")
        print(f"  Current revenue:  ₹{incident['actual_revenue']:,.2f}")
        print(f"  Change: {incident['change_percent']:.2f}%")
        print(f"  Supporting records: {len(records)}")
        print("  Next checks: inventory, order ingestion, source logs, regional operations.")
    db.commit()
    return evidence


def business_impact(db, today, incidents):
    shortfall = sum(
        max(0, x["expected_revenue"] - x["actual_revenue"])
        for x in incidents
    )
    total = db.execute(
        "SELECT COALESCE(SUM(revenue), 0) AS total FROM orders WHERE order_date=?",
        (today.isoformat(),)
    ).fetchone()["total"]
    return round(shortfall, 2), round(float(total), 2)


def ask_database(db, question, incidents, shortfall, total_revenue):
    q = question.lower()
    if any(w in q for w in ("anomaly", "anomalies", "incident")):
        return json.dumps(incidents, indent=2) if incidents else "No anomalies detected."
    if "revenue" in q and ("today" in q or "total" in q):
        return f"Today's total revenue: ₹{total_revenue:,.2f}"
    if "loss" in q or "shortfall" in q:
        return f"Estimated revenue shortfall: ₹{shortfall:,.2f}"
    if "product" in q:
        rows = db.execute("SELECT product_name FROM products ORDER BY product_name").fetchall()
        return "Products: " + ", ".join(r["product_name"] for r in rows)
    if "region" in q:
        rows = db.execute("SELECT region_name FROM regions ORDER BY region_name").fetchall()
        return "Regions: " + ", ".join(r["region_name"] for r in rows)
    return "Try: show anomalies, today's total revenue, revenue shortfall, products, or regions."


def create_report(db, today, baseline, incidents, evidence, shortfall, total):
    count = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    audit = db.execute("""
        SELECT incident_id, detected_at, entity, metric, baseline_value,
               current_value, severity, finding
        FROM investigation_log ORDER BY incident_id
    """).fetchall()

    report = {
        "project": "DATA GHOST — Autonomous Database Incident Investigator",
        "report_date": today.isoformat(),
        "database": "SQLite",
        "dataset": "Synthetic demonstration data",
        "historical_window_days": 14,
        "records_analysed": count,
        "product_region_pairs_analysed": len(baseline),
        "anomalies_detected": len(incidents),
        "estimated_revenue_shortfall": shortfall,
        "today_total_revenue": total,
        "incidents": incidents,
        "supporting_evidence": evidence,
        "audit_log": [dict(r) for r in audit],
        "recommended_checks": [
            "Verify inventory and stock availability.",
            "Inspect regional order-processing logs.",
            "Check missing, duplicated or delayed transactions.",
            "Validate source-system ingestion.",
            "Confirm findings with the responsible operations team.",
        ],
        "limitations": [
            "The dataset is synthetic; one anomaly is deliberately injected.",
            "The baseline is a simple historical average.",
            "An anomaly is not proof of fraud or a confirmed root cause.",
            "The natural-language interface supports predefined question types only.",
        ],
    }
    REPORT_FILE.write_text(json.dumps(report, indent=4), encoding="utf-8")
    return report


def main():
    today = date.today()
    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row

    try:
        setup_database(db)
        seed_demo_data(db, today)

        print("=" * 66)
        print("                 DATA GHOST")
        print("       AUTONOMOUS DATABASE INCIDENT INVESTIGATOR")
        print("=" * 66)

        discover_schema(db)

        print("\n[2] HISTORICAL BASELINE")
        baseline = calculate_baseline(db, today)
        print(f"  Historical window: 14 days")
        print(f"  Product-region pairs: {len(baseline)}")

        print("\n[3] ANOMALY DETECTION")
        incidents = detect_anomalies(db, today, baseline)
        print(f"  Detected incidents: {len(incidents)}")

        evidence = investigate(db, today, incidents)

        print("\n[4] RELATIONSHIP DISCOVERY")
        print("  orders.product_id -> products.product_id")
        print("  orders.region_id  -> regions.region_id")
        print("  ERP_SYSTEM -> orders -> detector -> investigation_log")

        shortfall, total = business_impact(db, today, incidents)
        print("\n[5] BUSINESS IMPACT")
        print(f"  Estimated revenue shortfall: ₹{shortfall:,.2f}")
        print(f"  Today's total revenue: ₹{total:,.2f}")

        print("\n[6] NATURAL-LANGUAGE QUERY DEMO")
        for question in (
            "Show anomalies",
            "What is today's total revenue?",
            "Show revenue shortfall",
            "Show products",
            "Show regions",
        ):
            print(f"\n  Q: {question}")
            print("  A: " + ask_database(db, question, incidents, shortfall, total))

        report = create_report(
            db, today, baseline, incidents, evidence, shortfall, total
        )

        print("\n[7] FINAL REPORT")
        print(json.dumps(report, indent=2))
        print("\n" + "=" * 66)
        print("EXECUTION COMPLETED")
        print(f"Database: {DB_FILE.resolve()}")
        print(f"Report:   {REPORT_FILE.resolve()}")
        print("=" * 66)

    finally:
        db.close()


if __name__ == "__main__":
    main()
