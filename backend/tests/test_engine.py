import os
import sys
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
import pytest

# Ensure backend directory is in sys.path so tests can be run from any directory
TEST_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(TEST_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from src.core.models import Rule, Condition, ConditionOperator, MatchMode, Action, ActionType, CollisionPolicy, AuditLogEntry, LogStatus
from src.core.database import Database
from src.core.engine import RuleEngine

@pytest.fixture
def temp_workspace():
    tmp_dir = tempfile.mkdtemp(prefix="fileflow_test_")
    db_path = os.path.join(tmp_dir, "test.db")
    db = Database(db_path)
    engine = RuleEngine(db)
    
    yield tmp_dir, db, engine
    
    shutil.rmtree(tmp_dir, ignore_errors=True)

def test_system_extractor_and_condition_matching(temp_workspace):
    tmp_dir, db, engine = temp_workspace
    
    # Create a test text file
    test_file = os.path.join(tmp_dir, "report_2026.txt")
    with open(test_file, "w") as f:
        f.write("Project status report for year 2026. All tasks completed successfully.")

    variables = engine.extract_variables(test_file)
    assert variables["file.name"] == "report_2026.txt"
    assert variables["file.stem"] == "report_2026"
    assert variables["file.extension"] == "txt"
    assert "report" in variables["content.text"]

    # Test condition: file.extension == 'txt'
    cond1 = Condition(field="file.extension", operator=ConditionOperator.EQUALS, value="txt")
    assert engine.evaluate_condition(cond1, variables) is True

    # Test condition: content.text contains 'status'
    cond2 = Condition(field="content.text", operator=ConditionOperator.CONTAINS, value="status")
    assert engine.evaluate_condition(cond2, variables) is True

    # Test regex with named capture groups
    cond_regex = Condition(
        field="content.text",
        operator=ConditionOperator.MATCHES_REGEX,
        value=r"year\s+(?P<report_year>\d{4})"
    )
    assert engine.evaluate_condition(cond_regex, variables) is True
    assert variables.get("report_year") == "2026"

def test_rule_execution_move_and_rename(temp_workspace):
    tmp_dir, db, engine = temp_workspace
    
    source_folder = os.path.join(tmp_dir, "source")
    dest_folder = os.path.join(tmp_dir, "archive")
    os.makedirs(source_folder, exist_ok=True)

    test_file = os.path.join(source_folder, "invoice_450.pdf")
    with open(test_file, "w") as f:
        f.write("Simulated invoice document")

    # Define a rule that moves invoice files into archive folder and prefixes date
    rule = Rule(
        name="Archive Invoices",
        monitored_folders=[source_folder],
        match_mode=MatchMode.ALL,
        conditions=[
            Condition(field="file.extension", operator=ConditionOperator.EQUALS, value="pdf")
        ],
        actions=[
            Action(
                type=ActionType.MOVE,
                destination=dest_folder,
                template="{file.created_year}_{file.name}",
                collision_policy=CollisionPolicy.RENAME_WITH_COUNTER
            )
        ]
    )

    logs = engine.process_file(test_file, rules=[rule])
    assert len(logs) == 1
    assert logs[0].status == LogStatus.SUCCESS

    # Verify file is moved to archive folder
    expected_name = f"{logs[0].destination_path}"
    assert os.path.exists(expected_name)
    assert not os.path.exists(test_file)

    # Verify audit logs in database
    db_logs = db.get_logs()
    assert len(db_logs) >= 1
    assert db_logs[0].rule_name == "Archive Invoices"


def test_lazy_extractor_and_caching(temp_workspace, monkeypatch):
    tmp_dir, db, engine = temp_workspace
    test_file = os.path.join(tmp_dir, "notes.txt")
    with open(test_file, "w") as f:
        f.write("alpha and beta keywords present")

    text_calls = 0
    orig_text_extract = engine.text_extractor.extract

    def counted_text_extract(path: str):
        nonlocal text_calls
        text_calls += 1
        return orig_text_extract(path)

    monkeypatch.setattr(engine.text_extractor, "extract", counted_text_extract)

    rules = [
        # Only checks file.extension -> should NOT invoke TextExtractor
        Rule(
            name="Skip PDFs",
            conditions=[Condition(field="file.extension", operator=ConditionOperator.EQUALS, value="pdf")],
            actions=[Action(type=ActionType.NOTIFY, notification_message="pdf")],
        ),
        # Needs content.text -> invokes TextExtractor once
        Rule(
            name="Match Alpha",
            stop_processing_on_match=False,
            conditions=[Condition(field="content.text", operator=ConditionOperator.CONTAINS, value="alpha")],
            actions=[Action(type=ActionType.NOTIFY, notification_message="alpha")],
        ),
        # Also needs content.text -> must reuse cached variables without re-parsing
        Rule(
            name="Match Beta",
            conditions=[Condition(field="content.text", operator=ConditionOperator.CONTAINS, value="beta")],
            actions=[Action(type=ActionType.NOTIFY, notification_message="beta")],
        ),
    ]

    logs = engine.process_file(test_file, rules=rules)
    assert len(logs) == 2
    assert text_calls == 1


def test_monitored_folders_prefilter_skips_extraction(temp_workspace, monkeypatch):
    tmp_dir, db, engine = temp_workspace
    other_dir = os.path.join(tmp_dir, "other")
    os.makedirs(other_dir, exist_ok=True)
    test_file = os.path.join(tmp_dir, "outside.txt")
    with open(test_file, "w") as f:
        f.write("content")

    sys_calls = 0
    orig_sys_extract = engine.system_extractor.extract

    def counted_sys_extract(path: str):
        nonlocal sys_calls
        sys_calls += 1
        return orig_sys_extract(path)

    monkeypatch.setattr(engine.system_extractor, "extract", counted_sys_extract)

    rule = Rule(
        name="Only Other Folder",
        monitored_folders=[other_dir],
        conditions=[Condition(field="file.extension", operator=ConditionOperator.EQUALS, value="txt")],
        actions=[Action(type=ActionType.NOTIFY, notification_message="ok")],
    )

    logs = engine.process_file(test_file, rules=[rule])
    assert logs == []
    assert sys_calls == 0


def test_database_wal_and_sql_log_purge(temp_workspace):
    tmp_dir, db, _ = temp_workspace

    with db._connection() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    old_entry = AuditLogEntry(
        timestamp=datetime.now(timezone.utc) - timedelta(hours=15),
        rule_id="r1",
        rule_name="Old Rule",
        source_path=os.path.join(tmp_dir, "old.txt"),
        action_type="notify",
        status=LogStatus.SUCCESS,
        details="old",
    )
    fresh_entry = AuditLogEntry(
        timestamp=datetime.now(timezone.utc),
        rule_id="r2",
        rule_name="Fresh Rule",
        source_path=os.path.join(tmp_dir, "fresh.txt"),
        action_type="notify",
        status=LogStatus.SUCCESS,
        details="fresh",
    )

    db.add_log(old_entry)
    db.add_log(fresh_entry)
    db.purge_old_logs(max_age_hours=12)

    remaining = db.get_logs()
    assert len(remaining) == 1
    assert remaining[0].rule_name == "Fresh Rule"
