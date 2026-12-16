"""
Exporter functions.
"""

from collections import OrderedDict
from decimal import Decimal, ROUND_HALF_UP
import csv
import json
import re
from pathlib import Path
from unicodedata import normalize

from jinja2 import Environment, PackageLoader, select_autoescape
from pyexcel_ods3 import save_data
from output.tei_builder import WhisperToTEIConverter

from config.app_config import get_config
from output import disclosure
from utils.utilities import format_timestamp, append_suffix, append_affix

env = Environment(
    loader=PackageLoader("output.writers"), autoescape=select_autoescape()
)

config = get_config()

USE_SPEAKER_DIARIZATION = config["whisper"].get("use_speaker_diarization", False)


def _resolve_pause_threshold() -> float:
    value = config["whisper"].get("pause_marker_threshold", 2.0)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 2.0


PAUSE_MARKER_THRESHOLD = _resolve_pause_threshold()


def write_vtt(path_without_ext: Path, segments: list):
    """Write the processed segments to a VTT subtitle file."""
    full_path = append_suffix(path_without_ext, ".vtt")
    with open(full_path, "w", encoding="utf-8") as file:
        file.write("WEBVTT\n\n")
        for i, seg in enumerate(segments):
            _, start_time = format_timestamp(seg["start"])
            _, end_time = format_timestamp(seg["end"])
            file.write(f"{i + 1}\n")
            file.write(f"{start_time} --> {end_time}\n")
            file.write(f"{seg['text']}\n\n")


def write_word_segments_vtt(path_without_ext: Path, word_segments: list):
    """Convert processed word segments to VTT format."""
    full_path = append_suffix(path_without_ext, ".vtt")
    with open(full_path, "w", encoding="utf-8") as vtt_file:
        vtt_file.write("WEBVTT\n\n")
        for i, word_seg in enumerate(word_segments):
            _, timecode_start = format_timestamp(word_seg["start"])
            _, timecode_end = format_timestamp(word_seg["end"])
            word = word_seg["word"]
            vtt_file.write(f"{i + 1}\n")
            vtt_file.write(f"{timecode_start} --> {timecode_end}\n")
            vtt_file.write(f"{word}\n\n")


def write_srt(path_without_ext: Path, segments: list):
    """Write the processed segments to an SRT subtitle file."""
    full_path = append_suffix(path_without_ext, ".srt")
    with open(full_path, "w", encoding="utf-8") as file:
        for i, seg in enumerate(segments):
            _, start_time = format_timestamp(seg["start"], milli_separator=",")
            _, end_time = format_timestamp(seg["end"], milli_separator=",")
            file.write(f"{i + 1}\n")
            file.write(f"{start_time} --> {end_time}\n")
            file.write(f"{seg['text']}\n\n")


def write_text(path_without_ext: Path, segments: list):
    """
    Write the processed segments to a text file.
    This file will contain only the transcribed text of each segment.
    """
    full_path = append_suffix(path_without_ext, ".txt")
    with open(full_path, "w", encoding="utf-8") as txt_file:
        for seg in segments:
            if "text" in seg:
                txt_file.write(f"{seg['text']}\n")


def write_text_speaker(path_without_ext: Path, segments: list):
    """
    Write the processed segments to a text file with speaker markings and timestamps.
    This file will contain the transcribed text of each segment with speaker information
    and start/end timestamps for each segment.
    """
    full_path = append_affix(path_without_ext, "_speaker", ".txt")
    with open(full_path, "w", encoding="utf-8") as txt_file:
        last_speaker = ""
        for seg in segments:
            # Get formatted timestamps
            _, start_time = format_timestamp(seg["start"])
            _, end_time = format_timestamp(seg["end"])

            speaker = seg.get("speaker", "")
            text = seg["text"]

            # Only write the speaker when it changes
            if speaker != last_speaker:
                txt_file.write(f"{speaker}:\n")
                last_speaker = speaker

            # Write timestamps and text
            txt_file.write(f"[{start_time} --> {end_time}]\n")
            txt_file.write(f"{text}\n\n")


