from __future__ import annotations

import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


def _load_dotenv(path: Path) -> None:
    """.env의 KEY=VALUE를 읽어 os.environ에 없는 값만 채운다."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_dotenv(Path(__file__).resolve().parent / ".env")

DEFAULT_LLM_ENDPOINT = os.getenv("LLM_ENDPOINT") or "https://endpoint.access.furiosa.dev/v1"
DEFAULT_LLM_MODEL = os.getenv("LLM_MODEL") or "furiosa-ai/gpt-oss-120b"
DEFAULT_LLM_API_KEY = os.getenv("LLM_API_KEY", "")


@dataclass
class CrawlConfig:
    start_url: str = "https://www.mnd.go.kr/mnd/173/subview.do"
    output_root: str = "data/runs"
    category: str = "전체"
    year_start: int | None = None
    year_end: int | None = None
    title_keywords: list[str] = field(default_factory=list)
    headless: bool = True
    overwrite: bool = False
    max_pages: int = 0
    max_items: int = 0
    delay_sec: float = 1.2
    timeout_ms: int = 30_000
    convert_to_pdf: bool = True
    enable_rag: bool = True
    chunk_size: int = 1200
    chunk_overlap: int = 150
    use_llm: bool = False
    llm_endpoint: str = DEFAULT_LLM_ENDPOINT
    llm_api_key: str = ""
    llm_model: str = DEFAULT_LLM_MODEL
    llm_provider: str = "api"

    def __post_init__(self) -> None:
        if (self.year_start is None) != (self.year_end is None):
            raise ValueError("수집 시작 연도와 종료 연도를 함께 지정하세요.")
        if self.year_start is not None and not (1900 <= self.year_start <= self.year_end <= 2100):
            raise ValueError("수집 연도 범위가 올바르지 않습니다.")
        # 빈 값으로 들어오면 기본값(.env 포함)으로 대체한다. 단, .env의 API 키는 .env가
        # 가리키는 엔드포인트에만 쓴다. 호출자가 다른 엔드포인트를 지정했는데 키를 비웠다면
        # 그 키를 엉뚱한(공격자가 지정한) 서버로 보내면 안 되므로 비워 둔다 — 그 요청은
        # 401로 바로 실패해 원인이 드러난다(SSRF로 실제 키가 빠져나가는 것을 막는다).
        using_default_endpoint = (not self.llm_endpoint) or self.llm_endpoint == DEFAULT_LLM_ENDPOINT
        self.llm_endpoint = self.llm_endpoint or DEFAULT_LLM_ENDPOINT
        if not self.llm_api_key and using_default_endpoint:
            self.llm_api_key = DEFAULT_LLM_API_KEY
        self.llm_model = self.llm_model or DEFAULT_LLM_MODEL

    def public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d.get("llm_api_key"):
            d["llm_api_key"] = "********"
        return d


@dataclass
class AttachmentRecord:
    display_title: str
    source_url: str
    original_name: str
    local_path: str
    extension: str
    content_type: str
    size_bytes: int
    sha256: str
    converted_pdf_path: str = ""
    extraction_status: str = ""
    error: str = ""


@dataclass
class DocumentRecord:
    document_id: str
    list_page: int
    title: str
    department: str
    publication_date: str
    category: str
    toc: str
    source_url: str
    list_url: str
    attachments: list[AttachmentRecord] = field(default_factory=list)
    original_text: str = ""
    original_text_path: str = ""
    rag_chunks_path: str = ""
    status: str = "OK"
    error: str = ""
    downloaded_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["attachments"] = [asdict(a) for a in self.attachments]
        return d
