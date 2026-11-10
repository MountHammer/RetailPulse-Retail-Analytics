
import json
import subprocess

import pytest

from scripts import run_pipeline


def test_pipeline_records_failure_and_returns_nonzero(monkeypatch, tmp_path):
    """A failed pipeline stage must be recorded and return exit code 1."""

    log_file = tmp_path / "pipeline_runs.jsonl"

    monkeypatch.setattr(run_pipeline, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(run_pipeline, "RUN_LOG", log_file)
    monkeypatch.setattr(
        run_pipeline.sys,
        "argv",
        ["run_pipeline.py", "--order-items", "10"],
    )

    def simulate_failure(command, cwd, check):
        raise subprocess.CalledProcessError(
            returncode=2,
            cmd=command,
        )

    monkeypatch.setattr(
        run_pipeline.subprocess,
        "run",
        simulate_failure,
    )

    result = run_pipeline.main()

    assert result == 1
    assert log_file.exists()

    record = json.loads(log_file.read_text(encoding="utf-8"))

    assert record["status"] == "FAILED"
    assert "CalledProcessError" in record["failure_reason"]
    assert "ended_at_utc" in record
    assert record["total_duration_seconds"] >= 0
    assert record["run_id"]


# ---------------------------------------------------------
# Regression: reconciliation must be present and explicitly True
# ---------------------------------------------------------

ALL_TRUE = {
    "row_count_match": True,
    "net_revenue_match": True,
    "units_match": True,
}


def test_verify_reconciliation_passes_when_all_checks_true():
    run_pipeline.verify_reconciliation({"reconciliation": dict(ALL_TRUE)})


@pytest.mark.parametrize(
    "record",
    [
        {},                                   # never produced
        {"reconciliation": {}},               # produced but empty
        {"reconciliation": None},
    ],
)
def test_missing_reconciliation_fails(record):
    with pytest.raises(RuntimeError, match="missing"):
        run_pipeline.verify_reconciliation(record)


@pytest.mark.parametrize(
    "check", run_pipeline.REQUIRED_RECONCILIATION_CHECKS,
)
@pytest.mark.parametrize("bad_value", ["absent", False, 1, "True", None])
def test_each_check_must_be_exactly_true(check, bad_value):
    reconciliation = dict(ALL_TRUE)
    if bad_value == "absent":
        del reconciliation[check]
    else:
        reconciliation[check] = bad_value

    with pytest.raises(RuntimeError, match=check):
        run_pipeline.verify_reconciliation(
            {"reconciliation": reconciliation}
        )


def test_pipeline_fails_when_reconciliation_is_not_produced(
    monkeypatch, tmp_path,
):
    """All steps succeed but no reconciliation exists: run must FAIL."""

    log_file = tmp_path / "pipeline_runs.jsonl"

    monkeypatch.setattr(run_pipeline, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(run_pipeline, "RUN_LOG", log_file)
    monkeypatch.setattr(
        run_pipeline.sys, "argv", ["run_pipeline.py", "--order-items", "10"],
    )
    monkeypatch.setattr(
        run_pipeline.subprocess, "run", lambda command, cwd, check: None,
    )
    # Simulate collect_counts finding no database / clean files.
    monkeypatch.setattr(run_pipeline, "collect_counts", lambda record: None)

    assert run_pipeline.main() == 1

    record = json.loads(log_file.read_text(encoding="utf-8"))
    assert record["status"] == "FAILED"
    assert "reconciliation results are missing" in record["failure_reason"]


# ---------------------------------------------------------
# Regression: the effective revenue rule is recorded in the run log
# ---------------------------------------------------------

def _successful_run(monkeypatch, tmp_path, argv, rule):
    log_file = tmp_path / "pipeline_runs.jsonl"
    rule_file = tmp_path / "revenue_rule.json"
    if isinstance(rule, str):
        # Raw file content, used to simulate malformed metadata.
        rule_file.write_text(rule, encoding="utf-8")
    elif rule is not None:
        rule_file.write_text(json.dumps(rule), encoding="utf-8")

    commands = []

    def fake_collect_counts(record):
        record["reconciliation"] = dict(ALL_TRUE)

    monkeypatch.setattr(run_pipeline, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(run_pipeline, "RUN_LOG", log_file)
    monkeypatch.setattr(run_pipeline, "REVENUE_RULE", rule_file)
    monkeypatch.setattr(run_pipeline.sys, "argv", ["run_pipeline.py", *argv])
    monkeypatch.setattr(
        run_pipeline.subprocess, "run",
        lambda command, cwd, check: commands.append(command),
    )
    monkeypatch.setattr(run_pipeline, "collect_counts", fake_collect_counts)

    code = run_pipeline.main()
    record = json.loads(log_file.read_text(encoding="utf-8"))
    return code, record, commands


def test_effective_revenue_rule_is_recorded(monkeypatch, tmp_path):
    rule = {"recognised_sales_statuses": ["Completed"], "source": "default"}

    code, record, commands = _successful_run(monkeypatch, tmp_path, [], rule)

    assert code == 0
    assert record["status"] == "SUCCESS"
    assert record["revenue_recognition"] == rule
    assert "--recognised-statuses" not in commands[-1]


def test_status_override_is_forwarded_and_verified(monkeypatch, tmp_path):
    rule = {
        "recognised_sales_statuses": ["Completed", "Returned"],
        "source": "cli_override",
    }

    code, record, commands = _successful_run(
        monkeypatch, tmp_path,
        ["--recognised-statuses", "Returned, Completed"], rule,
    )

    assert code == 0
    assert commands[-1][-2:] == ["--recognised-statuses", "Returned, Completed"]
    assert record["revenue_recognition"]["recognised_sales_statuses"] == [
        "Completed", "Returned",
    ]


def test_mismatched_revenue_rule_fails_run(monkeypatch, tmp_path):
    rule = {"recognised_sales_statuses": ["Completed"], "source": "default"}

    code, record, _ = _successful_run(
        monkeypatch, tmp_path,
        ["--recognised-statuses", "Completed,Returned"], rule,
    )

    assert code == 1
    assert record["status"] == "FAILED"
    assert "was requested" in record["failure_reason"]


def test_missing_revenue_rule_fails_run(monkeypatch, tmp_path):
    code, record, _ = _successful_run(monkeypatch, tmp_path, [], None)

    assert code == 1
    assert "revenue rule was not recorded" in record["failure_reason"]


# ---------------------------------------------------------
# Strict verification of the recorded revenue rule
# ---------------------------------------------------------

def _rule(*statuses):
    return {"recognised_sales_statuses": list(statuses)}


def test_expected_default_matches_analytics_default():
    from scripts import run_analytics

    assert run_pipeline.EXPECTED_DEFAULT_RECOGNISED_STATUSES == list(
        run_analytics.DEFAULT_RECOGNISED_SALES_STATUSES
    )


def test_correct_default_rule_succeeds(monkeypatch, tmp_path):
    code, record, _ = _successful_run(
        monkeypatch, tmp_path, [], _rule("Completed"),
    )

    assert code == 0
    assert record["status"] == "SUCCESS"
    assert record["revenue_recognition"]["recognised_sales_statuses"] == [
        "Completed",
    ]


@pytest.mark.parametrize(
    "statuses",
    [
        ("Completed", "Returned"),
        ("Returned", "Completed"),
        ("Returned",),
        ("Pending",),
    ],
)
def test_incorrect_default_rule_fails(monkeypatch, tmp_path, statuses):
    code, record, _ = _successful_run(
        monkeypatch, tmp_path, [], _rule(*statuses),
    )

    assert code == 1
    assert record["status"] == "FAILED"
    assert record["failure_reason"].startswith("RuntimeError:")
    assert "default rule requires ['Completed']" in record["failure_reason"]
    # The wrong rule is still recorded for diagnosis.
    assert record["revenue_recognition"] == _rule(*statuses)


@pytest.mark.parametrize(
    ("requested", "recorded"),
    [
        ("Completed", ("Completed",)),
        ("Completed,Returned", ("Completed", "Returned")),
        ("Returned,Completed", ("Completed", "Returned")),
        (" Returned , Completed ", ("Completed", "Returned")),
        ("Pending,Cancelled,Completed", ("Completed", "Pending", "Cancelled")),
    ],
)
def test_correct_cli_override_succeeds_regardless_of_order(
    monkeypatch, tmp_path, requested, recorded,
):
    code, record, commands = _successful_run(
        monkeypatch, tmp_path,
        ["--recognised-statuses", requested], _rule(*recorded),
    )

    assert code == 0
    assert record["status"] == "SUCCESS"
    assert commands[-1][-2:] == ["--recognised-statuses", requested]


@pytest.mark.parametrize(
    ("requested", "recorded"),
    [
        ("Completed,Returned", ("Completed",)),             # subset
        ("Completed", ("Completed", "Returned")),           # superset
        ("Completed,Returned", ("Completed", "Pending")),   # different
        ("Returned", ("Completed",)),                       # disjoint
    ],
)
def test_incorrect_cli_override_fails(
    monkeypatch, tmp_path, requested, recorded,
):
    code, record, _ = _successful_run(
        monkeypatch, tmp_path,
        ["--recognised-statuses", requested], _rule(*recorded),
    )

    assert code == 1
    assert record["status"] == "FAILED"
    assert record["failure_reason"].startswith("RuntimeError:")
    assert f"but {requested!r} was requested" in record["failure_reason"]


@pytest.mark.parametrize(
    "content",
    [
        "",                                                      # empty file
        "{not valid json",                                       # bad JSON
        '["Completed"]',                                         # not an object
        "null",
        "{}",                                                    # key missing
        '{"recognised_sales_statuses": null}',
        '{"recognised_sales_statuses": "Completed"}',            # not a list
        '{"recognised_sales_statuses": []}',                     # empty list
        '{"recognised_sales_statuses": ["Completed", 1]}',       # non-string
        '{"recognised_sales_statuses": [""]}',                   # empty string
        '{"recognised_sales_statuses": ["Completed", "Completed"]}',  # dupes
    ],
)
@pytest.mark.parametrize("argv", [[], ["--recognised-statuses", "Completed"]])
def test_malformed_rule_metadata_fails(monkeypatch, tmp_path, content, argv):
    code, record, _ = _successful_run(monkeypatch, tmp_path, argv, content)

    assert code == 1
    assert record["status"] == "FAILED"
    assert record["failure_reason"].startswith("RuntimeError:")
    assert "revenue rule is malformed" in record["failure_reason"]
