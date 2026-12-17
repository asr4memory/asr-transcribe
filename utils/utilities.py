"""
Utilities and helper functions for the main ASR script.
"""

from datetime import datetime, timezone
import hashlib
import re
from pathlib import Path
from decimal import Decimal
import gc
import shutil
from typing import Dict, Any
import torch
from config.app_config import get_config
from config.logger import logger

config = get_config()
device = config["whisper"]["device"]


def should_be_processed(filepath: Path):
    "Checks whether the file should be processed. File has which type?"
    filename = filepath.name
    if filename.startswith("_"):
        return False
    elif filename.startswith("."):
        return False
    elif filename.endswith("backup"):
        return False
    elif filename.endswith("_test_"):
        return False
    else:
        return True


def format_timestamp(seconds, milli_separator="."):
    """
    Convert seconds to hh:mm:ss and hh:mm:ss.ms format and use decimal for precise arithmetic
    """
    # Via str(): Decimal(9.6) is slightly below 9.6 and would lose a millisecond.
    time_in_seconds = Decimal(str(seconds))
    hours = time_in_seconds // 3600
    remainder = time_in_seconds % 3600
    minutes = remainder // 60
    seconds = remainder % 60
    milliseconds = (seconds - int(seconds)) * 1000

    formatted_time = f"{int(hours):02}:{int(minutes):02}:{int(seconds):02}"
    formatted_time_ms = f"{formatted_time}{milli_separator}{int(milliseconds):03}"

    return formatted_time, formatted_time_ms


def append_suffix(path: Path, suffix: str) -> Path:
    """Append a suffix to a path name without interpreting dots as extensions."""
    return path.with_name(f"{path.name}{suffix}")


def append_affix(path: Path, affix: str, suffix: str = "") -> Path:
    """Append an affix and optional suffix to a path name without truncating dots."""
    return path.with_name(f"{path.name}{affix}{suffix}")


def check_for_hallucination_warnings(text: str) -> list:
    """
    Check the output for the message "Failed to align segment" in the
    stdout/terminal output to identify AI hallucinations.
    """
    hallucination_regexp = r'Failed to align segment \((".*")\)'
    match = re.search(hallucination_regexp, text)

    if match:
        return list(match.groups())
    else:
        return None


def create_output_files_directory_path(
    output_directory: Path, filename_base: str
) -> Path:
    now = datetime.now(tz=timezone.utc)
    date_suffix = now.strftime(".%Y-%m-%dT%H%M%SZ")
    dir_path = output_directory / filename_base
    return dir_path.parent / f"{dir_path.name}{date_suffix}"


def cleanup_cuda_memory():
    """Aggressive CUDA memory cleanup."""
    gc.collect()
    if device == "cuda":
        torch.cuda.empty_cache()
        torch.cuda.ipc_collect()
        torch.cuda.synchronize()


def prepare_bag_directory(bag_root: Path) -> Path:
    """Create the BagIt directory structure and return the payload directory."""
    if bag_root.exists():
        raise FileExistsError(f"Bag directory already exists: {bag_root}")

    bag_root.mkdir(parents=True)
    data_dir = bag_root / "data"
    data_dir.mkdir()
    transcripts_dir = data_dir / "transcripts"
    transcripts_dir.mkdir()
    if config["whisper"].get("translation_enabled", False):
        translations_dir = data_dir / "translations"
        translations_dir.mkdir()
    content_extraction_dir = data_dir / "content_extraction"
    content_extraction_dir.mkdir()
    ohd_import_dir = data_dir / "ohd_import"
    ohd_import_dir.mkdir()
    documentation_dir = bag_root / "documentation"
    documentation_dir.mkdir()
    return transcripts_dir


def zip_bag_directory(bag_root: Path) -> Path:
    """Create a ZIP archive of the bag directory and return the archive path."""
    if not bag_root.exists():
        raise FileNotFoundError(f"Bag directory does not exist: {bag_root}")

    base_name = str(bag_root)
    archive_path = Path(f"{base_name}.zip")
    if archive_path.exists():
        archive_path.unlink()

    shutil.make_archive(
        base_name,
        "zip",
        root_dir=str(bag_root.parent),
        base_dir=bag_root.name,
    )
    return archive_path


