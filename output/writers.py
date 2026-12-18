"""
Exporter functions.

Most transcript formats are written by the staf package, see
write_staf_exports() and write_tei_xml(). The writers in this module cover what
staf does not: the two-column CSV, the raw WhisperX JSON and the LLM output.
"""

import csv
import datetime
import json
import mimetypes
from pathlib import Path
from unicodedata import normalize
from xml.sax.saxutils import escape, quoteattr

from staf import Transcript, from_whisper
from staf.export import (
    export_to_iso_tei,
    export_to_maxqda,
    export_to_odt,
    export_to_ohd,
    export_to_ohd_ods,
    export_to_pdf,
    export_to_qualcoder,
    export_to_rtf,
    export_to_srt,
    export_to_tsv_words,
    export_to_txt,
    export_to_vtt,
    export_to_vtt_words,
    export_to_whisperx,
)

from config.app_config import get_config
from config.logger import logger
from output import disclosure
from utils.utilities import format_timestamp, append_suffix, append_affix


def build_transcript(
    segments: list, *, language: str | None, model: str | None
) -> Transcript | None:
    """
    Convert the processed segments to a staf transcript.

    staf builds every text from the words and rejects a transcript that has a
    segment without words, which WhisperX produces when it cannot align a
    segment. Such segments are skipped with a warning. Returns None when no
    segment is left, because staf has no empty transcript.
    """
    usable = []
    for segment in segments:
        if segment.get("words"):
            usable.append(segment)
        else:
            _, start_time = format_timestamp(segment["start"])
            logger.warning(
                "Segment at %s has no words, skipping it in the staf exports.",
                start_time,
            )
    if not usable:
        return None
    return from_whisper({"segments": usable, "language": language, "model": model})


def write_staf_exports(base_path: Path, transcript: Transcript):
    """Write all transcript formats that staf covers, except TEI."""
    title = normalize("NFC", base_path.name)
    exports = {
        ".json": export_to_whisperx(transcript),
        ".srt": export_to_srt(transcript),
        ".vtt": export_to_vtt(transcript),
        "_word_segments.vtt": export_to_vtt_words(transcript),
        "_word_segments.csv": export_to_tsv_words(transcript),
        ".txt": export_to_txt(transcript, layout="text"),
        "_speaker.txt": export_to_txt(transcript, layout="segments"),
        "_tab.txt": export_to_ohd(transcript, pause_markers=False),
        "_speaker.csv": export_to_ohd(transcript, pause_markers=True),
        "_speaker_nopause.csv": export_to_ohd(transcript, pause_markers=False),
        ".ods": export_to_ohd_ods(transcript, pause_markers=False),
        "_maxqda.txt": export_to_maxqda(transcript, layout="segments-without-speakers"),
        "_speaker_maxqda.txt": export_to_maxqda(transcript, layout="segments"),
        "_speaker_segment_maxqda.txt": export_to_maxqda(transcript, layout="turns"),
        "_qualcoder.txt": export_to_qualcoder(transcript),
        ".rtf": export_to_rtf(transcript, layout="text"),
        "_speaker.rtf": export_to_rtf(transcript, layout="turns"),
        "_timestamps.rtf": export_to_rtf(transcript, layout="segments"),
        ".odt": export_to_odt(transcript, layout="segments"),
    }
    for suffix, layout in ((".pdf", "turns"), ("_timestamps.pdf", "segments")):
        exports[suffix] = export_to_pdf(
            transcript,
            title=title,
            metadata=[],
            metadata_language="en",
            layout=layout,
        )
    for suffix, content in exports.items():
        append_suffix(base_path, suffix).write_bytes(content)


