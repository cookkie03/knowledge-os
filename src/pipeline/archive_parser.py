import os
import zipfile
import shutil
import tempfile
from pathlib import Path
from typing import Any

# Global constants for extraction limits.
MAX_FILE_SIZE_BYTES = 200 * 1024 * 1024  # 200 MB per file limit
MAX_TOTAL_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB total extracted limit
MAX_COMPRESSION_RATIO = 100.0  # Zip-bomb protection: uncompressed/compressed ratio

# Check destination containment to block directory traversal / Zip-Slip attacks.
# Invariant: the resolved destination must always be a descendant of the
# resolved target directory; this prevents a Zip-Slip attack where a filename
# like "../../../etc/passwd" causes extraction outside the intended folder.
def _is_safe_extraction_path(target_dir: Path, dest_path: Path) -> bool:
    try:
        resolved_target = target_dir.resolve()
        resolved_dest = dest_path.resolve()
        # commonpath raises ValueError if the paths are on different drives;
        # catch it and return False so unsafe entries are rejected.
        return os.path.commonpath([str(resolved_target), str(resolved_dest)]) == str(resolved_target)
    except (ValueError, OSError):
        return False

# Recursively extract zip archives with strict security and resource bounds.
# This function enforces:
# 1. Zip-Slip protection (path traversal) via _is_safe_extraction_path.
# 2. Absolute path and '..' component rejection.
# 3. Symlink rejection to prevent link-based attacks.
# 4. Individual file size limits.
# 5. Cumulative extraction size limits.
# 6. Compression ratio limits to mitigate zip bombs.
# 7. Recursive extraction of nested zips up to max_depth.
#
# Invariant: All extracted files MUST reside within the staging_dir.
# Invariant: Nested extraction uses provenance chaining (e.g., a.zip!/inner.zip!/file.txt).
def extract_archive(
    archive_path: Path | str,
    staging_dir: Path | str,
    max_depth: int = 2,
    max_file_bytes: int = MAX_FILE_SIZE_BYTES,
    max_total_bytes: int = MAX_TOTAL_EXTRACTED_BYTES,
    max_ratio: float = MAX_COMPRESSION_RATIO
) -> dict[str, Any]:
    results = {
        "files": [],
        "errors": [],
        "complete": True
    }

    current_staging = Path(staging_dir).resolve()
    current_staging.mkdir(parents=True, exist_ok=True)

    # Track total bytes written across all recursive calls in this branch
    total_written = 0

    def _recursive_extract(
        target_zip: Path,
        dest_root: Path,
        depth: int,
        provenance: str
    ):
        nonlocal total_written

        if depth > max_depth:
            results["errors"].append(f"Max depth {max_depth} reached at {provenance}")
            results["complete"] = False
            return

        if not target_zip.exists():
            results["errors"].append(f"Archive not found: {target_zip}")
            results["complete"] = False
            return

        try:
            with zipfile.ZipFile(target_zip, "r") as zf:
                for info in zf.infolist():
                    # Block symlinks
                    # Invariant: Symlinks can be used to trick the extractor into writing
                    # to locations outside the staging directory.
                    is_symlink = (info.external_attr >> 16) & 0o120000 == 0o120000
                    if is_symlink:
                        results["errors"].append(f"Symlink detected: {info.filename} in {provenance}")
                        results["complete"] = False
                        continue

                    filename= info.filename

                    # Block traversal components
                    if ".." in filename.split("/") or ".." in filename.split("\\"):
                        results["errors"].append(f"Traversal attempt: {filename} in {provenance}")
                        results["complete"] = False
                        continue

                    # Block absolute paths
                    if filename.startswith("/") or filename.startswith("\\"):
                        results["errors"].append(f"Absolute path entry: {filename} in {provenance}")
                        results["complete"] = False
                        continue

                    # Build destination
                    dest = (dest_root / filename).resolve()

                    # Zip-Slip check
                    if not _is_safe_extraction_path(dest_root, dest):
                        results["errors"].append(f"Zip-Slip attempt: {filename} in {provenance}")
                        results["complete"] = False
                        continue

                    # Size checks
                    if info.file_size > max_file_bytes:
                        results["errors"].append(f"File too large: {filename} ({info.file_size} bytes)")
                        results["complete"] = False
                        continue

                    if total_written + info.file_size > max_total_bytes:
                        results["errors"].append(f"Total size limit exceeded by {filename}")
                        results["complete"] = False
                        continue

                    # Compression ratio check
                    if info.compress_size > 0:
                        ratio = info.file_size / info.compress_size
                        if ratio > max_ratio:
                            results["errors"].append(f"Compression ratio too high: {filename} ({ratio:.1f})")
                            results["complete"] = False
                            continue

                    if info.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                        continue

                    # Extract file
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)

                    total_written += info.file_size
                    current_prov = f"{provenance}!/{filename}"
                    results["files"].append({
                        "path": str(dest),
                        "provenance": current_prov
                    })

                    # Handle nested zips
                    if dest.suffix.lower() == ".zip":
                        _recursive_extract(dest, dest.parent, depth + 1, current_prov)

        except Exception as e:
            results["errors"].append(f"Failed to process {provenance}: {str(e)}")
            results["complete"] = False

    _recursive_extract(Path(archive_path).resolve(), current_staging, 0, str(Path(archive_path).name))
    return results
