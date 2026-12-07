import os
import sys
import threading
import subprocess
import secrets
import urllib.parse
import ctypes
from ctypes import wintypes
from typing import List, Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Body, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..core.models import Rule, AuditLogEntry
from ..core.database import Database, get_default_db_path
from ..core.engine import RuleEngine
from ..core.watcher import DirectoryWatcher
from ..core.duplicate_finder import DuplicateFinder

# --- Windows Native Dialog Structures ---
BIF_RETURNONLYFSDIRS = 0x00000001
BIF_NEWDIALOGSTYLE   = 0x00000040

class BROWSEINFOW(ctypes.Structure):
    _fields_ = [
        ("hwndOwner", wintypes.HWND),
        ("pidlRoot", wintypes.LPCVOID),
        ("pszDisplayName", wintypes.LPWSTR),
        ("lpszTitle", wintypes.LPCWSTR),
        ("ulFlags", wintypes.UINT),
        ("lpfn", wintypes.LPCVOID),
        ("lParam", wintypes.LPARAM),
        ("iImage", wintypes.INT)
    ]

class OPENFILENAMEW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", wintypes.DWORD),
        ("hwndOwner", wintypes.HWND),
        ("hInstance", wintypes.HINSTANCE),
        ("lpstrFilter", wintypes.LPCWSTR),
        ("lpstrCustomFilter", wintypes.LPWSTR),
        ("nMaxCustFilter", wintypes.DWORD),
        ("nFilterIndex", wintypes.DWORD),
        ("lpstrFile", wintypes.LPWSTR),
        ("nMaxFile", wintypes.DWORD),
        ("lpstrFileTitle", wintypes.LPWSTR),
        ("nMaxFileTitle", wintypes.DWORD),
        ("lpstrInitialDir", wintypes.LPCWSTR),
        ("lpstrTitle", wintypes.LPCWSTR),
        ("Flags", wintypes.DWORD),
        ("nFileOffset", wintypes.WORD),
        ("nFileExtension", wintypes.WORD),
        ("lpstrDefExt", wintypes.LPCWSTR),
        ("lCustData", wintypes.LPARAM),
        ("lpfnHook", wintypes.LPCVOID),
        ("lpTemplateName", wintypes.LPCWSTR),
        ("pvReserved", wintypes.LPVOID),
        ("dwReserved", wintypes.DWORD),
        ("FlagsEx", wintypes.DWORD),
    ]

app = FastAPI(title="FileFlow Automation Engine", version="1.0.4")

_duplicate_scan_lock = threading.Lock()

def _is_restricted_dir(path: str) -> bool:
    real_path = os.path.abspath(os.path.realpath(path))
    # Block filesystem drive roots (e.g. C:\) from recursive scans/watches
    drive, tail = os.path.splitdrive(real_path)
    if tail in ("", "\\", "/"):
        return True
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

# Security: Per-session API Authentication Token
API_TOKEN: Optional[str] = None

def get_or_create_api_token() -> str:
    global API_TOKEN
    if not API_TOKEN:
        env_token = os.environ.get("FILEFLOW_API_TOKEN")
        if env_token:
            API_TOKEN = env_token
        else:
            API_TOKEN = secrets.token_hex(32)
    return API_TOKEN

def set_api_token(token: str):
    global API_TOKEN
    API_TOKEN = token

# Restrict CORS to localhost/127.0.0.1 (any port) to prevent web-to-host attacks from remote sites
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Enforce Host header validation (DNS rebinding protection), security headers, and API token auth
class TokenAuthMiddleware(BaseHTTPMiddleware):
    ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", "testserver"}

    async def dispatch(self, request: Request, call_next):
        host_header = (request.headers.get("host") or "").split(":")[0].lower()
        if host_header and host_header not in self.ALLOWED_HOSTS:
            return JSONResponse(
                status_code=403,
                content={"detail": "Forbidden: Invalid Host header"}
            )

        path = request.url.path
        if path.startswith("/api/") and os.environ.get("FILEFLOW_DISABLE_AUTH") != "1" and request.method != "OPTIONS":
            expected_token = get_or_create_api_token()
            token = request.headers.get("X-FileFlow-Token") or request.headers.get("X-API-Token")

            if not token or not secrets.compare_digest(token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Unauthorized: Invalid or missing API token"}
                )

        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

