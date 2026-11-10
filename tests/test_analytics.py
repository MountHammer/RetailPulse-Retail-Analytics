"""Regression tests for the configurable revenue status rule."""
from pathlib import Path

import duckdb
import pytest

from scripts import run_analytics
from src.quality import VALID_ORDER_STATUSES


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "sql" / "schema.sql"


@pytest.fixture
def warehouse():
    """In-memory warehouse: one order per status, plus an order with no items.

    order   status     customer  net_amount
    O1      Completed  C001      100
    O2      Pending    C002      200
    O3      Cancelled  C002      300
    O4      Returned   C002      400
    O5      Pending    C002      (no order items)
    """

    con = duckdb.connect()
    con.execute(SCHEMA_PATH.read_text(encoding="utf-8"))

    con.execute("""
        INSERT INTO dim_customer VALUES
            (1, 'C001', 'Asha', 'a@example.com', 'Pune', 'Regular', '2025-01-01'),
            (2, 'C002', 'Ravi', 'r@example.com', 'Pune', 'Premium', '2025-01-01')
    """)
    con.execute("""
        INSERT INTO dim_product VALUES
            (1, 'P001', 'Mouse', 'Electronics', 'Brand', 100.00, TRUE)
    """)
    con.execute("""
        INSERT INTO dim_date VALUES
            (20250115, '2025-01-15', 15, 'Wednesday', 3, 1, 'January', 1, 2025, FALSE)
    """)
    con.execute("""
        INSERT INTO dim_order VALUES
            (1, 'O1', 'C001', '2025-01-15 10:00:00', 'Completed', 'UPI'),
            (2, 'O2', 'C002', '2025-01-15 10:00:00', 'Pending',   'UPI'),
            (3, 'O3', 'C002', '2025-01-15 10:00:00', 'Cancelled', 'UPI'),
            (4, 'O4', 'C002', '2025-01-15 10:00:00', 'Returned',  'UPI'),
            (5, 'O5', 'C002', '2025-01-15 10:00:00', 'Pending',   'UPI')
    """)
    con.execute("""
        INSERT INTO fact_sales VALUES
            (1, 'I1', 1, 1, 1, 20250115, 2, 1, 100, 0, 100, 0, 100),
            (2, 'I2', 2, 2, 1, 20250115, 3, 2, 100, 0, 200, 0, 200),
            (3, 'I3', 3, 2, 1, 20250115, 4, 3, 100, 0, 300, 0, 300),
            (4, 'I4', 4, 2, 1, 20250115, 5, 4, 100, 0, 400, 0, 400)
    """)

    yield con
    con.close()


def test_default_rule_is_completed_only():
    assert run_analytics.DEFAULT_RECOGNISED_SALES_STATUSES == ("Completed",)
    assert run_analytics.parse_statuses(None) == ["Completed"]


def test_known_statuses_match_quality_validation():
    assert run_analytics.KNOWN_ORDER_STATUSES == VALID_ORDER_STATUSES


def test_revenue_reports_include_only_completed_by_default(warehouse):
    reports = run_analytics.run_reports(warehouse, ["Completed"])

    aov = reports["average_order_value"].iloc[0]
    assert aov["total_orders"] == 1
    assert float(aov["total_revenue"]) == 100.0
    assert float(aov["average_order_value"]) == 100.0

    assert float(reports["monthly_revenue"]["total_revenue"].sum()) == 100.0
    assert float(reports["category_performance"]["revenue"].sum()) == 100.0
    assert list(reports["top_customers"]["customer_id"]) == ["C001"]
    assert float(reports["top_products"]["revenue"].sum()) == 100.0
    assert int(reports["top_products"]["units_sold"].sum()) == 1

    segments = reports["customer_segment_sales"]
    assert list(segments["customer_segment"]) == ["Regular"]
    assert float(segments["revenue"].sum()) == 100.0


def test_status_override_changes_revenue(warehouse):
    statuses = run_analytics.parse_statuses("Completed,Returned")
    reports = run_analytics.run_reports(warehouse, statuses)

    aov = reports["average_order_value"].iloc[0]
    assert aov["total_orders"] == 2
    assert float(aov["total_revenue"]) == 500.0


def test_status_report_covers_all_orders_without_calling_it_revenue(warehouse):
    reports = run_analytics.run_reports(warehouse, ["Completed"])
    status = reports["order_status_revenue"].set_index("order_status")

    # Amounts are labelled as associated, never as revenue.
    assert "associated_net_amount" in status.columns
    assert not any("revenue" in column for column in status.columns)

    # Every status appears, and only Completed is flagged as recognised.
    assert set(status.index) == set(VALID_ORDER_STATUSES)
    assert status["is_recognised_sale"].to_dict() == {
        "Completed": True,
        "Pending": False,
        "Cancelled": False,
        "Returned": False,
    }

    # LEFT JOIN keeps O5, a Pending order with no order items.
    assert status.loc["Pending", "orders"] == 2
    assert status.loc["Pending", "orders_with_items"] == 1
    assert status.loc["Pending", "order_items"] == 1

    assert int(status["orders"].sum()) == 5
    assert float(status["associated_net_amount"].sum()) == 1000.0
    assert float(status.loc["Completed", "associated_net_amount"]) == 100.0
    assert float(status.loc["Cancelled", "associated_net_amount"]) == 300.0


def test_status_values_are_bound_as_parameters_not_sql_text():
    for name, query in run_analytics.QUERIES.items():
        assert "$recognised_statuses" in query, name
        for status in VALID_ORDER_STATUSES:
            assert f"'{status}'" not in query, (name, status)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Completed", ["Completed"]),
        (" Returned , Completed,Completed", ["Completed", "Returned"]),
        ("Pending,Cancelled", ["Pending", "Cancelled"]),
    ],
)
def test_parse_statuses_normalises(value, expected):
    assert run_analytics.parse_statuses(value) == expected


@pytest.mark.parametrize("value", ["", " , ", "completed", "Shipped", "Completed,Shipped"])
def test_parse_statuses_rejects_empty_or_unknown(value):
    with pytest.raises(ValueError):
        run_analytics.parse_statuses(value)


def test_cli_rejects_unknown_status():
    with pytest.raises(SystemExit):
        run_analytics.main(["--recognised-statuses", "Shipped"])


def test_revenue_rule_metadata():
    rule = run_analytics.build_revenue_rule(["Completed"], overridden=False)

    assert rule["recognised_sales_statuses"] == ["Completed"]
    assert rule["excluded_statuses"] == ["Pending", "Cancelled", "Returned"]
    assert rule["source"] == "default"
    assert rule["status_report"] == "order_status_revenue"
    assert set(rule["filtered_reports"]) == set(run_analytics.REVENUE_QUERIES)
