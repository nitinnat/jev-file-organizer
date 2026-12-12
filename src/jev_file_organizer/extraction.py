import io
import logging
import os
import re
from pathlib import Path

from .cache import ExtractionCache
from .models import FileEvidence
from .privacy import PrivacyPolicy

# magika, imported by markitdown, calls load_dotenv() at import time.
_dotenv_disabled = os.environ.get("PYTHON_DOTENV_DISABLED")
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
from markitdown import (  # noqa: E402
    PRIORITY_GENERIC_FILE_FORMAT,
    DocumentConverterResult,
    MarkItDown,
    StreamInfo,
    UnsupportedFormatException,
)
from markitdown.converters import (  # noqa: E402
    CsvConverter,
    DocxConverter,
    EpubConverter,
    HtmlConverter,
    IpynbConverter,
    OutlookMsgConverter,
    PdfConverter,
    PlainTextConverter,
    PptxConverter,
    RssConverter,
    XlsConverter,
    XlsxConverter,
    ZipConverter,
)

os.environ.pop("PYTHON_DOTENV_DISABLED")
if _dotenv_disabled is not None:
    os.environ["PYTHON_DOTENV_DISABLED"] = _dotenv_disabled

logger = logging.getLogger(__name__)


MAX_CONVERT_BYTES = 32 * 1024 * 1024
TEXT_SUFFIXES = frozenset({".csv", ".tsv", ".txt", ".md", ".json", ".log", ".xml", ".html", ".htm"})
PAGE_MARKER = re.compile(r"(?=<!-- Slide number: \d+ -->)")


class TextExtractor:
    def __init__(
        self,
        root: Path,
        max_chars: int = 12_000,
        max_pages: int = 5,
        cache_enabled: bool = True,
        refresh_cache: bool = False,
        privacy: PrivacyPolicy | None = None,
    ) -> None:
        self._converter = local_converter()
        self._max_chars = max_chars
        self._max_pages = max_pages
        self._privacy = privacy or PrivacyPolicy()
        self.cache = ExtractionCache(
            root,
            enabled=cache_enabled,
            refresh=refresh_cache,
            max_pages=max_pages,
            max_chars=max_chars,
            policy_key=self._privacy.cache_key,
        )

    def extract(self, path: Path) -> FileEvidence:
        size = path.stat().st_size
        logger.info("[EXTRACT] start path=%s size=%d", path, size)
        if cached := self.cache.get(path):
            logger.info("[EXTRACT] cache_hit path=%s chars=%d", path, len(cached.content))
            return cached
        if size > MAX_CONVERT_BYTES and path.suffix.lower() not in TEXT_SUFFIXES:
            content = path.name
            extraction = "filename_too_large"
        else:
            try:
                content = self._convert(path, size).markdown.strip()
                extraction = "markitdown"
            except UnsupportedFormatException:
                content = path.name
                extraction = "filename_unsupported"
            except Exception as error:
                logger.warning(
                    "[EXTRACT] conversion_failed path=%s error_type=%s",
                    path,
                    type(error).__name__,
                )
                content = path.name
                extraction = "filename_conversion_error"

        content = self._privacy.redact(
            limit_pages(content, self._max_pages)[: self._max_chars] or path.name
        )
        evidence = FileEvidence(path=path, content=content, extraction=extraction)
        self.cache.put(evidence)
        logger.info(
            "[EXTRACT] complete path=%s method=%s chars=%d",
            path,
            extraction,
            len(content),
        )
        return evidence

    def _convert(self, path: Path, size: int) -> DocumentConverterResult:
        if size <= MAX_CONVERT_BYTES:
            return self._converter.convert_local(path)
        with path.open("rb") as stream:
            head = stream.read(self._max_chars * 8)
        logger.info("[EXTRACT] bounded_read path=%s bytes=%d", path, len(head))
        return self._converter.convert_stream(
            io.BytesIO(head),
            stream_info=StreamInfo(extension=path.suffix.lower(), filename=path.name),
        )

    def flush(self) -> None:
        self.cache.flush()


def local_converter() -> MarkItDown:
    converter = MarkItDown(enable_builtins=False, enable_plugins=False)
    for generic in (PlainTextConverter(), ZipConverter(markitdown=converter), HtmlConverter()):
        converter.register_converter(generic, priority=PRIORITY_GENERIC_FILE_FORMAT)
    for specific in (
        RssConverter(),
        DocxConverter(),
        XlsxConverter(),
        XlsConverter(),
        PptxConverter(),
        IpynbConverter(),
        PdfConverter(),
        OutlookMsgConverter(),
        EpubConverter(),
        CsvConverter(),
    ):
        converter.register_converter(specific)
    return converter


def limit_pages(content: str, max_pages: int) -> str:
    form_feed_pages = content.split("\f")
    if len(form_feed_pages) > 1:
        return "\n\n".join(form_feed_pages[:max_pages]).strip()
    marked_pages = PAGE_MARKER.split(content)
    if len(marked_pages) > 1:
        return (marked_pages[0] + "".join(marked_pages[1 : max_pages + 1])).strip()
    return content