app.add_middleware(TokenAuthMiddleware)

db = Database(get_default_db_path())
engine = RuleEngine(db)
watcher = DirectoryWatcher(engine)

@app.on_event("startup")
def startup_event():
    # Sync folders from DB into watcher
    folders = db.get_monitored_folders()
    for f in folders:
        watcher.watch_folder(f["path"], f["recursive"])
    watcher.start()

@app.on_event("shutdown")
def shutdown_event():
    watcher.stop()

# --- Native Folder & File Picker API ---
BIF_EDITBOX = 0x00000010

@app.post("/api/browse-folder")
def browse_folder():
    """Opens a native Windows folder picker dialog."""
    try:
        ctypes.windll.ole32.OleInitialize(None)
        try:
            bi = BROWSEINFOW()
            bi.hwndOwner = 0
            bi.lpszTitle = "Select Origin / Watched Folder"
            bi.ulFlags = BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE | BIF_EDITBOX

            pidl = ctypes.windll.shell32.SHBrowseForFolderW(ctypes.byref(bi))
            if pidl:
                buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
                success = ctypes.windll.shell32.SHGetPathFromIDListW(pidl, buf)
                ctypes.windll.ole32.CoTaskMemFree(pidl)
                if success and buf.value:
                    return {"path": os.path.normpath(buf.value)}
            return {"path": ""}
        finally:
            ctypes.windll.ole32.OleUninitialize()
    except Exception as e:
        print(f"browse_folder error: {e}")
        return {"path": "", "error": "Failed to open folder dialog"}

@app.post("/api/browse-file")
def browse_file():
    """Opens a native Windows file picker dialog."""
    try:
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.hwndOwner = 0
        buf = ctypes.create_unicode_buffer(1024)
        ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
        ofn.nMaxFile = 1024
        ofn.lpstrTitle = "Select File to Test"
        ofn.Flags = 0x00080000 | 0x00001000 | 0x00000800  # OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST

        if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            if buf.value:
                return {"path": os.path.normpath(buf.value)}
        return {"path": ""}
    except Exception as e:
        print(f"browse_file error: {e}")
        return {"path": "", "error": "Failed to open file dialog"}

# --- Duplicate Finder API ---
class DuplicateScanRequest(BaseModel):
    folder_path: str
    recursive: bool = True
    verify_binary: bool = False

class DuplicateDeleteRequest(BaseModel):
    file_path: str
    recycle: bool = True

@app.post("/api/duplicates/scan")
def scan_duplicates(req: DuplicateScanRequest):
    if not os.path.exists(req.folder_path) or not os.path.isdir(req.folder_path):
        raise HTTPException(status_code=400, detail="Folder does not exist or is not a directory")
    if _is_restricted_dir(req.folder_path):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot scan restricted system directory or drive root")

    if not _duplicate_scan_lock.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="A duplicate scan is already in progress")

    try:
        results = DuplicateFinder.scan_folder(req.folder_path, req.recursive, verify_binary=req.verify_binary)
        total_wasted = sum(group["size_bytes"] * (group["count"] - 1) for group in results)

        return {
            "folder": req.folder_path,
            "duplicate_groups": results,
            "total_groups": len(results),
            "total_wasted_bytes": total_wasted,
            "total_wasted_formatted": DuplicateFinder._format_size(total_wasted)
        }
    finally:
        _duplicate_scan_lock.release()

