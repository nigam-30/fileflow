import os
import re
from functools import lru_cache
from typing import List, Dict, Any, Optional, Set
from datetime import datetime, timedelta
from .models import Rule, Condition, ConditionOperator, MatchMode, Action, ActionType, AuditLogEntry, LogStatus
from .database import Database
from ..extractors.system_extractor import SystemExtractor
from ..extractors.text_extractor import TextExtractor
from ..extractors.pdf_extractor import PdfExtractor
from ..extractors.media_extractor import MediaExtractor
from ..actions.dispatcher import ActionDispatcher

# System-reserved variable keys that cannot be overwritten by dynamic regex capture groups
RESERVED_VARIABLE_KEYS = {
    "file.name", "file.stem", "file.extension", "file.size_bytes", "file.size_formatted",
    "file.created_date", "file.created_year", "file.created_month", "file.created_day",
    "file.modified_date", "file.directory", "file.path",
    "content.text", "content.snippet", "content.word_count", "content.line_count",
    "pdf.title", "pdf.author", "pdf.subject", "pdf.creator", "pdf.page_count", "pdf.created_date",
    "image.width", "image.height", "image.camera_make", "image.camera_model", "image.date_taken",
    "image.iso", "image.format"
}

TEMPLATE_TOKEN_RE = re.compile(r"\{([^{}]+)\}")


