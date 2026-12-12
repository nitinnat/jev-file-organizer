import importlib.util
import socket
import wave
from pathlib import Path

from jev_file_organizer.extraction import TextExtractor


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

    def fail_conversion(path: Path) -> None:
        raise UnicodeDecodeError("ascii", b"\xff", 0, 1, "not ascii")

    extractor._converter.convert_local = fail_conversion

    evidence = extractor.extract(path)

    assert evidence.content == "unicode.json"
    assert evidence.extraction == "filename_conversion_error"


def test_audio_extraction_makes_no_network_request(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "tone.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00" * 8000)
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("network disabled")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)

    evidence = TextExtractor(cache_enabled=False).extract(path)

    assert importlib.util.find_spec("speech_recognition") is None
    assert attempts == []
    assert evidence.extraction == "markitdown"