def write_text_speaker_tab(path_without_ext: Path, segments: list):
    """
    Write the processed segments to a tab-delimited text file.
    This file will contain IN timestamp, SPEAKER, and TRANSCRIPT columns.
    """
    full_path = append_affix(path_without_ext, "_tab", ".txt")
    with open(full_path, "w", encoding="utf-8") as txt_file:
        # Write header without OUT column
        txt_file.write("IN\tSPEAKER\tTRANSCRIPT\n")

        for seg in segments:
            # Get formatted timestamps, only using start time
            _, start_time = format_timestamp(seg["start"])

            speaker = seg.get("speaker", "")
            text = seg["text"]

            # Write tab-delimited line without OUT column
            txt_file.write(f"{start_time}\t{speaker}\t{text}\n")


def _format_maxqda_timestamp(seconds: float) -> str:
    """Format timestamps as h:mm:ss.x for MAXQDA exports."""
    formatted_time, formatted_time_ms = format_timestamp(seconds, milli_separator=".")
    hours_str, minutes, seconds_str = formatted_time.split(":")
    fractional = formatted_time_ms.split(".")[1] if "." in formatted_time_ms else ""
    tenths = fractional[0] if fractional else "0"
    hours = str(int(hours_str))
    return f"{hours}:{minutes}:{seconds_str}.{tenths}"


