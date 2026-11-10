"""Run RetailPulse SQL analytics and export the results as CSV reports.

REVENUE BUSINESS RULE
---------------------
fact_sales holds every validated order item, whatever the status of its
order. Not every order status represents a sale that should be reported as
revenue, so the revenue reports apply an explicit, configurable rule:

* Only order items whose order status (dim_order.order_status) is in the
  *recognised sales statuses* are included in the revenue reports
  (monthly_revenue, category_performance, top_customers,
  average_order_value, top_products, customer_segment_sales).
* The default is DEFAULT_RECOGNISED_SALES_STATUSES = ("Completed",).
  Pending orders are not yet fulfilled, Cancelled orders never became
  sales, and Returned orders were reversed.
* The default can be overridden per run with
  ``--recognised-statuses Completed,Returned``. Values must exactly match
  known source statuses (case-sensitive); an empty or unknown status stops
  the run.
* Amounts for every status remain visible in the order_status_revenue
  report. That report labels them ``associated_net_amount`` (not revenue)
  and flags whether each status is recognised.
* The status list is passed to DuckDB as a query parameter, never
  formatted into SQL text.
* The effective rule is written to reports/analytics/revenue_rule.json so
  that scripts/run_pipeline.py can record it in the run history.

Example:
    python scripts/run_analytics.py
    python scripts/run_analytics.py --recognised-statuses Completed,Returned
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb
import pandas as pd


BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "database" / "retailpulse.duckdb"
OUTPUT_DIR = BASE_DIR / "reports" / "analytics"
REVENUE_RULE_FILENAME = "revenue_rule.json"

# Must stay identical to src.quality.VALID_ORDER_STATUSES. This script runs
# standalone and cannot import src/, so tests/test_analytics.py guards drift.
KNOWN_ORDER_STATUSES = ("Completed", "Pending", "Cancelled", "Returned")

# Order statuses whose order items count as recognised sales revenue.
DEFAULT_RECOGNISED_SALES_STATUSES = ("Completed",)

# Every query references the $recognised_statuses parameter.
RECOGNISED_SALES_FILTER = (
    "list_contains($recognised_statuses, o.order_status)"
)

REVENUE_QUERIES = {
    "monthly_revenue": f"""
        SELECT
            DATE_TRUNC('month', d.full_date)::DATE AS sales_month,
            ROUND(SUM(f.net_amount), 2) AS total_revenue,
            COUNT(DISTINCT f.order_key) AS total_orders,
            SUM(f.quantity) AS units_sold
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        JOIN dim_date d ON f.date_key = d.date_key
        WHERE {RECOGNISED_SALES_FILTER}
        GROUP BY 1
        ORDER BY 1
    """,

    "category_performance": f"""
        SELECT
            p.category,
            ROUND(SUM(f.net_amount), 2) AS revenue,
            SUM(f.quantity) AS units_sold,
            COUNT(DISTINCT f.order_key) AS orders
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        JOIN dim_product p ON f.product_key = p.product_key
        WHERE {RECOGNISED_SALES_FILTER}
        GROUP BY p.category
        ORDER BY revenue DESC
    """,

    "top_customers": f"""
        SELECT
            c.customer_id,
            c.customer_name,
            c.customer_segment,
            ROUND(SUM(f.net_amount), 2) AS total_spent,
            COUNT(DISTINCT f.order_key) AS total_orders
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        JOIN dim_customer c ON f.customer_key = c.customer_key
        WHERE {RECOGNISED_SALES_FILTER}
        GROUP BY 1, 2, 3
        ORDER BY total_spent DESC
        LIMIT 10
    """,

    "average_order_value": f"""
        SELECT
            COUNT(DISTINCT f.order_key) AS total_orders,
            ROUND(SUM(f.net_amount), 2) AS total_revenue,
            ROUND(
                SUM(f.net_amount) /
                NULLIF(COUNT(DISTINCT f.order_key), 0),
                2
            ) AS average_order_value
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        WHERE {RECOGNISED_SALES_FILTER}
    """,

    "top_products": f"""
        SELECT
            p.product_id,
            p.product_name,
            p.category,
            SUM(f.quantity) AS units_sold,
            ROUND(SUM(f.net_amount), 2) AS revenue
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        JOIN dim_product p ON f.product_key = p.product_key
        WHERE {RECOGNISED_SALES_FILTER}
        GROUP BY 1, 2, 3
        ORDER BY revenue DESC
        LIMIT 10
    """,

    "customer_segment_sales": f"""
        SELECT
            c.customer_segment,
            COUNT(DISTINCT c.customer_key) AS customers,
            COUNT(DISTINCT f.order_key) AS orders,
            ROUND(SUM(f.net_amount), 2) AS revenue,
            ROUND(
                SUM(f.net_amount) /
                NULLIF(COUNT(DISTINCT f.order_key), 0),
                2
            ) AS average_order_value
        FROM fact_sales f
        JOIN dim_order o ON f.order_key = o.order_key
        JOIN dim_customer c ON f.customer_key = c.customer_key
        WHERE {RECOGNISED_SALES_FILTER}
        GROUP BY c.customer_segment
        ORDER BY revenue DESC
    """,
}

# One row per order status, covering every order (LEFT JOIN keeps orders
# without order items). Amounts are "associated" with the status; they are
# recognised revenue only where is_recognised_sale is true.
STATUS_QUERY = {
    "order_status_revenue": f"""
        SELECT
            o.order_status,
            {RECOGNISED_SALES_FILTER} AS is_recognised_sale,
            COUNT(DISTINCT o.order_key) AS orders,
            COUNT(DISTINCT f.order_key) AS orders_with_items,
            COUNT(f.sales_key) AS order_items,
            COALESCE(SUM(f.quantity), 0)::BIGINT AS units,
            ROUND(COALESCE(SUM(f.net_amount), 0), 2)
                AS associated_net_amount
        FROM dim_order o
        LEFT JOIN fact_sales f ON f.order_key = o.order_key
        GROUP BY o.order_status
        ORDER BY is_recognised_sale DESC, o.order_status
    """,
}

QUERIES = {**REVENUE_QUERIES, **STATUS_QUERY}


def parse_statuses(value: str | None) -> list[str]:
    """Return the effective recognised statuses in canonical order.

    None means "use DEFAULT_RECOGNISED_SALES_STATUSES". Otherwise the value is
    a comma-separated list that must be non-empty and contain only
    KNOWN_ORDER_STATUSES (exact, case-sensitive match).
    """

    if value is None:
        requested = list(DEFAULT_RECOGNISED_SALES_STATUSES)
    else:
        requested = [s.strip() for s in value.split(",") if s.strip()]

    if not requested:
        raise ValueError("At least one recognised sales status is required.")

    unknown = sorted(set(requested) - set(KNOWN_ORDER_STATUSES))
    if unknown:
        raise ValueError(
            f"Unknown order status(es): {unknown}. "
            f"Known statuses: {list(KNOWN_ORDER_STATUSES)}"
        )

    return [s for s in KNOWN_ORDER_STATUSES if s in requested]


def run_reports(
    connection: duckdb.DuckDBPyConnection,
    recognised_statuses: list[str],
) -> dict[str, pd.DataFrame]:
    """Execute every report with the status list bound as a parameter."""

    parameters = {"recognised_statuses": list(recognised_statuses)}

    return {
        name: connection.execute(query, parameters).df()
        for name, query in QUERIES.items()
    }


def build_revenue_rule(
    recognised_statuses: list[str],
    overridden: bool,
) -> dict:
    """Describe the revenue rule that was applied to this set of reports."""

    return {
        "recognised_sales_statuses": list(recognised_statuses),
        "excluded_statuses": [
            s for s in KNOWN_ORDER_STATUSES if s not in recognised_statuses
        ],
        "source": "cli_override" if overridden else "default",
        "filtered_reports": list(REVENUE_QUERIES),
        "status_report": "order_status_revenue",
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Run RetailPulse analytics reports."
    )
    parser.add_argument(
        "--recognised-statuses",
        default=None,
        help=(
            "Comma-separated order statuses counted as recognised sales. "
            f"Default: {','.join(DEFAULT_RECOGNISED_SALES_STATUSES)}. "
            f"Known: {','.join(KNOWN_ORDER_STATUSES)}."
        ),
    )
    args = parser.parse_args(argv)

    try:
        recognised_statuses = parse_statuses(args.recognised_statuses)
    except ValueError as exc:
        parser.error(str(exc))

    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database not found: {DB_PATH}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    print("Starting RetailPulse analytics...")
    print(f"Recognised sales statuses: {recognised_statuses}")

    connection = duckdb.connect(str(DB_PATH), read_only=True)

    try:
        reports = run_reports(connection, recognised_statuses)
    finally:
        connection.close()

    for report_name, result in reports.items():
        output_path = OUTPUT_DIR / f"{report_name}.csv"
        result.to_csv(output_path, index=False)

        print(f"\nReport: {report_name}")
        print(f"Rows: {len(result)}")
        print(f"Exported: {output_path}")
        print(result.head(5).to_string(index=False))

    rule = build_revenue_rule(
        recognised_statuses,
        overridden=args.recognised_statuses is not None,
    )
    rule_path = OUTPUT_DIR / REVENUE_RULE_FILENAME
    rule_path.write_text(json.dumps(rule, indent=4), encoding="utf-8")

    print(f"\nRevenue rule recorded: {rule_path}")
    print(f"All {len(reports)} analytics reports generated successfully.")


if __name__ == "__main__":
    main()