@lru_cache(maxsize=256)
def _compile_regex(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


class RuleEngine:
    def __init__(self, db: Database):
        self.db = db
        self.system_extractor = SystemExtractor()
        self.text_extractor = TextExtractor()
        self.pdf_extractor = PdfExtractor()
        self.media_extractor = MediaExtractor()
        self.extractors = [
            self.system_extractor,
            self.text_extractor,
            self.pdf_extractor,
            self.media_extractor
        ]

    def _get_required_extractors(self, rule: Rule) -> List[Any]:
        """Returns only the extractors whose fields are referenced by the rule."""
        referenced: Set[str] = {c.field for c in rule.conditions if c.field}
        for action in rule.actions:
            for attr in (
                action.destination,
                action.template,
                action.command,
                action.notification_title,
                action.notification_message,
            ):
                if attr:
                    referenced.update(TEMPLATE_TOKEN_RE.findall(attr))

        extractors: List[Any] = [self.system_extractor]
        if any(f.startswith(("content.", "pdf.")) for f in referenced):
            extractors.append(self.text_extractor)
            extractors.append(self.pdf_extractor)
        if any(f.startswith("image.") for f in referenced):
            extractors.append(self.media_extractor)
        return extractors

    @staticmethod
    def _matches_monitored_folders(rule: Rule, parent_dir: str) -> bool:
        if not rule.monitored_folders:
            return True
        file_dir = os.path.normpath(parent_dir).lower()
        for folder in rule.monitored_folders:
            norm_f = os.path.normpath(folder).lower()
            if file_dir == norm_f or file_dir.startswith(norm_f + os.sep):
                return True
        return False

    def extract_variables(self, file_path: str) -> Dict[str, Any]:
        variables: Dict[str, Any] = {}
        for extractor in self.extractors:
            if extractor.can_handle(file_path):
                data = extractor.extract(file_path)
                variables.update(data)
        return variables

    def evaluate_condition(self, condition: Condition, variables: Dict[str, Any]) -> bool:
        field_val = variables.get(condition.field)
        target_val = condition.value

        # Field missing or null
        if field_val is None:
            return False

        op = condition.operator

        if op == ConditionOperator.EQUALS:
            return str(field_val).lower() == str(target_val).lower()

        elif op == ConditionOperator.NOT_EQUALS:
            return str(field_val).lower() != str(target_val).lower()

        elif op == ConditionOperator.CONTAINS:
            return str(target_val).lower() in str(field_val).lower()

        elif op == ConditionOperator.NOT_CONTAINS:
            return str(target_val).lower() not in str(field_val).lower()

        elif op == ConditionOperator.STARTS_WITH:
            return str(field_val).lower().startswith(str(target_val).lower())

        elif op == ConditionOperator.ENDS_WITH:
            return str(field_val).lower().endswith(str(target_val).lower())

        elif op == ConditionOperator.GREATER_THAN:
            try:
                return float(field_val) > float(target_val)
            except (ValueError, TypeError):
                return False

        elif op == ConditionOperator.LESS_THAN:
            try:
                return float(field_val) < float(target_val)
            except (ValueError, TypeError):
                return False

        elif op == ConditionOperator.MATCHES_REGEX:
            try:
                target_str = str(target_val)
                # Cap regex pattern length and reject nested quantifiers to mitigate ReDoS
                if len(target_str) > 1000 or re.search(r'\([^)]*[+*][^)]*\)[+*?{]', target_str):
                    return False
                # Limit evaluated text length to first 64 KB to mitigate ReDoS
                field_str = str(field_val)[:65536]
                match = _compile_regex(target_str).search(field_str)
                if match:
                    # Save any named capture groups as dynamic variables safely!
                    groupdict = match.groupdict()
                    for k, v in groupdict.items():
                        if not re.match(r'^[a-zA-Z0-9_]+$', k):
                            continue
                        is_reserved = (
                            k in RESERVED_VARIABLE_KEYS
                            or any(k.startswith(p) for p in ("file.", "content.", "pdf.", "image.", "system.", "date."))
                        )
                        if not is_reserved and k not in variables:
                            variables[k] = v
                        # Provide explicit custom namespace for unambiguous referencing
                        variables[f"custom.{k}"] = v
                    return True
                return False
            except (re.error, TimeoutError):
                return False

        elif op == ConditionOperator.BEFORE:
            try:
                dt_field = datetime.fromisoformat(str(field_val))
                dt_target = datetime.fromisoformat(str(target_val))
                return dt_field < dt_target
            except Exception:
                return False

        elif op == ConditionOperator.AFTER:
            try:
                dt_field = datetime.fromisoformat(str(field_val))
                dt_target = datetime.fromisoformat(str(target_val))
                return dt_field > dt_target
            except Exception:
                return False

        elif op == ConditionOperator.IN_LAST_DAYS:
            try:
                days = float(target_val)
                dt_field = datetime.fromisoformat(str(field_val))
                return dt_field >= (datetime.now() - timedelta(days=days))
            except Exception:
                return False

        return False

    def matches_rule(self, rule: Rule, variables: Dict[str, Any]) -> bool:
        if not rule.enabled:
            return False

        # Filter by monitored folders if specified
        if not self._matches_monitored_folders(rule, variables.get("file.parent_path", "")):
            return False

        if not rule.conditions:
            return True  # A rule with no conditions matches all files

        results = [self.evaluate_condition(c, variables) for c in rule.conditions]

        if rule.match_mode == MatchMode.ALL:
            return all(results)
        else:
            return any(results)

    def process_file(self, file_path: str, rules: Optional[List[Rule]] = None) -> List[AuditLogEntry]:
        if not os.path.exists(file_path):
            return []

        if rules is None:
            rules = self.db.get_rules(enabled_only=True)

        current_path = os.path.abspath(file_path)
        stat = os.stat(current_path)
        mtime = stat.st_mtime
        logs: List[AuditLogEntry] = []

        # Cache extracted metadata per path across rules to avoid re-parsing files
        cached_vars: Dict[str, Any] = {}
        ran_extractors: Set[type] = set()

        for rule in rules:
            if not rule.enabled:
                continue

            if not os.path.exists(current_path):
                break

            # Pre-filter by monitored folders before extraction or DB lookups
            if not self._matches_monitored_folders(rule, os.path.dirname(current_path)):
                continue

            # Avoid re-processing the same file modification with the same rule
            if self.db.is_recently_processed(current_path, mtime, rule.id):
                continue

            # Lazily extract and cache only the extractors required by this rule
            for extractor in self._get_required_extractors(rule):
                ext_type = type(extractor)
                if ext_type not in ran_extractors:
                    if extractor.can_handle(current_path):
                        cached_vars.update(extractor.extract(current_path))
                    ran_extractors.add(ext_type)

            # Clone cached variables per rule so regex capture groups stay isolated
            variables = dict(cached_vars)

            if self.matches_rule(rule, variables):
                # Execute actions in sequence
                for action in rule.actions:
                    status, dest_path, details = ActionDispatcher.execute(action, current_path, variables)
                    
                    log_entry = AuditLogEntry(
                        rule_id=rule.id,
                        rule_name=rule.name,
                        source_path=current_path,
                        destination_path=dest_path,
                        action_type=action.type.value,
                        status=status,
                        details=details
                    )
                    self.db.add_log(log_entry)
                    logs.append(log_entry)

                    # Update current path if moved or renamed and invalidate path cache
                    if dest_path and status == LogStatus.SUCCESS and action.type in [ActionType.MOVE, ActionType.RENAME]:
                        current_path = dest_path
                        if os.path.exists(current_path):
                            mtime = os.stat(current_path).st_mtime
                        cached_vars.clear()
                        ran_extractors.clear()

                    # If file deleted or recycled, stop remaining actions
                    if not os.path.exists(current_path):
                        break

                # Mark file as processed by this rule
                self.db.mark_processed(current_path, mtime, rule.id)

                if rule.stop_processing_on_match:
                    break

        return logs