def _format_pause_marker(seconds: float) -> str:
    """Format pause duration with decimal comma, rounded to 1 decimal place."""
    if seconds is None:
        return "[Pause ? s]"
    quantized = Decimal(str(seconds)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    seconds_str = format(quantized, "f").replace(".", ",")
    return f"[Pause {seconds_str} s]"


def _format_pause_marker_tag_floor(seconds: float) -> str:
    """Format pause duration as <pN> using floor to whole seconds."""
    if seconds is None:
        return "<p?>"
    whole = int(float(seconds))
    if whole < 0:
        whole = 0
    return f"<p{whole}>"


def _collect_pauses_per_segment(
    segments: list,
    word_segments: list | None,
    gap_threshold: float = PAUSE_MARKER_THRESHOLD,
) -> list[list[tuple[float, dict]]]:
    """
    Collect pauses per segment based on word-level gaps.
    Pauses (>= gap_threshold) are attached to the segment that precedes the gap,
    as (gap_seconds, anchor_word) where anchor_word is the last word before the gap.
    """
    if not word_segments:
        return [[] for _ in segments]

    pauses_per_segment: list[list[tuple[float, dict]]] = [[] for _ in segments]
    seg_idx = 0
    last_word_end = None
    last_seg_idx = None
    last_word = None

    for word_seg in word_segments:
        w_start = word_seg.get("start")
        w_end = word_seg.get("end")
        if w_start is None:
            continue

        # Advance segment pointer until current word fits into segment window.
        while seg_idx < len(segments):
            seg = segments[seg_idx]
            seg_start = seg.get("start")
            seg_end = seg.get("end")
            if seg_start is None or seg_end is None:
                seg_idx += 1
                continue
            if w_start < seg_end:
                break
            seg_idx += 1

        if seg_idx >= len(segments):
            break

        gap = None
        if last_word_end is not None:
            gap = w_start - last_word_end
        if gap is not None and gap >= gap_threshold and last_seg_idx is not None:
            pauses_per_segment[last_seg_idx].append((gap, last_word))

        last_word_end = w_end if w_end is not None else last_word_end
        last_seg_idx = seg_idx
        last_word = word_seg

    return pauses_per_segment


def _normalize_token(token: str) -> str:
    """Casefold and keep only letters and digits, to compare text tokens with words."""
    return "".join(char for char in token.casefold() if char.isalnum())


def _insert_pause_markers(
    text: str, seg_words: list | None, pauses: list, marker_formatter
) -> str:
    """
    Insert pause markers into a segment's text right after the word that
    precedes each pause, e.g. "Ich war damals <p3> in Berlin." This is where
    the Oral-History.Digital transcription conventions place <pN> markers.

    The text is never rebuilt; markers are only inserted at character positions.
    A marker falls back to the end of the segment text (the behaviour before
    word-level placement existed) whenever its position is not certain:
    - the whitespace tokens of the text do not match the segment's words
      one-to-one (compared case-insensitively, letters and digits only), e.g.
      after split_long_sentences() split "3,5" at its decimal comma, or
    - the anchor word does not occur exactly once among the segment's words,
      matched by (word, start, end).
    A pause after the segment's last word also goes to the end of the text,
    which is its correct position.
    """
    if not pauses:
        return text

    tokens = list(re.finditer(r"\S+", text))
    words = seg_words or []
    tokens_match_words = len(tokens) == len(words) and all(
        _normalize_token(token.group()) == _normalize_token(word.get("word", ""))
        for token, word in zip(tokens, words)
    )

    inline_markers: list[tuple[int, str]] = []  # (character position, marker)
    end_markers: list[str] = []
    for gap, anchor in pauses:
        marker = marker_formatter(gap)
        anchor_key = (anchor.get("word"), anchor.get("start"), anchor.get("end"))
        matches = [
            idx
            for idx, word in enumerate(words)
            if (word.get("word"), word.get("start"), word.get("end")) == anchor_key
        ]
        if tokens_match_words and len(matches) == 1 and matches[0] < len(words) - 1:
            inline_markers.append((tokens[matches[0]].end(), marker))
        else:
            end_markers.append(marker)

    # Insert from right to left so earlier character positions stay valid.
    for position, marker in sorted(inline_markers, reverse=True):
        text = f"{text[:position]} {marker}{text[position:]}"
    if end_markers:
        text = f"{text} {' '.join(end_markers)}"
    return text.strip()


def _segment_texts_with_pause_markers(
    segments: list,
    word_segments: list | None,
    marker_formatter=_format_pause_marker,
    gap_threshold: float = PAUSE_MARKER_THRESHOLD,
) -> list[str]:
    """
    Return each segment's text with its pause markers inserted.

    Which pauses exist and which segment each belongs to is decided by
    _collect_pauses_per_segment() alone; _insert_pause_markers() only decides
    where inside that segment's text the marker goes. Removing the markers
    therefore always gives back the unchanged segment text (up to leading and
    trailing whitespace, which is stripped as before whenever a marker is added).
    """
    pauses = _collect_pauses_per_segment(segments, word_segments, gap_threshold)
    return [
        _insert_pause_markers(
            seg["text"], seg.get("words"), seg_pauses, marker_formatter
        )
        for seg, seg_pauses in zip(segments, pauses)
    ]


def write_text_speaker_maxqda(
    path_without_ext: Path, segments: list, word_segments: list | None = None
):
    """
    Write the processed segments to a tab-delimited text file for MAXQDA imports.
    Uses truncated timestamps (h:mm:ss.x), omits headers, and appends a colon to speaker labels.
    """
    full_path = append_affix(path_without_ext, "_speaker_maxqda", ".txt")
    texts = _segment_texts_with_pause_markers(segments, word_segments)
    with open(full_path, "w", encoding="utf-8") as txt_file:
        for idx, seg in enumerate(segments):
            timestamp = _format_maxqda_timestamp(seg["start"])
            speaker = seg.get("speaker", "")
            speaker_label = f"{speaker}:" if speaker else ""
            text = texts[idx]
            txt_file.write(f"{timestamp}\t{speaker_label}\t{text}\n")


def write_text_speaker_segment_maxqda(
    path_without_ext: Path, segments: list, word_segments: list | None = None
):
    """
    Write MAXQDA-ready text with timestamps only when the speaker changes.
    Consecutive segments from the same speaker are merged into one line.
    Inserts pause markers (>= pause_marker_threshold) based on word-level timing,
    at the word position of the pause.
    """
    full_path = append_affix(path_without_ext, "_speaker_segment_maxqda", ".txt")
    texts = _segment_texts_with_pause_markers(segments, word_segments)
    with open(full_path, "w", encoding="utf-8") as txt_file:
        last_speaker = ""
        block_start = None
        block_text_parts: list[str] = []

        def flush_block():
            if block_start is None or not block_text_parts:
                return
            timestamp = _format_maxqda_timestamp(block_start)
            speaker_label = f"{last_speaker}:" if last_speaker else ""
            combined_text = " ".join(block_text_parts).strip()
            txt_file.write(f"{timestamp}\t{speaker_label}\t{combined_text}\n")

        # Merge by segment speaker (no word-level speaker switching).
        for idx, seg in enumerate(segments):
            raw_speaker = seg.get("speaker", "")
            speaker = raw_speaker if raw_speaker else last_speaker
            text = texts[idx]

            if block_start is None:
                block_start = seg["start"]
                last_speaker = speaker
                block_text_parts = [text]
                continue

            if speaker == last_speaker:
                block_text_parts.append(text)
            else:
                flush_block()
                block_start = seg["start"]
                last_speaker = speaker
                block_text_parts = [text]

        flush_block()


def write_text_maxqda(
    path_without_ext: Path, segments: list, word_segments: list | None = None
):
    """
    Write the processed segments to a tab-delimited text file for MAXQDA without speaker labels.
    Each line contains the truncated timestamp and transcript text.
    """
    full_path = append_affix(path_without_ext, "_maxqda", ".txt")
    texts = _segment_texts_with_pause_markers(segments, word_segments)
    with open(full_path, "w", encoding="utf-8") as txt_file:
        for idx, seg in enumerate(segments):
            timestamp = _format_maxqda_timestamp(seg["start"])
            text = texts[idx]
            txt_file.write(f"{timestamp}\t{text}\n")


def write_text_speaker_qualcoder(
    path_without_ext: Path, segments: list, word_segments: list | None = None
):
    """
    Write a transcript to link with the audio/video file in QualCoder.

    One line per segment: "[SPEAKER_00] #hh:mm:ss.mmm# text". A line holds the
    same three values as the matching row of _speaker.csv (IN, SPEAKER and
    TRANSCRIPT with <pN> pause markers), so a corrected transcript converts
    back to the Oral-History.Digital CSV line by line.

    - #hh:mm:ss.mmm# is the QualCoder timestamp that keeps the milliseconds.
      QualCoder finds it anywhere in a line.
    - [SPEAKER_00] is QualCoder's "[Name]" speaker identifier. It has to start
      the line: "Mark speakers" only finds it there, unless "Filter time
      stamps" is ticked, which is off by default. Segments without a speaker
      (diarization off) get no label.
    """
    full_path = append_affix(path_without_ext, "_qualcoder", ".txt")
    texts = _segment_texts_with_pause_markers(
        segments, word_segments, marker_formatter=_format_pause_marker_tag_floor
    )
    with open(full_path, "w", encoding="utf-8") as txt_file:
        for seg, text in zip(segments, texts):
            _, timestamp = format_timestamp(seg["start"])
            speaker = seg.get("speaker", "")
            label = f"[{speaker}] " if speaker else ""
            txt_file.write(f"{label}#{timestamp}# {text}\n")


def write_rtf(path_without_ext: Path, segments: list):
    """
    Write the processed segments to an RTF file.
    This file will contain only the transcribed text of each segment.
    """
    full_path = append_suffix(path_without_ext, ".rtf")
    with open(full_path, "w", encoding="utf-8") as rtf_file:
        # RTF header
        rtf_file.write("{\\rtf1\\ansi\\ansicpg1252\\cocoartf2580\\cocoasubrtf220\n")
        rtf_file.write("{\\fonttbl\\f0\\fswiss\\fcharset0 Helvetica;}\n")
        rtf_file.write("{\\colortbl;\\red255\\green255\\blue255;}\n")
        rtf_file.write("\\margl1440\\margr1440\\vieww11520\\viewh8400\\viewkind0\n")
        rtf_file.write(
            "\\pard\\tx720\\tx1440\\tx2160\\tx2880\\tx3600\\tx4320\\tx5040\\tx5760\\tx6480\\tx7200\\tx7920\\tx8640\\pardirnatural\\partightenfactor0\n\n"
        )
        rtf_file.write("\\f0\\fs24 \\cf0 ")

        # Write text content
        for seg in segments:
            if "text" in seg:
                # Properly encode special characters including umlauts
                text = encode_rtf_text(seg["text"])
                rtf_file.write(f"{text}\\par\n")

        # RTF footer
        rtf_file.write("}")


def write_rtf_speaker(path_without_ext: Path, segments: list):
    """
    Write the processed segments to an RTF file with speaker markings.
    This file will contain the transcribed text of each segment with speaker information.
    """
    full_path = append_affix(path_without_ext, "_speaker", ".rtf")
    with open(full_path, "w", encoding="utf-8") as rtf_file:
        # RTF header
        rtf_file.write("{\\rtf1\\ansi\\ansicpg1252\\cocoartf2580\\cocoasubrtf220\n")
        rtf_file.write(
            "{\\fonttbl\\f0\\fswiss\\fcharset0 Helvetica;\\f1\\fswiss\\fcharset0 Helvetica-Bold;}\n"
        )
        rtf_file.write(
            "{\\colortbl;\\red255\\green255\\blue255;\\red0\\green0\\blue0;}\n"
        )
        rtf_file.write("\\margl1440\\margr1440\\vieww11520\\viewh8400\\viewkind0\n")
        rtf_file.write(
            "\\pard\\tx720\\tx1440\\tx2160\\tx2880\\tx3600\\tx4320\\tx5040\\tx5760\\tx6480\\tx7200\\tx7920\\tx8640\\pardirnatural\\partightenfactor0\n\n"
        )

        last_speaker = ""
        block_parts: list[str] = []

        def flush_block():
            # Emit the accumulated speaker block as a single paragraph.
            if block_parts:
                rtf_file.write(f"{' '.join(block_parts).strip()}\\par\n")
                block_parts.clear()

        for seg in segments:
            speaker = seg.get("speaker", "")
            text = encode_rtf_text(seg["text"])

            # Line breaks only on speaker change: flush the previous block,
            # then write the new speaker label.
            if speaker != last_speaker:
                flush_block()
                speaker_encoded = encode_rtf_text(speaker)
                rtf_file.write(f"\\f1\\b \\cf0 {speaker_encoded}:\\f0\\b0\\par\n")
                last_speaker = speaker

            # Merge consecutive same-speaker segments into one paragraph
            block_parts.append(text)

        flush_block()

        # RTF footer
        rtf_file.write("}")


def write_rtf_timestamps(path_without_ext: Path, segments: list):
    """
    Write the processed segments to an RTF file with speaker markings and timestamps.
    This file will contain the transcribed text of each segment with speaker information
    and start/end timestamps for each segment.
    """
    full_path = append_affix(path_without_ext, "_timestamps", ".rtf")
    with open(full_path, "w", encoding="utf-8") as rtf_file:
        # RTF header
        rtf_file.write("{\\rtf1\\ansi\\ansicpg1252\\cocoartf2580\\cocoasubrtf220\n")
        rtf_file.write(
            "{\\fonttbl\\f0\\fswiss\\fcharset0 Helvetica;\\f1\\fswiss\\fcharset0 Helvetica-Bold;}\n"
        )
        rtf_file.write(
            "{\\colortbl;\\red255\\green255\\blue255;\\red0\\green0\\blue0;}\n"
        )
        rtf_file.write("\\margl1440\\margr1440\\vieww11520\\viewh8400\\viewkind0\n")
        rtf_file.write(
            "\\pard\\tx720\\tx1440\\tx2160\\tx2880\\tx3600\\tx4320\\tx5040\\tx5760\\tx6480\\tx7200\\tx7920\\tx8640\\pardirnatural\\partightenfactor0\n\n"
        )

        last_speaker = ""
        for seg in segments:
            # Get formatted timestamps
            _, start_time = format_timestamp(seg["start"])
            _, end_time = format_timestamp(seg["end"])

            speaker = seg.get("speaker", "")
            text = encode_rtf_text(seg["text"])

            # Only write the speaker when it changes
            if speaker != last_speaker:
                speaker_encoded = encode_rtf_text(speaker)
                rtf_file.write(f"\\f1\\b \\cf0 {speaker_encoded}:\\f0\\b0\\par\n")
                last_speaker = speaker

            # Write timestamps and text
            timestamp = f"[{start_time} --> {end_time}]"
            timestamp_encoded = encode_rtf_text(timestamp)
            rtf_file.write(f"\\f1\\i {timestamp_encoded}\\f0\\i0\\par\n")
            rtf_file.write(f"{text}\\par\n\\par\n")

        # RTF footer
        rtf_file.write("}")


def encode_rtf_text(text):
    """
    Encode text for proper RTF representation, including umlauts and special characters.
    """
    result = ""
    for char in text:
        # Handle RTF control characters
        if char in "\\{}":
            result += f"\\{char}"
        # Handle umlauts and special characters by using their unicode representation
        elif ord(char) > 127:
            result += f"\\u{ord(char)}?"  # The '?' is a replacement char for non-Unicode readers
        else:
            result += char
    return result


def write_csv(
    path_without_ext: Path,
    segments: list,
    delimiter="\t",
    speaker_column=False,
    write_header=False,
    word_segments: list | None = None,
    pause_formatter=_format_pause_marker_tag_floor,
    include_pause_markers: bool = True,
):
    """
    Write the processed segments to a CSV file.
    This file will contain the start timestamps of each segment in the
    first column, optionally a "SPEAKER" column, and the
    transcribed text of each segment in the last column.
    """
    fieldnames = (
        ["IN", "SPEAKER", "TRANSCRIPT"] if speaker_column else ["IN", "TRANSCRIPT"]
    )

    full_path = append_suffix(path_without_ext, ".csv")

    texts = None
    if include_pause_markers and speaker_column and word_segments:
        texts = _segment_texts_with_pause_markers(
            segments,
            word_segments,
            marker_formatter=pause_formatter,
        )

    with open(full_path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames, delimiter=delimiter)

        if write_header:
            writer.writeheader()

        for idx, seg in enumerate(segments):
            _, timecode = format_timestamp(seg["start"])
            text = texts[idx] if texts is not None else seg["text"]

            if speaker_column:
                row = {
                    "IN": timecode,
                    "SPEAKER": seg.get("speaker", ""),
                    "TRANSCRIPT": text,
                }
            else:
                row = {"IN": timecode, "TRANSCRIPT": text}

            writer.writerow(row)


def write_word_segments_csv(
    path_without_ext: Path, word_segments: list, delimiter="\t"
):
    """Write the processed word segments to a CSV file."""
    fieldnames = ["WORD", "START", "END", "SCORE"]
    full_path = append_suffix(path_without_ext, ".csv")
    with open(full_path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames, delimiter=delimiter)
        writer.writeheader()

        for word_seg in word_segments:
            _, timecode_start = format_timestamp(word_seg["start"])
            _, timecode_end = format_timestamp(word_seg["end"])
            word = word_seg["word"]
            score = word_seg.get("score", "values approximately calculated")
            row = {
                "WORD": word,
                "START": timecode_start,
                "END": timecode_end,
                "SCORE": score,
            }
            writer.writerow(row)


def write_json(path_without_ext: Path, segments: list):
    """Write a dictionary as a JSON file."""
    full_path = append_suffix(path_without_ext, ".json")
    with open(full_path, "w", encoding="utf-8") as f:
        json.dump(segments, f, indent=4, ensure_ascii=False)


def write_pdf(path_without_ext: Path, segments: list):
    """Write a PDF file with the transcript text."""
    template = env.get_template("pdf_template.html")
    normalized_filename = normalize("NFC", path_without_ext.name)
    segments_for_template = prepare_segments_for_template(
        segments, include_timestamps=False
    )

    html_content = template.render(
        lang="en", filename=normalized_filename, segments=segments_for_template
    )

    full_path = append_suffix(path_without_ext, ".pdf")
    base_url = str(Path(__file__).resolve().parent.parent)
    _write_pdfa_2a_from_html(
        html_content,
        full_path,
        base_url=base_url,
    )


def write_pdf_timestamps(path_without_ext: Path, segments: list):
    """Write a PDF file with the transcript text and timestamps."""
    template = env.get_template("pdf_template.html")
    normalized_filename = normalize("NFC", path_without_ext.name)
    segments_for_template = prepare_segments_for_template(
        segments, include_timestamps=True
    )

    html_content = template.render(
        lang="en", filename=normalized_filename, segments=segments_for_template
    )

    full_path = append_affix(path_without_ext, "_timestamps", ".pdf")
    base_url = str(Path(__file__).resolve().parent.parent)
    _write_pdfa_2a_from_html(
        html_content,
        full_path,
        base_url=base_url,
    )


def _write_pdfa_2a_from_html(
    html_content: str,
    full_path: Path,
    *,
    base_url: str,
) -> None:
    """Render HTML to PDF/A-2a using WeasyPrint."""
    try:
        from weasyprint import HTML
    except ImportError as exc:
        raise RuntimeError(
            "WeasyPrint is required for PDF export. Install Python dependency "
            "'weasyprint==68.0' and required system libraries (Pango/HarfBuzz/Cairo)."
        ) from exc

    full_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        HTML(string=html_content, base_url=base_url).write_pdf(
            target=str(full_path),
            pdf_variant="pdf/a-2a",
            pdf_tags=True,
            srgb=True,
            custom_metadata=True,
        )
    except Exception as exc:
        raise RuntimeError(f"PDF/A-2a rendering failed for '{full_path}': {exc}") from exc


def prepare_segments_for_template(
    segments: list, include_timestamps: bool = False
) -> list:
    """
    Transform the segment data for the template that is used for
    creating the PDF file.
    """
    segments_for_template = []
    last_speaker = ""
    for segment in segments:
        new_segment = {"text": segment["text"]}
        speaker = segment.get("speaker", "")
        if speaker != last_speaker:
            if speaker:
                new_segment["speaker"] = speaker
            last_speaker = speaker

        if include_timestamps:
            start = segment.get("start")
            end = segment.get("end")
            if start is not None and end is not None:
                _, start_time = format_timestamp(start)
                _, end_time = format_timestamp(end)
                new_segment["timestamp"] = f"[{start_time} --> {end_time}]"

        segments_for_template.append(new_segment)

    return segments_for_template


def write_ods(path_without_ext: Path, segments: list):
    """
    Write the processed segments to an ODS file.
    """
    fieldnames = ["IN", "SPEAKER", "TRANSCRIPT"]

    rows = []
    rows.append(fieldnames)

    for segment in segments:
        _, timecode = format_timestamp(segment["start"])
        row = [timecode, segment.get("speaker", ""), segment["text"]]
        rows.append(row)

    data = OrderedDict()
    data.update({"Sheet 1": rows})

    full_path = append_suffix(path_without_ext, ".ods")
    save_data(str(full_path), data)


def write_odt(path_without_ext: Path, segments: list):
    """
    Write the processed segments to an ODT (OpenDocument Text) file with speaker markings and timestamps.
    This file will contain the transcribed text of each segment with speaker information
    and start/end timestamps for each segment.
    Uses standard libraries to create the ODT file structure.
    """
    import zipfile
    import io

    full_path = append_suffix(path_without_ext, ".odt")

    # Create a new zip file (ODT is a zip file with XML content)
    with zipfile.ZipFile(full_path, "w") as odt_zip:
        # Add mimetype file (must be first and uncompressed)
        odt_zip.writestr(
            "mimetype",
            "application/vnd.oasis.opendocument.text",
            compress_type=zipfile.ZIP_STORED,
        )

        # Add META-INF/manifest.xml
        manifest_xml = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">
 <manifest:file-entry manifest:media-type="application/vnd.oasis.opendocument.text" manifest:full-path="/"/>
 <manifest:file-entry manifest:media-type="text/xml" manifest:full-path="content.xml"/>
 <manifest:file-entry manifest:media-type="text/xml" manifest:full-path="styles.xml"/>
 <manifest:file-entry manifest:media-type="text/xml" manifest:full-path="meta.xml"/>
</manifest:manifest>"""
        odt_zip.writestr("META-INF/manifest.xml", manifest_xml)

        # Add meta.xml
        meta_xml = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" 
                     xmlns:dc="http://purl.org/dc/elements/1.1/">
 <office:meta>
  <dc:title>Transcript</dc:title>
  <dc:description>Transcription with speaker markings and timestamps</dc:description>
  <dc:creator>Automatic Speech Recognition</dc:creator>
 </office:meta>
</office:document-meta>"""
        odt_zip.writestr("meta.xml", meta_xml)

        # Add styles.xml
        styles_xml = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
                       xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
                       xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
                       xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
 <office:styles>
  <style:style style:name="Bold" style:family="text">
   <style:text-properties fo:font-weight="bold"/>
  </style:style>
  <style:style style:name="Italic" style:family="text">
   <style:text-properties fo:font-style="italic"/>
  </style:style>
 </office:styles>
</office:document-styles>"""
        odt_zip.writestr("styles.xml", styles_xml)

        # Create content.xml with the actual content
        content_buffer = io.StringIO()
        content_buffer.write("""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
                       xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
                       xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0">
 <office:body>
  <office:text>
""")

        # Add the transcript content
        last_speaker = ""
        for seg in segments:
            # Get formatted timestamps
            _, start_time = format_timestamp(seg["start"])
            _, end_time = format_timestamp(seg["end"])

            speaker = seg.get("speaker", "")
            # Escape XML special characters
            text = (
                seg["text"]
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
                .replace("'", "&apos;")
            )
            timestamp = f"[{start_time} --> {end_time}]"

            # Only write the speaker when it changes
            if speaker != last_speaker:
                escaped_speaker = (
                    speaker.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                    .replace('"', "&quot;")
                    .replace("'", "&apos;")
                )
                content_buffer.write(
                    f'  <text:p><text:span text:style-name="Bold">{escaped_speaker}:</text:span></text:p>\n'
                )
                last_speaker = speaker

            # Write timestamp and text
            content_buffer.write(
                f'  <text:p><text:span text:style-name="Italic">{timestamp}</text:span></text:p>\n'
            )
            content_buffer.write(f"  <text:p>{text}</text:p>\n")
            content_buffer.write("  <text:p></text:p>\n")  # Empty paragraph for spacing

        content_buffer.write("""  </office:text>
 </office:body>
</office:document-content>""")

        # Add content.xml to the zip file
        odt_zip.writestr("content.xml", content_buffer.getvalue())


def write_tei_xml(
    path_without_ext: Path,
    segments: list,
    summaries: dict = None,
):
    """
    Write TEI XML file
    """
    full_path = append_suffix(path_without_ext, ".tei.xml")
    converter = WhisperToTEIConverter()
    tei_xml_content = converter.convert(segments, full_path.name, summaries=summaries)
    with open(full_path, "w", encoding="utf-8") as xml_file:
        xml_file.write(tei_xml_content)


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
    from config.logger import logger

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
    unprocessed_whisperx_output: list,
    processed_whisperx_output: list,
    llm_output: dict = None,
):
    segments = processed_whisperx_output["segments"]
    word_segments = unprocessed_whisperx_output["word_segments"]

    """Write all types of output files."""

    # 1. WhisperX output files
    write_vtt(base_path, segments)
    write_word_segments_vtt(append_affix(base_path, "_word_segments"), word_segments)
    write_srt(base_path, segments)
    write_text(base_path, segments)
    write_text_speaker(base_path, segments)
    write_text_speaker_tab(base_path, segments)
    write_text_speaker_maxqda(base_path, segments, word_segments)
    write_text_speaker_segment_maxqda(base_path, segments, word_segments)
    write_text_maxqda(base_path, segments, word_segments)
    write_text_speaker_qualcoder(base_path, segments, word_segments)
    write_rtf(base_path, segments)
    write_rtf_speaker(base_path, segments)
    write_rtf_timestamps(base_path, segments)
    write_odt(base_path, segments)  # Added new ODT function
    write_pdf(base_path, segments)
    write_pdf_timestamps(base_path, segments)
    write_csv(
        base_path,
        segments,
        delimiter="\t",
        speaker_column=False,
        write_header=False,
    )
    write_csv(
        append_affix(base_path, "_speaker"),
        segments,
        delimiter="\t",
        speaker_column=True,
        write_header=True,
        word_segments=word_segments,
        pause_formatter=_format_pause_marker_tag_floor,
    )
    write_csv(
        append_affix(base_path, "_speaker_nopause"),
        segments,
        delimiter="\t",
        speaker_column=True,
        write_header=True,
        word_segments=word_segments,
        include_pause_markers=False,
    )
    write_word_segments_csv(
        append_affix(base_path, "_word_segments"),
        word_segments,
        delimiter="\t",
    )
    write_json(base_path, processed_whisperx_output)
    write_json(
        append_affix(base_path, "_unprocessed"),
        unprocessed_whisperx_output,
    )
    write_ods(base_path, segments)

    # Extract summaries for TEI if summarization is enabled
    config = get_config()
    use_summarization = config["llm_meta"].get("use_summarization", False)
    summaries = None
    if use_summarization and llm_output:
        summaries = llm_output.get("summaries")
    write_tei_xml(base_path, segments, summaries=summaries)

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
