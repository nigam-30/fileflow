import os
import hashlib
from typing import List, Dict, Any, Optional, Set
from concurrent.futures import ThreadPoolExecutor
from send2trash import send2trash
from .memory import trim_memory

IGNORE_DIRS = {
    '.git', '.svn', '.hg', 'node_modules', '__pycache__', 
    '.pytest_cache', '$recycle.bin', 'system volume information',
    '.vscode', '.idea'
}

class DuplicateFinder:
    _scanned_duplicates: Set[str] = set()

    @classmethod
    def record_scanned_duplicates(cls, file_paths: List[str]):
        for p in file_paths:
            try:
                cls._scanned_duplicates.add(os.path.abspath(os.path.realpath(p)).lower())
            except Exception:
                pass

    @classmethod
    def is_known_duplicate(cls, file_path: str) -> bool:
        try:
            normalized = os.path.abspath(os.path.realpath(file_path)).lower()
            return normalized in cls._scanned_duplicates
        except Exception:
            return False

    @classmethod
    def unrecord_duplicate(cls, file_path: str):
        try:
            normalized = os.path.abspath(os.path.realpath(file_path)).lower()
            cls._scanned_duplicates.discard(normalized)
        except Exception:
            pass
    @staticmethod
    def get_dual_sample_hash(filepath: str, sample_size: int = 8192) -> Optional[str]:
        """
        Fast Stage-2 filter: Read the first 8 KB and last 8 KB of the file.
        Files of identical size almost always differ at the head (header/metadata)
        or the tail (content/footer). This eliminates 99.9% of non-duplicates in microseconds
        without having to read megabytes or gigabytes of file payload.
        """
        try:
            size = os.path.getsize(filepath)
            hasher = hashlib.md5()
            with open(filepath, 'rb') as f:
                head = f.read(sample_size)
                hasher.update(head)
                if size > sample_size * 2:
                    f.seek(size - sample_size)
                    tail = f.read(sample_size)
                    hasher.update(tail)
            return hasher.hexdigest()
        except (IOError, OSError, PermissionError):
            return None

    @staticmethod
    def get_file_hash(filepath: str, chunk_size: int = 262144) -> Optional[str]:
        """
        Full Stage-3 cryptographic verification: Compute complete SHA-256 hash.
        Uses an optimized 256 KB buffer for high-throughput disk reads.
        """
        hasher = hashlib.sha256()
        try:
            with open(filepath, 'rb') as f:
                while chunk := f.read(chunk_size):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except (IOError, OSError, PermissionError):
            return None

    @staticmethod
    def verify_byte_for_byte(file1: str, file2: str, chunk_size: int = 262144) -> bool:
        """
        Stage-4 Bit-for-Bit binary verification (as used by fdupes / jdupes).
        Guarantees 100% identical data with zero hash collision risk.
        """
        try:
            with open(file1, 'rb') as f1, open(file2, 'rb') as f2:
                while True:
                    b1 = f1.read(chunk_size)
                    b2 = f2.read(chunk_size)
                    if b1 != b2:
                        return False
                    if not b1:
                        return True
        except (IOError, OSError, PermissionError):
            return False

    @classmethod
    def scan_folder(
        cls,
        folder_path: str,
        recursive: bool = True,
        verify_binary: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Scans a folder and returns confirmed duplicate file groups using
        a progressive filtering pipeline:
          Stage 1: Exact File Size grouping via os.scandir (filters unique sizes)
          Stage 2: Head + Tail Dual Partial Hash (rapid weed-out without full disk reads)
          Stage 3: Full SHA-256 Cryptographic Checksum (in parallel across CPU threads)
          Stage 4 (optional): Bit-for-Bit Direct Binary Verification
        """
        if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
            return []

        cls._scanned_duplicates.clear()

        # --- Stage 1: Group files by exact byte size using os.scandir ---
        size_groups: Dict[int, List[str]] = {}
        dirs_to_visit: List[str] = [folder_path]
        while dirs_to_visit:
            current_dir = dirs_to_visit.pop()
            try:
                with os.scandir(current_dir) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if recursive and entry.name.lower() not in IGNORE_DIRS:
                                    dirs_to_visit.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                size = entry.stat(follow_symlinks=False).st_size
                                if size > 0:  # Skip 0-byte files
                                    size_groups.setdefault(size, []).append(entry.path)
                        except (IOError, OSError, PermissionError):
                            continue
            except (IOError, OSError, PermissionError):
                continue

        # Filter only sizes with 2 or more files
        candidate_size_groups = {s: paths for s, paths in size_groups.items() if len(paths) > 1}
        if not candidate_size_groups:
            return []

        # --- Stage 2: Fast Head + Tail Partial Hash ---
        # Flatten candidate paths for fast parallel hashing
        paths_to_sample = [p for paths in candidate_size_groups.values() for p in paths]
        partial_hashes: Dict[str, Optional[str]] = {}
        with ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4) * 2)) as executor:
            results = executor.map(cls.get_dual_sample_hash, paths_to_sample)
            for path, p_hash in zip(paths_to_sample, results):
                partial_hashes[path] = p_hash

        quick_hash_groups: Dict[str, List[str]] = {}
        for size, file_paths in candidate_size_groups.items():
            for path in file_paths:
                p_hash = partial_hashes.get(path)
                if p_hash:
                    key = f"{size}_{p_hash}"
                    quick_hash_groups.setdefault(key, []).append(path)

        # Filter candidates that survived partial hash
        surviving_quick = {k: paths for k, paths in quick_hash_groups.items() if len(paths) > 1}
        if not surviving_quick:
            return []

        # --- Stage 3: Full Parallel SHA-256 Cryptographic Hash ---
        paths_to_full = [p for paths in surviving_quick.values() for p in paths]
        full_hashes: Dict[str, Optional[str]] = {}
        with ThreadPoolExecutor(max_workers=min(8, (os.cpu_count() or 4))) as executor:
            results = executor.map(cls.get_file_hash, paths_to_full)
            for path, f_hash in zip(paths_to_full, results):
                full_hashes[path] = f_hash

        duplicate_results: List[Dict[str, Any]] = []

        for key, candidate_paths in surviving_quick.items():
            full_hash_groups: Dict[str, List[str]] = {}
            for path in candidate_paths:
                f_hash = full_hashes.get(path)
                if f_hash:
                    full_hash_groups.setdefault(f_hash, []).append(path)

            for f_hash, matches in full_hash_groups.items():
                if len(matches) > 1:
                    if verify_binary:
                        # --- Stage 4 (optional): Bit-for-Bit binary verification ---
                        primary = matches[0]
                        verified_matches = [primary]
                        for other in matches[1:]:
                            if cls.verify_byte_for_byte(primary, other):
                                verified_matches.append(other)
                        verification_label = "SHA-256 + Bit-for-Bit Binary Verified"
                    else:
                        verified_matches = matches
                        verification_label = "SHA-256 + Size Verified"

                    if len(verified_matches) > 1:
                        files_info = []
                        size_bytes = 0
                        for m in verified_matches:
                            try:
                                st = os.stat(m)
                                size_bytes = st.st_size
                                files_info.append({
                                    "path": m,
                                    "name": os.path.basename(m),
                                    "directory": os.path.dirname(m),
                                    "size_bytes": size_bytes,
                                    "modified": st.st_mtime
                                })
                            except Exception:
                                continue

                        if len(files_info) > 1:
                            duplicate_results.append({
                                "hash": f_hash,
                                "hash_short": f"{f_hash[:8]}...{f_hash[-6:]}",
                                "size_bytes": size_bytes,
                                "size_formatted": cls._format_size(size_bytes),
                                "count": len(files_info),
                                "files": files_info,
                                "verification_method": verification_label
                            })

        # Sort by total wasted space descending
        duplicate_results.sort(key=lambda x: x["size_bytes"] * (x["count"] - 1), reverse=True)
        
        # Record all discovered duplicate paths for safe deletion verification
        all_dup_paths = []
        for grp in duplicate_results:
            for f in grp.get("files", []):
                if "path" in f:
                    all_dup_paths.append(f["path"])
        cls.record_scanned_duplicates(all_dup_paths)

        trim_memory()
        return duplicate_results

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.2f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    @classmethod
    def delete_file(cls, file_path: str, recycle: bool = True) -> bool:
        if not os.path.exists(file_path) or not os.path.isfile(file_path):
            return False

        try:
            real_path = os.path.abspath(os.path.realpath(file_path))

            # Block deletion of critical system directories and application data roots
            restricted_roots = []
            sys_root = os.environ.get("SystemRoot")
            if sys_root:
                restricted_roots.append(sys_root)
            prog_files = os.environ.get("ProgramFiles")
            if prog_files:
                restricted_roots.append(prog_files)
            prog_files_x86 = os.environ.get("ProgramFiles(x86)")
            if prog_files_x86:
                restricted_roots.append(prog_files_x86)
            app_data = os.environ.get("APPDATA")
            if app_data:
                restricted_roots.append(os.path.join(app_data, "FileFlowData"))

            for root in restricted_roots:
                if root:
                    try:
                        abs_root = os.path.abspath(os.path.realpath(root))
                        if os.path.commonpath([abs_root, real_path]) == abs_root:
                            return False
                    except ValueError:
                        continue

            if recycle:
                send2trash(real_path)
            else:
                os.remove(real_path)

            cls.unrecord_duplicate(real_path)
            return True
        except Exception:
            return False
