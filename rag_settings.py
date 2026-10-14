"""질의응답(RAG) 조정값: 답변 길이, 근거 수, 검색 후보 수 등.

웹 관리자 설정 탭에서 바꾸며 data/rag-settings.json 에 저장한다. 파일이 없으면 기본값(이전의 고정값)을 쓴다.
저장한 값은 서버를 다시 시작하지 않아도 다음 질문부터 적용된다.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from performance import write_json

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
STYLE_LABELS = {"report": "보고서", "brief": "간결"}
# 한국어 근거 글의 토큰 수 어림값. 실측: 근거 8개×700자가 약 2,900토큰(qwen3 토크나이저).
# 실측(2026-10-14, qwen3:14b): 본문 0.64, 표 0.74, 섞인 근거 0.76 토큰/자. 예전 값 0.55 는 20~35% 적게 셌다.
TOKENS_PER_CHAR = 0.75
# 근거마다 붙는 출처 표시줄("[1] 제목 | p.20 | 본문 | 장절")의 어림 길이
SOURCE_LABEL_CHARS = 80

LENGTH, SOURCES, SEARCH, TREND, FIGURE = "답변 길이", "근거", "검색", "추이 질문", "도표 이미지"


def _field(default, group: str, title: str, description: str, **bounds):
    return Field(default, title=title, description=description, json_schema_extra={"group": group}, **bounds)


class RagSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    report_max_tokens: int = _field(2500, LENGTH, "보고서 답변 길이 상한 (토큰)",
        "보고서 형식 답변이 쓸 수 있는 최대 토큰 수. 한국어는 1토큰이 대략 1.5~2자다. 이 값에 닿으면 답변이 중간에 끊긴다.",
        ge=256, le=16000)
    brief_max_tokens: int = _field(1500, LENGTH, "간결 답변 길이 상한 (토큰)",
        "간결 형식 답변이 쓸 수 있는 최대 토큰 수.", ge=256, le=16000)

    report_k: int = _field(8, SOURCES, "보고서 근거 수", "보고서 형식에서 모델에 주는 근거(청크) 수.", ge=1, le=20)
    brief_k: int = _field(6, SOURCES, "간결 근거 수", "간결 형식에서 모델에 주는 근거(청크) 수.", ge=1, le=20)
    context_chars_api: int = _field(1100, SOURCES, "근거당 글자 수 — API 모델",
        "답변 모델이 모두 API일 때 근거 하나에서 모델에 주는 글자 수.", ge=200, le=6000)
    context_chars_local_report: int = _field(600, SOURCES, "근거당 글자 수 — 로컬 모델·보고서",
        "로컬 모델로 보고서를 쓸 때 근거 하나에서 주는 글자 수. 로컬 모델은 문맥이 작아 근거가 길면 답변 자리가 줄어든다.",
        ge=200, le=6000)
    context_chars_local_brief: int = _field(700, SOURCES, "근거당 글자 수 — 로컬 모델·간결",
        "로컬 모델로 간결 답변을 쓸 때 근거 하나에서 주는 글자 수.", ge=200, le=6000)
    spare_hits: int = _field(6, SOURCES, "여분 근거 수",
        "글자가 깨진 근거를 빼고도 근거 수를 채우도록 더 가져오는 수.", ge=0, le=20)

    search_candidates: int = _field(40, SEARCH, "검색 후보 수",
        "벡터 검색과 키워드 검색이 각각 가져오는 후보 수. 늘리면 놓치는 문서는 줄고 검색은 느려진다.", ge=10, le=200)
    rerank_top: int = _field(20, SEARCH, "리랭킹 대상 수",
        "리랭커를 쓸 때 다시 정렬하는 상위 후보 수. 리랭킹 시간이 이 수에 비례한다.", ge=5, le=100)
    # 실측(2026-10-14, Qwen3-Reranker-0.6B): 답이 있는 질문의 최고 점수 0.99 이상, 범위 밖 질문(날씨·코드·스포츠) 0.01 이하.
    min_relevance: float = _field(0.3, SEARCH, "관련도 최소 점수",
        "리랭커를 쓸 때, 가장 관련 높은 근거의 점수가 이보다 낮으면 모델에 묻지 않고 '제공된 자료에서 확인할 수 없습니다'로 답한다. "
        "0이면 끈다. 리랭커를 쓰지 않으면 적용되지 않는다.", ge=0, le=1)

    trend_pool: int = _field(20, TREND, "추이 질문 후보 수",
        "'변화·추이·역대' 같은 질문에서 여러 연도의 자료를 고르기 위해 가져오는 후보 수.", ge=5, le=100)
    trend_per_document: int = _field(2, TREND, "문서당 근거 수",
        "추이 질문에서 한 문서(판)에서 고르는 최대 근거 수. 작을수록 여러 연도가 고르게 들어간다.", ge=1, le=10)
    trend_min_sources: int = _field(8, TREND, "추이 질문 최소 근거 수",
        "추이 질문은 형식별 근거 수가 이보다 작아도 이만큼 준다.", ge=1, le=20)

    figure_images: bool = _field(True, FIGURE, "도표 이미지를 모델에 함께 보내기",
        "상위 근거가 도표면 원본 이미지를 비전 모델에 함께 준다. 끄면 텍스트 모델이 도표 설명만으로 답한다.")
    figure_score_min: float = _field(0.95, FIGURE, "도표 이미지 사용 기준 점수",
        "1위가 아닌 도표는 검색 점수가 이 값 이상일 때만 이미지를 쓴다(무관한 도표 방지).", ge=0, le=1)

    @model_validator(mode="after")
    def check_counts(self):
        if self.rerank_top > self.search_candidates:
            raise ValueError("리랭킹 대상 수는 검색 후보 수 이하여야 합니다.")
        needed = max(self.report_k, self.brief_k) + self.spare_hits
        if needed > self.rerank_top:
            raise ValueError(f"리랭킹 대상 수는 근거 수 + 여분 근거 수({needed}) 이상이어야 합니다.")
        if self.trend_pool > self.rerank_top:
            raise ValueError("추이 질문 후보 수는 리랭킹 대상 수 이하여야 합니다.")
        if self.trend_pool < self.trend_min_sources:
            raise ValueError("추이 질문 후보 수는 추이 질문 최소 근거 수 이상이어야 합니다.")
        return self


def field_specs() -> list[dict]:
    """관리자 화면이 입력 칸을 그리는 데 쓰는 항목 설명. 이름·범위·기본값의 출처는 RagSettings 하나다."""
    properties = RagSettings.model_json_schema()["properties"]
    keys = ("title", "description", "type", "group", "default", "minimum", "maximum")
    return [{"name": name, **{k: properties[name][k] for k in keys if k in properties[name]}}
            for name in RagSettings.model_fields]


def context_chars(settings: RagSettings, style: str, local: bool) -> int:
    if not local:
        return settings.context_chars_api
    return settings.context_chars_local_report if style == "report" else settings.context_chars_local_brief


def runtime_values(settings: RagSettings, style: str, local: bool) -> dict:
    """질문 한 건에 쓸 값. local 은 답변 모델(텍스트·비전) 중 하나라도 로컬인지다."""
    return {"tuning": settings, "k": getattr(settings, f"{style}_k"),
            "max_tokens": getattr(settings, f"{style}_max_tokens"),
            "context_chars": context_chars(settings, style, local)}


def budget(settings: RagSettings, *, local: bool, context_tokens: int | None, prompt_chars: dict[str, int]) -> list[dict]:
    """형식별 문맥 예산 어림: 입력(지시문 + 근거) + 답변 상한이 모델 문맥에 들어가는가.
    글자 수로 어림한 값이라 실제와 10~20% 차이 날 수 있다. 문맥 크기를 모르면(API 모델) fits 는 None 이다."""
    rows = []
    for style, label in STYLE_LABELS.items():
        values = runtime_values(settings, style, local)
        chars = prompt_chars[style] + values["k"] * (values["context_chars"] + SOURCE_LABEL_CHARS)
        prompt_tokens = round(chars * TOKENS_PER_CHAR)
        rows.append({"style": style, "label": label, "sources": values["k"], "context_chars": values["context_chars"],
                     "prompt_tokens": prompt_tokens, "max_tokens": values["max_tokens"], "context_tokens": context_tokens,
                     "fits": None if context_tokens is None else prompt_tokens + values["max_tokens"] <= context_tokens})
    return rows


class RagSettingsStore:
    def __init__(self, path: Path | None = None):
        self.path = path or ROOT / "data/rag-settings.json"
        self.lock = threading.Lock()

    def customized(self) -> bool:
        return self.path.exists()

    def _read(self) -> tuple[RagSettings, str]:
        """(쓸 설정, 저장된 파일을 쓰지 못한 이유). 파일이 없거나 정상이면 이유는 빈 문자열이다."""
        with self.lock:
            if not self.path.exists():
                return RagSettings(), ""
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                # 이전 버전이 남긴 모르는 항목은 버린다. 값이 범위를 벗어나면 아래에서 걸린다.
                return RagSettings(**{k: v for k, v in stored.items() if k in RagSettings.model_fields}), ""
            except (OSError, ValueError, AttributeError) as exc:   # pydantic ValidationError 는 ValueError 다
                return RagSettings(), str(exc)

    def load(self) -> RagSettings:
        settings, problem = self._read()
        if problem:
            logger.warning("%s 을 읽을 수 없어 기본값을 씁니다: %s", self.path, problem)
        return settings

    def problem(self) -> str:
        """저장된 파일이 깨졌거나 값이 맞지 않아 기본값으로 동작 중이면 그 이유."""
        return self._read()[1]

    def save(self, settings: RagSettings) -> RagSettings:
        with self.lock:
            write_json(self.path, settings.model_dump())
        return settings

    def reset(self) -> None:
        with self.lock:
            self.path.unlink(missing_ok=True)


store = RagSettingsStore()