def finalize_bag(
    bag_root: Path, payload_files: list[Path], extra_info: dict | None = None
):
    """Write BagIt tag files, manifests and metadata for the generated outputs."""
    payload_files_sorted = sorted(
        payload_files, key=lambda path: path.relative_to(bag_root).as_posix()
    )

    bagit_path = bag_root / "bagit.txt"
    bagit_path.write_text(
        "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n",
        encoding="utf-8",
    )

    total_bytes = sum(p.stat().st_size for p in payload_files_sorted)
    file_count = len(payload_files_sorted)
    now = datetime.now(tz=timezone.utc)

    bag_info = {
        "Bagging-Date": now.strftime("%Y-%m-%d"),
        "Payload-Oxum": f"{total_bytes}.{file_count}",
    }
    if extra_info:
        bag_info.update(extra_info)

    # Imported locally: a module level import of output.* would create a cycle
    # (output/__init__.py -> output.writers -> utils.utilities).
    from output import disclosure

    relative_paths = [
        path.relative_to(bag_root).as_posix() for path in payload_files_sorted
    ]
    extraction_paths = [
        path for path in relative_paths if path.startswith("data/content_extraction/")
    ]
    disclosure_fields = [
        (
            "AI-Disclosure-Transcript",
            disclosure.TRANSCRIPT,
            any(path.startswith("data/transcripts/") for path in relative_paths),
        ),
        (
            "AI-Disclosure-Translation",
            disclosure.TRANSLATION,
            any(path.startswith("data/translations/") for path in relative_paths),
        ),
        (
            "AI-Disclosure-Summary",
            disclosure.SUMMARY,
            any(re.search(r"_summary_[^/]+\.txt$", path) for path in extraction_paths),
        ),
        (
            "AI-Disclosure-TOC",
            disclosure.TOC,
            any(re.search(r"_toc_[^/]+\.vtt$", path) for path in extraction_paths),
        ),
    ]
    for field, kind, applies in disclosure_fields:
        label = disclosure.get_label(kind) if applies else ""
        if label:
            bag_info.setdefault(field, label)

    bag_info.setdefault(
        "Bag-Description",
        (
            "The bag contains multiple transcript formats and derivatives "
            "for varied use scenarios in the /data directory: "
            "The /content_extraction directory contains LLM-generated content such as summaries and table of contents."
            "The /ohd_import directory contains the transcript for import into Oral-History.Digital. "
            "The /transcripts directory contains all transcripts in the original language, "
            "while /translations contains translated variants. "
            "More information can be found in the /documentation directory. Further details: "
            "https://www.fu-berlin.de/asr4memory"
        ),
    )

    bag_info_path = bag_root / "bag-info.txt"

    manifest_path = bag_root / "manifest-sha512.txt"
    with manifest_path.open("w", encoding="utf-8") as manifest_file:
        for path in payload_files_sorted:
            checksum = sha512(path)
            relative_path = path.relative_to(bag_root).as_posix()
            manifest_file.write(f"{checksum}  {relative_path}\n")

    tag_manifest_path = bag_root / "tagmanifest-sha512.txt"
    data_dir = bag_root / "data"

    def _current_tag_files(include_tag_manifest: bool = False) -> list[Path]:
        tag_files = []
        for file_path in sorted(bag_root.rglob("*")):
            if not file_path.is_file():
                continue
            if file_path == tag_manifest_path:
                continue
            try:
                if file_path.is_relative_to(data_dir):
                    continue
            except AttributeError:
                # Fallback for Python < 3.9 (not expected but keeps compatibility)
                if str(file_path).startswith(str(data_dir) + "/"):
                    continue
            tag_files.append(file_path)

        if include_tag_manifest and tag_manifest_path.exists():
            tag_files.append(tag_manifest_path)
        return tag_files

    def _compute_bag_size(include_tag_manifest: bool = False) -> str:
        tag_files = _current_tag_files(include_tag_manifest)
        bag_size_bytes = total_bytes + sum(path.stat().st_size for path in tag_files)
        return _format_size(bag_size_bytes)

    bag_size_value = None
    # The Bag-Size influences the size of bag-info.txt and tagmanifest-sha512.txt.
    # This loop recalculates the total size until it is stable.
    while True:
        if bag_size_value is None:
            bag_info.pop("Bag-Size", None)
        else:
            bag_info["Bag-Size"] = bag_size_value

        _write_bag_info_file(bag_info_path, bag_info)
        _write_tag_manifest(tag_manifest_path, _current_tag_files())

        new_size = _compute_bag_size(include_tag_manifest=True)
        if new_size == bag_size_value:
            break
        bag_size_value = new_size


