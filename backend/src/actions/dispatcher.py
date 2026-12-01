import os
import re
import sys
import shutil
import shlex
import subprocess
import zipfile
from typing import Dict, Any, Optional, Tuple, List
from ..core.models import Action, ActionType, CollisionPolicy, AuditLogEntry, LogStatus

CMD_BUILTINS = {"echo", "dir", "type", "copy", "del", "move", "mkdir", "rmdir", "cls", "ren", "rename"}
CMD_META_CHARS = set('&|<>^()%!\r\n\x00')
INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

def _is_restricted_system_path(path: str) -> bool:
    real_path = os.path.abspath(os.path.realpath(path))
    restricted_roots = []
    for env_var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(env_var)
        if val:
            restricted_roots.append(val)
    app_data = os.environ.get("APPDATA")
    if app_data:
        restricted_roots.append(os.path.join(app_data, "FileFlowData"))
    for root in restricted_roots:
        try:
            abs_root = os.path.abspath(os.path.realpath(root))
            if os.path.commonpath([abs_root, real_path]) == abs_root:
                return True
        except ValueError:
            continue
    return False

class ActionDispatcher:
    @staticmethod
    def resolve_template(template_str: str, variables: Dict[str, Any], sanitize_path_tokens: bool = False) -> str:
        if not template_str:
            return ""

        def _replace(match: re.Match) -> str:
            key = match.group(1)
            if key not in variables:
                return match.group(0)
            val = str(variables[key])
            if sanitize_path_tokens:
                val = val.replace("..", "_").replace("/", "_").replace("\\", "_").replace(":", "_").replace("\x00", "")
            return val

        return re.sub(r"\{([^{}]+)\}", _replace, template_str)

    @staticmethod
    def sanitize_filename(filename: str) -> str:
        """Sanitize a filename so it cannot contain path separators, traversal, or illegal chars."""
        base = os.path.basename(filename.replace("\\", "/"))
        base = base.replace("..", "_")
        base = INVALID_FILENAME_CHARS_RE.sub("_", base).strip(" .")
        return base

    @staticmethod
    def ensure_within_dir(base_dir: str, target_path: str) -> str:
        abs_base = os.path.abspath(os.path.realpath(base_dir))
        abs_target = os.path.abspath(os.path.realpath(target_path))
        try:
            if os.path.commonpath([abs_base, abs_target]) != abs_base:
                raise ValueError(f"Path traversal blocked: {target_path} escapes {base_dir}")
        except ValueError as e:
            raise ValueError(f"Path traversal blocked: {target_path} escapes {base_dir}") from e
        return os.path.join(os.path.abspath(base_dir), os.path.basename(abs_target))

    @staticmethod
    def get_unique_path(target_path: str) -> str:
        if not os.path.exists(target_path):
            return target_path
        
        dirname = os.path.dirname(target_path)
        base = os.path.basename(target_path)
        stem, ext = os.path.splitext(base)
        counter = 1

        while True:
            candidate = os.path.join(dirname, f"{stem} ({counter}){ext}")
            if not os.path.exists(candidate):
                return candidate
            counter += 1

    @classmethod
    def execute(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        """
        Executes an action on source_path using resolved variables.
        Returns: (LogStatus, destination_path, details_message)
        """
        if not os.path.exists(source_path):
            return LogStatus.FAILED, None, f"Source file does not exist: {source_path}"

        try:
            if action.type == ActionType.MOVE:
                return cls._execute_move(action, source_path, variables)
            elif action.type == ActionType.COPY:
                return cls._execute_copy(action, source_path, variables)
            elif action.type == ActionType.RENAME:
                return cls._execute_rename(action, source_path, variables)
            elif action.type == ActionType.RECYCLE:
                return cls._execute_recycle(source_path)
            elif action.type == ActionType.DELETE:
                return cls._execute_delete(source_path)
            elif action.type == ActionType.ZIP:
                return cls._execute_zip(action, source_path, variables)
            elif action.type == ActionType.RUN_COMMAND:
                return cls._execute_command(action, source_path, variables)
            elif action.type == ActionType.NOTIFY:
                return cls._execute_notify(action, variables)
            else:
                return LogStatus.FAILED, None, f"Unsupported action type: {action.type}"
        except Exception as e:
            return LogStatus.FAILED, None, f"Action execution error: {str(e)}"

    @classmethod
    def _execute_move(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        dest_dir = cls.resolve_template(action.destination or "", variables, sanitize_path_tokens=True)
        if not dest_dir:
            return LogStatus.FAILED, None, "Move destination directory not specified"
        
        dest_dir = os.path.abspath(dest_dir)
        if _is_restricted_system_path(dest_dir):
            return LogStatus.FAILED, None, "Blocked: Cannot move files into restricted system directory"
        os.makedirs(dest_dir, exist_ok=True)

        filename = os.path.basename(source_path)
        if action.template:
            filename = cls.sanitize_filename(cls.resolve_template(action.template, variables))
            if not filename:
                return LogStatus.FAILED, None, "Invalid target filename"
            # Ensure extension is preserved if template didn't specify one
            orig_ext = os.path.splitext(source_path)[1]
            if not os.path.splitext(filename)[1] and orig_ext:
                filename = filename + orig_ext

        target_file = cls.ensure_within_dir(dest_dir, os.path.join(dest_dir, filename))

        # Handle collision
        if os.path.exists(target_file):
            if action.collision_policy == CollisionPolicy.SKIP:
                return LogStatus.SKIPPED, target_file, "Destination file already exists, skipped by policy"
            elif action.collision_policy == CollisionPolicy.RENAME_WITH_COUNTER:
                target_file = cls.get_unique_path(target_file)
            elif action.collision_policy == CollisionPolicy.OVERWRITE:
                try:
                    os.remove(target_file)
                except Exception:
                    pass

        shutil.move(source_path, target_file)
        return LogStatus.SUCCESS, target_file, f"Moved to {target_file}"

    @classmethod
    def _execute_copy(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        dest_dir = cls.resolve_template(action.destination or "", variables, sanitize_path_tokens=True)
        if not dest_dir:
            return LogStatus.FAILED, None, "Copy destination directory not specified"

        dest_dir = os.path.abspath(dest_dir)
        if _is_restricted_system_path(dest_dir):
            return LogStatus.FAILED, None, "Blocked: Cannot copy files into restricted system directory"
        os.makedirs(dest_dir, exist_ok=True)

        filename = os.path.basename(source_path)
        if action.template:
            filename = cls.sanitize_filename(cls.resolve_template(action.template, variables))
            if not filename:
                return LogStatus.FAILED, None, "Invalid target filename"
            orig_ext = os.path.splitext(source_path)[1]
            if not os.path.splitext(filename)[1] and orig_ext:
                filename = filename + orig_ext

        target_file = cls.ensure_within_dir(dest_dir, os.path.join(dest_dir, filename))

        if os.path.exists(target_file):
            if action.collision_policy == CollisionPolicy.SKIP:
                return LogStatus.SKIPPED, target_file, "Destination file already exists, skipped by policy"
            elif action.collision_policy == CollisionPolicy.RENAME_WITH_COUNTER:
                target_file = cls.get_unique_path(target_file)

        shutil.copy2(source_path, target_file)
        return LogStatus.SUCCESS, target_file, f"Copied to {target_file}"

    @classmethod
    def _execute_rename(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        if not action.template:
            return LogStatus.FAILED, None, "Rename template not specified"

        dest_dir = os.path.dirname(os.path.abspath(source_path))
        new_name = cls.sanitize_filename(cls.resolve_template(action.template, variables))
        if not new_name:
            return LogStatus.FAILED, None, "Invalid target filename"
        orig_ext = os.path.splitext(source_path)[1]
        if not os.path.splitext(new_name)[1] and orig_ext:
            new_name = new_name + orig_ext

        target_file = cls.ensure_within_dir(dest_dir, os.path.join(dest_dir, new_name))
        if target_file == source_path:
            return LogStatus.SKIPPED, source_path, "Filename unchanged"

        if os.path.exists(target_file):
            if action.collision_policy == CollisionPolicy.SKIP:
                return LogStatus.SKIPPED, target_file, "Target filename already exists"
            elif action.collision_policy == CollisionPolicy.RENAME_WITH_COUNTER:
                target_file = cls.get_unique_path(target_file)

        os.rename(source_path, target_file)
        return LogStatus.SUCCESS, target_file, f"Renamed to {os.path.basename(target_file)}"

    @classmethod
    def _execute_recycle(cls, source_path: str) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        from send2trash import send2trash
        send2trash(source_path)
        return LogStatus.SUCCESS, None, f"Sent {os.path.basename(source_path)} to Recycle Bin"

    @classmethod
    def _execute_delete(cls, source_path: str) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        os.remove(source_path)
        return LogStatus.SUCCESS, None, f"Permanently deleted {os.path.basename(source_path)}"

    @classmethod
    def _execute_zip(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        dest_dir = cls.resolve_template(action.destination or os.path.dirname(source_path), variables, sanitize_path_tokens=True)
        dest_dir = os.path.abspath(dest_dir)
        if _is_restricted_system_path(dest_dir):
            return LogStatus.FAILED, None, "Blocked: Cannot archive files into restricted system directory"
        os.makedirs(dest_dir, exist_ok=True)
        
        stem = cls.sanitize_filename(str(variables.get("file.stem", "archive"))) or "archive"
        zip_path = cls.ensure_within_dir(dest_dir, os.path.join(dest_dir, f"{stem}.zip"))
        
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            zipf.write(source_path, arcname=os.path.basename(source_path))

        return LogStatus.SUCCESS, zip_path, f"Archived to {zip_path}"

    @classmethod
    def _execute_command(cls, action: Action, source_path: str, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        if not action.command or not action.command.strip():
            return LogStatus.FAILED, None, "No command specified"

        raw_cmd = action.command.strip()
        try:
            # Tokenize command line arguments safely without shell interpretation
            tokens = shlex.split(raw_cmd, posix=False)
        except Exception:
            tokens = raw_cmd.split()

        if not tokens:
            return LogStatus.FAILED, None, "Empty command"

        # Safely resolve template variables token by token to prevent shell metacharacter injection
        resolved_args: List[str] = []
        for token in tokens:
            unquoted = token
            if (token.startswith('"') and token.endswith('"')) or (token.startswith("'") and token.endswith("'")):
                unquoted = token[1:-1]
            resolved = cls.resolve_template(unquoted, variables)
            if "\x00" in resolved or "\r" in resolved or "\n" in resolved:
                return LogStatus.FAILED, None, "Blocked: Command argument contains invalid control characters"
            resolved_args.append(resolved)

        # On Windows, wrap cmd builtins safely: block shell metacharacters to prevent command injection via cmd.exe /c
        if sys.platform == "win32" and resolved_args and resolved_args[0].lower() in CMD_BUILTINS:
            for arg in resolved_args[1:]:
                if any(ch in CMD_META_CHARS for ch in arg):
                    return LogStatus.FAILED, None, "Blocked: Shell metacharacters are not allowed in builtin command arguments"
            resolved_args = ["cmd.exe", "/c"] + resolved_args

        cmd_repr = " ".join(resolved_args)
        try:
            proc = subprocess.run(
                resolved_args,
                shell=False,
                capture_output=True,
                text=True,
                timeout=30
            )
            if proc.returncode == 0:
                return LogStatus.SUCCESS, None, f"Executed command: {cmd_repr}"
            else:
                return LogStatus.FAILED, None, f"Command exited with error ({proc.returncode}): {proc.stderr.strip()}"
        except subprocess.TimeoutExpired:
            return LogStatus.FAILED, None, f"Command timed out after 30 seconds: {cmd_repr}"
        except FileNotFoundError:
            return LogStatus.FAILED, None, f"Command executable not found: {resolved_args[0]}"
        except Exception as e:
            return LogStatus.FAILED, None, f"Command execution error: {str(e)}"

    @classmethod
    def _execute_notify(cls, action: Action, variables: Dict[str, Any]) -> Tuple[LogStatus, Optional[str], Optional[str]]:
        title = cls.resolve_template(action.notification_title or "FileFlow Alert", variables)
        msg = cls.resolve_template(action.notification_message or "A rule was triggered.", variables)
        # Windows toast or console notification
        print(f"[NOTIFICATION] {title}: {msg}")
        return LogStatus.SUCCESS, None, f"Notification sent: {title} - {msg}"