@app.post("/api/duplicates/delete")
def delete_duplicate(req: DuplicateDeleteRequest):
    if not os.path.exists(req.file_path) or not os.path.isfile(req.file_path):
        raise HTTPException(status_code=400, detail="File does not exist or is not a regular file")

    real_file = os.path.abspath(os.path.realpath(req.file_path))
    is_scanned = DuplicateFinder.is_known_duplicate(real_file)

    # Allow if discovered during duplicate scan or if inside a configured monitored folder
    in_monitored_folder = False
    monitored = db.get_monitored_folders()
    for f in monitored:
        f_path = os.path.abspath(os.path.realpath(f["path"]))
        try:
            if os.path.commonpath([f_path, real_file]) == f_path:
                in_monitored_folder = True
                break
        except ValueError:
            continue

    if not is_scanned and not in_monitored_folder:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Cannot delete file outside scanned duplicate results or monitored folders"
        )

    success = DuplicateFinder.delete_file(req.file_path, req.recycle)
    if not success:
        raise HTTPException(status_code=500, detail="Could not delete or recycle file")
    return {"success": True, "path": req.file_path}

# --- Rules API ---
@app.get("/api/rules", response_model=List[Rule])
def list_rules():
    return db.get_rules()

@app.post("/api/rules", response_model=Rule)
def create_or_update_rule(rule: Rule):
    saved = db.save_rule(rule)
    # Automatically register any origin/monitored folders specified in this rule
    for folder in rule.monitored_folders:
        clean_folder = os.path.normpath(folder.strip())
        if clean_folder and os.path.exists(clean_folder):
            db.add_monitored_folder(clean_folder, recursive=False)
            watcher.watch_folder(clean_folder, recursive=False)

    # Auto-scan: Automatically scan and organize existing files in the rule's origin folders
    def autoscan_folders(folder_paths: List[str]):
        try:
            for folder in folder_paths:
                clean_f = os.path.normpath(folder.strip())
                if clean_f and os.path.exists(clean_f):
                    for root, _, files in os.walk(clean_f):
                        for f in files:
                            full_p = os.path.join(root, f)
                            watcher.process_file(full_p)
        except Exception as e:
            print(f"[AUTOSCAN ERROR] {e}")

    if rule.enabled and rule.monitored_folders:
        threading.Thread(target=autoscan_folders, args=(list(rule.monitored_folders),), daemon=True).start()

    return saved

@app.delete("/api/rules/{rule_id}")
def delete_rule(rule_id: str):
    if not db.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"success": True}

@app.patch("/api/rules/{rule_id}/toggle")
def toggle_rule(rule_id: str):
    rule = db.get_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    rule.enabled = not rule.enabled
    db.save_rule(rule)
    return {"success": True, "enabled": rule.enabled}

# --- Monitored Folders API ---
class FolderRequest(BaseModel):
    path: str
    recursive: bool = False

@app.get("/api/folders")
def list_folders():
    return db.get_monitored_folders()

@app.post("/api/folders")
def add_folder(req: FolderRequest):
    if not os.path.exists(req.path) or not os.path.isdir(req.path):
        raise HTTPException(status_code=400, detail="Directory path does not exist")
    if _is_restricted_dir(req.path):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot monitor restricted system directory or drive root")
    db.add_monitored_folder(req.path, req.recursive)
    watcher.watch_folder(req.path, req.recursive)
    return {"success": True}

@app.delete("/api/folders")
def remove_folder(path: str):
    success = db.remove_monitored_folder(path)
    watcher.unwatch_folder(path)
    return {"success": success}

# --- App Update & System Helpers ---
class OpenUrlRequest(BaseModel):
    url: str

@app.get("/api/app/update")
def get_update_status(force: bool = False):
    from ..core.updater import check_for_updates
    return check_for_updates(force=force)

@app.post("/api/open-external")
def open_external_url(req: OpenUrlRequest):
    raw_url = req.url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in raw_url):
        raise HTTPException(status_code=400, detail="Invalid URL format")
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only HTTP and HTTPS URLs are allowed")
    if not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid URL format: missing host")
    hostname = (parsed.hostname or "").lower()
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise HTTPException(status_code=400, detail="Loopback URLs are not allowed")

    import webbrowser
    webbrowser.open(raw_url)
    return {"success": True}

# --- Activity Logs ---
@app.get("/api/logs", response_model=List[AuditLogEntry])
def get_logs(limit: int = Query(100, ge=1, le=1000)):
    return db.get_logs(limit)

