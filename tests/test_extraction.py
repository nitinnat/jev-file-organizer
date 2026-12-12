import importlib.util
import os
import subprocess
import sys
import wave
import zipfile
from pathlib import Path

from jev_file_organizer import extraction
from jev_file_organizer.extraction import TextExtractor, limit_pages
from jev_file_organizer.privacy import PrivacyPolicy


def test_extracts_supported_text_and_falls_back_for_unsupported(tmp_path: Path) -> None:
    text_file = tmp_path / "invoice.txt"
    text_file.write_text("Quarterly software invoice", encoding="utf-8")
    binary_file = tmp_path / "holiday-photo.proprietary"
    binary_file.write_bytes(bytes(range(256)) * 4)
    extractor = TextExtractor(tmp_path)

    text = extractor.extract(text_file)
    binary = extractor.extract(binary_file)

    assert "Quarterly software invoice" in text.content
    assert text.extraction == "markitdown"
    assert binary.content == "holiday-photo.proprietary"
    assert binary.extraction == "filename_unsupported"


def test_falls_back_when_markitdown_converter_crashes(tmp_path: Path) -> None:
    path = tmp_path / "unicode.json"
    path.write_text('{"label": "Pokémon"}', encoding="utf-8")
    extractor = TextExtractor(tmp_path)

    def fail_conversion(stream, stream_info) -> None:
        raise UnicodeDecodeError("ascii", b"\xff", 0, 1, "not ascii")

    extractor._converter.convert_stream = fail_conversion

    evidence = extractor.extract(path)

    assert evidence.content == "unicode.json"
    assert evidence.extraction == "filename_conversion_error"


def test_large_text_is_converted_from_a_bounded_prefix(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    path = tmp_path / "ledger.csv"
    with path.open("wb") as stream:
        stream.write(b"customer,note\n" + b"".join(b"acme,secret-%d\n" % row for row in range(100)))
        stream.truncate(64 * 1024 * 1024)
    privacy = PrivacyPolicy(redact_patterns=(r"secret-\d+",))
    extractor = TextExtractor(tmp_path, max_chars=100, privacy=privacy)

    evidence = extractor.extract(path)
    extractor.flush()
    cached = TextExtractor(tmp_path, max_chars=100, privacy=privacy).extract(path)

    assert evidence.extraction == "markitdown"
    assert evidence.content.startswith("customer,note\nacme,[REDACTED]\n")
    assert "secret-" not in evidence.content
    assert cached.extraction == "cache:markitdown"
    assert cached.content == evidence.content


def test_large_text_read_is_capped_at_the_size_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    path = tmp_path / "notes.txt"
    path.write_text("a" * 1_000 + "TAIL" * 500, encoding="utf-8")

    evidence = TextExtractor(tmp_path, max_chars=100_000).extract(path)

    assert evidence.content == "a" * 1_000


def test_large_text_cut_mid_character_keeps_complete_characters(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    path = tmp_path / "menu.txt"
    path.write_text("a" + "é" * 1_000, encoding="utf-8")

    evidence = TextExtractor(tmp_path, max_chars=100).extract(path)

    assert evidence.extraction == "markitdown"
    assert evidence.content == "a" + "é" * 99


def test_large_wide_csv_is_kept_as_bounded_text(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    path = tmp_path / "wide.csv"
    path.write_text(",".join(f"c{index}" for index in range(500)) + "\n" * 5_000)

    evidence = TextExtractor(tmp_path, max_chars=100).extract(path)

    assert evidence.extraction == "markitdown"
    assert evidence.content == ",".join(f"c{index}" for index in range(500))[:100]


def test_cached_full_conversion_of_a_now_oversized_file_is_regenerated(
    tmp_path: Path, monkeypatch
) -> None:
    large = tmp_path / "large.txt"
    large.write_text("large file " * 200, encoding="utf-8")
    small = tmp_path / "small.txt"
    small.write_text("small file", encoding="utf-8")
    warm = TextExtractor(tmp_path)
    warm.extract(large)
    warm.extract(small)
    warm.flush()
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    extractor = TextExtractor(tmp_path)

    assert extractor.extract(large).extraction == "markitdown"
    assert extractor.extract(small).extraction == "cache:markitdown"


def test_other_large_formats_fall_back_to_filename(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(extraction, "MAX_CONVERT_BYTES", 1_000)
    archive = tmp_path / "quarterly-reports.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("report.txt", "Quarterly revenue " * 200)

    evidence = TextExtractor(tmp_path).extract(archive)

    assert evidence.content == "quarterly-reports.zip"
    assert evidence.extraction == "filename_too_large"


def test_non_regular_file_is_not_opened_for_conversion(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.txt"
    os.mkfifo(fifo)

    evidence = TextExtractor(tmp_path).extract(fifo)

    assert evidence.content == "pipe.txt"
    assert evidence.extraction == "filename_unsupported"


NETWORK_GUARDED_EXTRACT = """
import socket, sys
from pathlib import Path

attempts = []

def refuse(*args, **kwargs):
    attempts.append(args)
    raise OSError("network disabled")

socket.getaddrinfo = refuse
socket.socket.connect = refuse

from jev_file_organizer.extraction import TextExtractor

extractor = TextExtractor(Path(sys.argv[1]).parent, cache_enabled=False)
for name in sys.argv[1:]:
    evidence = extractor.extract(Path(name))
    print(evidence.extraction)
print(attempts)
"""

SPEECH_RECOGNITION_STUB = """
import socket

class AudioFile:
    def __init__(self, source):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

class Recognizer:
    def record(self, source):
        return source

    def recognize_google(self, audio):
        socket.create_connection(("www.google.com", 80))
"""


def test_transcription_dependencies_are_not_installed() -> None:
    assert importlib.util.find_spec("speech_recognition") is None
    assert importlib.util.find_spec("pydub") is None


def test_audio_is_never_transcribed_even_with_speech_recognition(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "speech_recognition.py").write_text(SPEECH_RECOGNITION_STUB, encoding="utf-8")
    (stubs / "pydub.py").write_text("", encoding="utf-8")
    audio = tmp_path / "tone.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00" * 8000)
    archive = tmp_path / "recordings.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(audio, "nested/tone.wav")
    env = os.environ | {"PYTHONPATH": os.pathsep.join([str(stubs), *sys.path])}

    result = subprocess.run(
        [sys.executable, "-c", NETWORK_GUARDED_EXTRACT, str(audio), str(archive)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.splitlines() == [
        "filename_unsupported",
        "markitdown",
        "[]",
    ]


def test_limit_pages_keeps_text_before_first_slide_marker() -> None:
    content = "Deck title\n<!-- Slide number: 1 -->\nAgenda\n<!-- Slide number: 2 -->\nBudget"

    limited = limit_pages(content, 1)

    assert "Deck title" in limited
    assert "Agenda" in limited
    assert "Budget" not in limited


def test_limit_pages_ignores_comments_that_are_not_page_markers() -> None:
    content = "<!-- Pagefind ignore -->\nIntro\n<!-- Page layout -->\nBody"

    assert limit_pages(content, 1) == content