def write_tei_xml(
    base_path: Path,
    transcript: Transcript,
    *,
    media_filename: str,
    audio_length: float,
    summaries: dict | None = None,
):
    """
    Write the transcript as TEI XML after ISO 24624, with the summaries as
    <abstract> elements in the header.
    """
    media_type, _ = mimetypes.guess_type(media_filename)
    tei = export_to_iso_tei(
        transcript,
        title=normalize("NFC", base_path.name),
        media_filename=media_filename,
        media_type=media_type or "application/octet-stream",
        duration=round(audio_length),
        export_date=datetime.date.today(),
        exported_by="asr-transcribe",
    )
    # staf has no summaries. They are inserted into the serialized XML, because
    # ElementTree would write a parsed TEI document back with ns0: prefixes.
    abstracts = "".join(
        f"      <abstract xml:lang={quoteattr(language_code)}>\n"
        f"        <p>{escape(text)}</p>\n"
        "      </abstract>\n"
        for language_code, text in sorted((summaries or {}).items())
        if isinstance(text, str) and text.strip()
    )
    end_tag = b"    </profileDesc>"
    tei = tei.replace(end_tag, abstracts.encode("utf-8") + end_tag, 1)
    append_suffix(base_path, ".tei.xml").write_bytes(tei)


def write_csv(path_without_ext: Path, segments: list):
    """
    Write the start timecode and the text of each segment as tab-separated
    values, without a header row.
    """
    full_path = append_suffix(path_without_ext, ".csv")
    with open(full_path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.writer(csvfile, delimiter="\t")
        for seg in segments:
            _, timecode = format_timestamp(seg["start"])
            writer.writerow([timecode, seg["text"]])


def write_json(path_without_ext: Path, segments: list):
    """Write a dictionary as a JSON file."""
    full_path = append_suffix(path_without_ext, ".json")
    with open(full_path, "w", encoding="utf-8") as f:
        json.dump(segments, f, indent=4, ensure_ascii=False)


def write_summary(
    path_without_ext: Path,
    summary: str,
    language_code: str = "de",
    *,
    disclosure_label: str = "",
) -> Path:
    """
    Write the summary to a localized text file in the content_extraction directory.
    The AI disclosure notice becomes the first line, followed by a blank line
    and the unchanged summary text. Returns the written path.
    """
    bag_data_dir = path_without_ext.parent.parent
    content_extraction_dir = bag_data_dir / "content_extraction"
    content_extraction_dir.mkdir(parents=True, exist_ok=True)
    summary_filename = f"{path_without_ext.name}_summary_{language_code}.txt"
    full_path = content_extraction_dir / summary_filename
    with open(full_path, "w", encoding="utf-8") as txt_file:
        txt_file.write(disclosure.prefix_block(summary, disclosure_label))
    return full_path


def _with_ai_disclosure(
    llm_output: dict, entries: list[tuple[str, list[str]]]
) -> dict:
    """
    Return a shallow copy of llm_output carrying the AI disclosure metadata.
    Each entry is a (notice, applies_to) pair; entries without a notice or
    without targets are dropped. The input dictionary is never mutated.
    """
    blocks = [
        {"notice": notice, "applies_to": applies_to}
        for notice, applies_to in entries
        if notice and applies_to
    ]
    if not blocks:
        return llm_output
    return {"ai_disclosure": blocks} | {
        key: value for key, value in llm_output.items() if key != "ai_disclosure"
    }


def write_toc(
    path_without_ext: Path,
    toc: dict | list,
    language_code: str = "de",
    *,
    disclosure_label: str = "",
) -> Path | None:
    """
    Write the table of contents to a VTT file in the llm_output directory.
    Converts TOC entries (with start, end, title, level) to VTT format.
    TOC is expected to be a flat list of entries.
    The AI disclosure notice goes into the WEBVTT header line.
    Returns the written path, or None when the payload is unusable.
    """
    # Skip if TOC has parse error (error case returns a dict with _error)
    if isinstance(toc, dict) and "_error" in toc:
        logger.warning(f"TOC ({language_code}): Invalid JSON - {toc['_error']}")
        return None

    # TOC should be a list
    if not isinstance(toc, list):
        logger.warning(
            f"TOC ({language_code}): Expected list, got {type(toc).__name__}"
        )
        return None

    bag_data_dir = path_without_ext.parent.parent
    content_extraction_dir = bag_data_dir / "content_extraction"
    content_extraction_dir.mkdir(parents=True, exist_ok=True)
    toc_filename = f"{path_without_ext.name}_toc_{language_code}.vtt"
    full_path = content_extraction_dir / toc_filename

    # The signature line may carry arbitrary text, but never "-->", or the
    # file stops being valid WebVTT and players refuse to load it.
    header = "WEBVTT"
    if disclosure_label:
        header = f"WEBVTT - {disclosure_label.replace('-->', '->')}"

    cues = toc
    with open(full_path, "w", encoding="utf-8") as vtt_file:
        vtt_file.write(f"{header}\n\n")
        for i, cue in enumerate(cues):
            _, start_time = format_timestamp(cue.get("start", 0))
            _, end_time = format_timestamp(cue.get("end", 0))
            level = cue.get("level", "")
            title = cue.get("title", "")
            # Format: [H1] Title
            text = f"[{level}] {title}" if level else title
            vtt_file.write(f"{i + 1}\n")
            vtt_file.write(f"{start_time} --> {end_time}\n")
            vtt_file.write(f"{text}\n\n")

    return full_path


def write_output_files(
    base_path: Path,
    unprocessed_whisperx_output: dict,
    processed_whisperx_output: dict,
    llm_output: dict = None,
    *,
    language: str,
    model: str,
    media_filename: str,
    audio_length: float,
):
    """
    Write all types of output files.
    language, model, media_filename and audio_length (in seconds) describe the
    transcript and its recording in the formats that record them.
    """
    segments = processed_whisperx_output["segments"]

    # 1. Transcript files
    transcript = build_transcript(segments, language=language, model=model)
    if transcript is None:
        logger.warning("No segment with words, skipping all staf exports.")
    else:
        write_staf_exports(base_path, transcript)
        use_summarization = get_config()["llm_meta"].get("use_summarization", False)
        write_tei_xml(
            base_path,
            transcript,
            media_filename=media_filename,
            audio_length=audio_length,
            summaries=(llm_output or {}).get("summaries") if use_summarization else None,
        )
    write_csv(base_path, segments)
    write_json(append_affix(base_path, "_unprocessed"), unprocessed_whisperx_output)

    # 2. Write llm_output JSON to content_extraction directory (if provided)
    if llm_output:
        content_extraction_dir = base_path.parent.parent / "content_extraction"
        content_extraction_dir.mkdir(parents=True, exist_ok=True)

        summary_label = disclosure.get_label(disclosure.SUMMARY)
        toc_label = disclosure.get_label(disclosure.TOC)

        summaries = llm_output.get("summaries", {}) or {}
        toc = llm_output.get("toc", {}) or {}

        # Write the files first, then derive the disclosure mapping from what
        # was actually written. Predicting it would claim languages the
        # writers rejected (a TOC can come back as {"_error": ...}).
        summary_langs = []
        for language_code, text in summaries.items():
            if not (isinstance(text, str) and text.strip()):
                continue
            if write_summary(
                base_path,
                text,
                language_code=language_code,
                disclosure_label=summary_label,
            ):
                summary_langs.append(language_code)

        toc_langs = []
        for language_code, toc_text in toc.items():
            # toc_text is a list of cues or an error dict, never a string -
            # write_toc alone decides whether a payload is usable.
            if not toc_text:
                continue
            if write_toc(
                base_path,
                toc_text,
                language_code=language_code,
                disclosure_label=toc_label,
            ):
                toc_langs.append(language_code)

        write_json(
            content_extraction_dir / f"{base_path.name}_llm_output",
            _with_ai_disclosure(
                llm_output,
                [
                    (summary_label, [f"summaries.{lang}" for lang in summary_langs]),
                    (toc_label, [f"toc.{lang}" for lang in toc_langs]),
                ],
            ),
        )