@app.delete("/api/logs")
def clear_logs():
    db.clear_logs()
    return {"status": "cleared"}

# --- Test / Simulation Playground ---
class TestFileRequest(BaseModel):
    file_path: str
    rule_id: Optional[str] = None

@app.post("/api/test-file")
def test_file(req: TestFileRequest):
    if not os.path.exists(req.file_path) or not os.path.isfile(req.file_path):
        raise HTTPException(status_code=400, detail="File does not exist or is not a regular file")
    if _is_restricted_dir(os.path.dirname(req.file_path)):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot inspect files in restricted system directory")

    variables = engine.extract_variables(req.file_path)
    rules = [db.get_rule(req.rule_id)] if req.rule_id else db.get_rules()
    
    matches = []
    for r in rules:
        if r:
            matched = engine.matches_rule(r, dict(variables))
            matches.append({
                "rule_id": r.id,
                "rule_name": r.name,
                "matched": matched,
                "actions": [a.model_dump() for a in r.actions] if matched else []
            })

    return {
        "file": req.file_path,
        "variables": variables,
        "evaluations": matches
    }

# --- Manual Scan Trigger ---
@app.post("/api/scan")
def trigger_scan():
    folders = db.get_monitored_folders()
    folder_set = {os.path.normpath(f["path"]).lower(): (f["path"], f.get("recursive", False)) for f in folders}
    
    # Also include any folders configured on enabled rules for this scan run
    rules = db.get_rules(enabled_only=True)
    for r in rules:
        for mf in r.monitored_folders:
            clean = os.path.normpath(mf.strip())
            if clean and os.path.exists(clean) and clean.lower() not in folder_set:
                folder_set[clean.lower()] = (clean, False)

    total_processed = 0
    for key, (folder_path, recursive) in folder_set.items():
        if os.path.exists(folder_path):
            for root, _, files in os.walk(folder_path):
                for file in files:
                    full_p = os.path.join(root, file)
                    watcher.process_file(full_p)
                    total_processed += 1
                if not recursive:
                    break
    return {"success": True, "files_scanned": total_processed}

# --- Static Frontend Serving for Desktop Distribution ---
def get_dist_dir():
    # 1. PyInstaller frozen environment
    if getattr(sys, 'frozen', False):
        if hasattr(sys, '_MEIPASS'):
            p = os.path.join(sys._MEIPASS, "frontend", "dist")
            if os.path.exists(p):
                return p
        exe_dir = os.path.dirname(sys.executable)
        p = os.path.join(exe_dir, "_internal", "frontend", "dist")
        if os.path.exists(p):
            return p
        p = os.path.join(exe_dir, "frontend", "dist")
        if os.path.exists(p):
            return p

    # 2. Source development environment: walk up to find 'frontend/dist'
    curr = os.path.abspath(os.path.dirname(__file__))
    for _ in range(5):
        candidate = os.path.join(curr, "frontend", "dist")
        if os.path.exists(candidate) and os.path.isfile(os.path.join(candidate, "index.html")):
            return candidate
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return None

dist_dir = get_dist_dir()
if dist_dir and os.path.exists(dist_dir):
    assets_dir = os.path.join(dist_dir, "assets")
    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        if not dist_dir:
            raise HTTPException(status_code=404, detail="Frontend distribution not found")

        real_dist = os.path.realpath(dist_dir)
        clean_path = full_path.lstrip("/\\")
        target = os.path.realpath(os.path.join(real_dist, clean_path))

        # Enforce strict path canonicalization to prevent path traversal
        try:
            is_subpath = os.path.commonpath([real_dist, target]) == real_dist
        except ValueError:
            is_subpath = False

        if full_path and is_subpath and os.path.isfile(target):
            return FileResponse(target)

        # Fallback to index.html for client-side single page app routing
        index_file = os.path.join(real_dist, "index.html")
        if os.path.isfile(index_file):
            return FileResponse(index_file)
        raise HTTPException(status_code=404, detail="index.html not found")