def _format_size(num_bytes: int) -> str:
    """Return human-readable size string for Bag-Size."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    size = float(num_bytes)
    units = ["KB", "MB", "GB", "TB", "PB"]
    for unit in units:
        size /= 1024.0
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.2f} {unit}"
    return f"{size:.2f} PB"


def _write_bag_info_file(path: Path, info: dict):
    """Write key/value pairs to bag-info.txt in insertion order."""
    with path.open("w", encoding="utf-8") as info_file:
        for key, value in info.items():
            info_file.write(f"{key}: {value}\n")


def _write_tag_manifest(path: Path, tag_files: list[Path]):
    """Write tagmanifest-sha512.txt for the given tag files."""
    with path.open("w", encoding="utf-8") as tag_manifest:
        for file_path in tag_files:
            checksum = sha512(file_path)
            relative_path = file_path.relative_to(path.parent).as_posix()
            tag_manifest.write(f"{checksum}  {relative_path}\n")


def sha512(path: Path) -> str:
    """Calculate the SHA-512 checksum for a file."""
    digest = hashlib.sha512()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8192), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_documentation_files(dir_path: Path) -> None:
    """Copy documentation files to the output directory."""
    documentation_dir = dir_path / "documentation"
    documentation_dir.mkdir(parents=True, exist_ok=True)

    doc_files = ["asr_export_formats.rtf", "citation.txt", "ohd_upload.txt"]
    doc_file_candidates = [
        Path(__file__).resolve().parents[1] / "doc_files",
        Path(__file__).resolve().parent / "doc_files",
        Path.cwd().resolve() / "doc_files",
    ]

    # Keep candidate order but avoid duplicate paths.
    seen = set()
    unique_candidates = []
    for candidate in doc_file_candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique_candidates.append(candidate)

    selected_doc_files_dir = None
    missing_per_candidate = {}
    for candidate in unique_candidates:
        missing = [name for name in doc_files if not (candidate / name).is_file()]
        missing_per_candidate[candidate] = missing
        if not missing:
            selected_doc_files_dir = candidate
            break

    if selected_doc_files_dir is None:
        missing_details = "; ".join(
            f"{candidate}: {', '.join(missing)}"
            for candidate, missing in missing_per_candidate.items()
        )
        logger.warning(
            "Documentation files could not be copied; no valid doc_files source found. Checked: %s",
            missing_details,
        )
        return

    current_year = datetime.now().year

    for doc_filename in doc_files:
        doc_file = selected_doc_files_dir / doc_filename
        dest_file = documentation_dir / doc_file.name

        try:
            if doc_filename == "citation.txt":
                content = doc_file.read_text(encoding="utf-8")
                content = content.replace("<{year}>", str(current_year))
                dest_file.write_text(content, encoding="utf-8")
            else:
                shutil.copy2(doc_file, dest_file)
        except Exception as copy_error:
            logger.warning(
                "Failed to copy documentation file '%s' from '%s' to '%s': %s",
                doc_filename,
                doc_file,
                dest_file,
                copy_error,
            )


def duplicate_speaker_csvs_to_ohd_import(layout: Any) -> None:
    """Copy speaker CSV files to the OHD import directory."""
    ohd_import_dir = layout.data_dir / "ohd_import"

    speaker_csv = append_affix(layout.output_base_path, "_speaker", ".csv")
    if speaker_csv.exists():
        shutil.copy2(speaker_csv, ohd_import_dir / speaker_csv.name)

    speaker_nopause_csv = append_affix(
        layout.output_base_path, "_speaker_nopause", ".csv"
    )
    if speaker_nopause_csv.exists():
        shutil.copy2(speaker_nopause_csv, ohd_import_dir / speaker_nopause_csv.name)


def build_bag_info(
    *,
    filename: str,
    model_name: str,
    language_meta: Any,
    audio_length: float,
    translation_enabled: bool,
) -> Dict[str, str]:
    """Build bag-info metadata dictionary."""
    bag_info = {
        "Source-Filename": filename,
        "Model": model_name,
        "Language": language_meta.descriptor,
        "Audio-Length-Seconds": f"{audio_length:.2f}",
    }

    if translation_enabled:
        bag_info["Source-Language"] = language_meta.source_language
        bag_info["Target-Language"] = language_meta.target_language

    bag_config = config.get("bag", {}) or {}

    group_identifier = bag_config.get("group_identifier")
    if group_identifier:
        bag_info["Bag-Group-Identifier"] = group_identifier

    bag_count = bag_config.get("bag_count")
    if bag_count:
        bag_info["Bag-Count"] = bag_count

    sender_identifier = bag_config.get("internal_sender_identifier")
    if sender_identifier:
        bag_info["Internal-Sender-Identifier"] = sender_identifier

    sender_description = bag_config.get("internal_sender_description")
    if sender_description:
        bag_info["Internal-Sender-Description"] = sender_description

    return bag_info


def finalize_and_zip_bag(
    dir_path: Path, data_dir: Path, bag_info: Dict[str, str]
) -> None:
    """Finalize the bag and create a ZIP archive if configured."""
    payload_files = [p for p in data_dir.rglob("*") if p.is_file()]
    finalize_bag(dir_path, payload_files, bag_info)

    if config["system"].get("zip_bags", True):
        try:
            zip_bag_directory(dir_path)
        except Exception as zip_error:
            logger.warning(
                "Failed to create ZIP archive for %s: %s", dir_path, zip_error
            )
