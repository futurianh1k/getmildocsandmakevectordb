"""시연용 합성데이터를 만든다: 가상의 국방 문서 PDF → 수집 결과(documents.jsonl) → 데이터셋 → 벡터DB.

모든 문서·수치는 이 스크립트가 지어낸 것이며 실제 국방 정책·통계와 무관하다. 제목마다 [합성] 을 붙이고
페이지마다 같은 안내를 찍는다. 같은 주제를 2022·2024·2026년판에 다른 수치로 넣어 '최신판 우선',
'발간 연도 필터', '연도별 변화 질문'을 시연할 수 있게 했다.

    python scripts/make_synthetic_data.py            # demo/ 에 만든다(오프라인 임베딩 사용)
    python scripts/make_synthetic_data.py --out X    # 다른 폴더에

결과: demo/runs/<작업>/ (PDF·documents.jsonl), demo/dataset/ (청크), demo/vectordb/ (Qdrant 로컬)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402

NOTICE = "시연용 합성데이터 - 실제 국방 정책·통계와 무관함"
FONT = "krfont"   # 글자 폭을 잰 글꼴을 그대로 PDF 에 넣는다(내장 CJK 글꼴은 보는 쪽 글꼴로 바뀌어 폭이 달라진다)
BODY, SECTION, NUMBERED, CHAPTER, TITLE = 10, 13.5, 11.5, 17, 22
PAGE_W, PAGE_H, MARGIN = 595, 842, 64
SOURCE_BASE = "https://demo.invalid/synthetic/"

# ---------------------------------------------------------------------------
# 문서 내용. 블록: ("h1", 장 제목) ("h2", 절 제목) ("h3", 번호 제목) ("p", 문단) ("table", 캡션, 머리행, 행들)
# ---------------------------------------------------------------------------

WHITEPAPER = {
    2022: dict(troops="48.2", army="35.9", navy="6.8", air="5.5", budget="51.6", rd="4.6", pay="67.6",
               reserve="275", ai_units="3", drones="120", vacation="24", meal="13,000", cyber="1,050"),
    2024: dict(troops="46.5", army="34.4", navy="6.7", air="5.4", budget="55.2", rd="5.3", pay="125.0",
               reserve="262", ai_units="7", drones="340", vacation="24", meal="13,500", cyber="1,380"),
    2026: dict(troops="44.9", army="33.0", navy="6.6", air="5.3", budget="59.8", rd="6.1", pay="150.0",
               reserve="248", ai_units="15", drones="780", vacation="27", meal="14,500", cyber="1,720"),
}


def whitepaper(year: int) -> list:
    v = WHITEPAPER[year]
    prev = {2022: None, 2024: 2022, 2026: 2024}[year]
    change = ""
    if prev:
        p = WHITEPAPER[prev]
        change = (f" 이는 {prev}년판의 {p['troops']}만 명보다 {float(p['troops']) - float(v['troops']):.1f}만 명 줄어든 규모이다.")
    blocks = [
        ("h1", "제1장 안보 환경과 국방 목표"),
        ("h2", "제1절 안보 환경 평가"),
        ("p", f"{year}년 가상 안보 환경은 첨단 기술 경쟁의 심화, 인구 구조 변화에 따른 병역 자원 감소, 사이버·우주 영역의 "
              "위협 증가로 요약된다. 이 백서는 시연을 위해 지어낸 합성 문서이며 실제 정세 판단과 관계가 없다."),
        ("p", "국방 목표는 국민의 생명과 재산 보호, 영토 수호, 지역 안정 기여의 세 가지이다. 각 목표는 연도별 국방 운영 "
              "계획과 성과지표로 구체화되며, 성과지표는 매년 국방 운영 평가위원회가 점검한다."),
        ("h2", "제2절 국방 운영 기조"),
        ("p", "국방 운영 기조는 과학기술 기반 전력 강화, 병영 문화 개선, 예비전력 정예화, 민군 협력 확대로 구성된다. "
              f"{year}년에는 특히 인공지능과 무인체계를 전력 구조에 반영하는 과제를 중점적으로 추진한다."),
        ("h1", "제2장 국방 태세"),
        ("h2", "제1절 병력 구조"),
        ("h3", "1. 상비병력 규모"),
        ("p", f"{year}년 상비병력은 {v['troops']}만 명이다.{change} 병역 자원 감소에 대응하여 숙련 간부 비중을 높이고 "
              "부대 구조를 첨단 전력 중심으로 정비하고 있다."),
        ("table", f"[표 2-1] {year}년 군별 상비병력(합성)", ["구분", "병력(만 명)", "비중(%)"],
         [["육군", v["army"], f"{float(v['army']) / float(v['troops']) * 100:.1f}"],
          ["해군(해병대 포함)", v["navy"], f"{float(v['navy']) / float(v['troops']) * 100:.1f}"],
          ["공군", v["air"], f"{float(v['air']) / float(v['troops']) * 100:.1f}"],
          ["합계", v["troops"], "100.0"]]),
        ("h3", "2. 예비전력"),
        ("p", f"예비군 규모는 {v['reserve']}만 명이다. 예비전력은 동원 지정 인원과 일반 예비군으로 나누어 관리하며, "
              "과학화 예비군 훈련장을 단계적으로 확대하고 있다."),
        ("h2", "제2절 첨단 전력"),
        ("p", f"{year}년 기준 인공지능 시범부대는 {v['ai_units']}개, 운용 중인 소형 무인기는 {v['drones']}대이다. "
              f"사이버 작전 전문 인력은 {v['cyber']}명으로, 사이버 위협 탐지와 대응 훈련을 상시 수행한다."),
        ("h1", "제3장 국방 예산"),
        ("h2", "제1절 국방비 규모"),
        ("p", f"{year}년 국방비는 {v['budget']}조 원이며, 이 가운데 국방 연구개발 예산은 {v['rd']}조 원이다. "
              "국방비는 전력운영비와 방위력개선비로 나뉘며, 방위력개선비는 첨단 전력 확보에 우선 배분한다."),
        ("table", "[표 3-1] 연도별 국방비 추이(합성)", ["연도", "국방비(조 원)", "연구개발(조 원)"],
         [[str(y), WHITEPAPER[y]["budget"], WHITEPAPER[y]["rd"]] for y in sorted(WHITEPAPER) if y <= year]),
        ("h1", "제4장 장병 복지"),
        ("h2", "제1절 병사 봉급과 처우"),
        ("p", f"{year}년 병장 기준 월 봉급은 {v['pay']}만 원이다. 봉급 인상과 함께 자기개발 지원금, 전역 후 사회 진출 "
              "지원 프로그램을 운영한다."),
        ("table", "[표 4-1] 병장 월 봉급 변화(합성)", ["연도", "병장 월 봉급(만 원)"],
         [[str(y), WHITEPAPER[y]["pay"]] for y in sorted(WHITEPAPER) if y <= year]),
        ("h2", "제2절 휴가와 급식"),
        ("p", f"병사 연가는 복무 기간 중 {v['vacation']}일이며, 1인 1일 기본 급식비는 {v['meal']}원이다. "
              "급식은 장병 선호도 조사를 반영해 분기마다 식단을 조정한다."),
    ]
    return blocks


WELFARE_2025 = [
    ("h1", "제1장 안내서의 목적"),
    ("p", "이 안내서는 장병과 가족이 알아야 할 복지 제도를 한곳에 정리한 합성 문서이다. 실제 제도와 다를 수 있으며 "
          "시연용으로만 사용한다."),
    ("h1", "제2장 급여와 지원금"),
    ("h2", "제1절 계급별 월 봉급"),
    ("table", "[표 2-1] 2025년 계급별 월 봉급(합성)", ["계급", "월 봉급(만 원)"],
     [["이병", "75.0"], ["일병", "90.0"], ["상병", "110.0"], ["병장", "137.0"]]),
    ("p", "봉급은 매월 10일에 지급된다. 자기개발 지원금은 연 15만 원 한도에서 도서 구입, 자격증 응시료, 온라인 강좌에 "
          "사용할 수 있다."),
    ("h2", "제2절 전역 지원"),
    ("p", "전역 6개월 전부터 진로 상담과 취업 박람회 참가를 지원한다. 장기 복무자는 전직 교육을 최대 12개월까지 받을 수 있다."),
    ("h1", "제3장 휴가 제도"),
    ("h2", "제1절 휴가 종류"),
    ("table", "[표 3-1] 휴가 종류와 일수(합성)", ["종류", "일수", "비고"],
     [["연가", "25일", "복무 기간 전체"], ["포상휴가", "최대 10일", "지휘관 재량"],
      ["위로휴가", "최대 5일", "가족 경조사"], ["청원휴가", "필요 일수", "질병·재해"]]),
    ("p", "휴가는 부대 작전 계획에 지장이 없는 범위에서 본인이 신청하며, 연가는 분할하여 사용할 수 있다."),
    ("h1", "제4장 의료 지원"),
    ("p", "장병은 군 병원과 지정 민간 병원에서 진료를 받을 수 있다. 야간 응급 상황에는 원격 진료 상담을 24시간 운영하며, "
          "민간 병원 진료비는 본인 부담 없이 지원한다."),
]

AI_PLAN_2026 = [
    ("h1", "제1장 추진 배경"),
    ("p", "병역 자원 감소와 작전 환경의 복잡화로 인공지능 기반의 지휘 결심 지원과 무인체계 운용이 필요해졌다. 이 계획은 "
          "시연용 합성 문서이며 실제 사업 계획과 무관하다."),
    ("h1", "제2장 추진 목표"),
    ("p", "2030년까지 인공지능 시범부대를 30개로 늘리고, 전 부대에 생성형 인공지능 업무 비서를 보급하는 것을 목표로 한다. "
          "국방 인공지능 학습 데이터는 보안 등급별로 분리된 폐쇄망에서 관리한다."),
    ("h1", "제3장 중점 과제"),
    ("h2", "제1절 데이터와 인프라"),
    ("p", "국방 데이터 표준을 정비하고 부대별 데이터 저장소를 통합한다. 폐쇄망 전용 GPU 클러스터를 3단계로 구축하여 "
          "외부 인터넷 없이 모델 학습과 추론을 수행한다."),
    ("h2", "제2절 인공지능 활용"),
    ("p", "생성형 인공지능은 문서 검색, 보고서 초안 작성, 규정 질의응답에 우선 적용한다. 답변에는 근거 문서와 쪽수를 "
          "반드시 표시하고, 근거가 없는 질문에는 답하지 않도록 설계한다."),
    ("table", "[표 3-1] 단계별 추진 일정(합성)", ["단계", "기간", "주요 내용"],
     [["1단계", "2026~2027", "데이터 표준·폐쇄망 GPU 1차 구축"], ["2단계", "2028~2029", "시범부대 20개·업무 비서 보급"],
      ["3단계", "2030", "시범부대 30개·전 부대 확산"]]),
    ("h1", "제4장 위험 관리"),
    ("p", "인공지능 오답에 따른 위험을 줄이기 위해 근거 인용 검증, 수치 대조, 사람의 최종 승인 절차를 둔다. "
          "모델 변경 시에는 평가 질문 세트로 회귀 시험을 수행한다."),
]

RESERVE_2023 = [
    ("h1", "제1장 총칙"),
    ("p", "이 지침은 예비전력의 편성, 훈련, 보상에 관한 사항을 정한 합성 문서이다. 실제 법령과 무관하다."),
    ("h1", "제2장 예비군 훈련"),
    ("h2", "제1절 연차별 훈련 시간"),
    ("table", "[표 2-1] 연차별 예비군 훈련(합성)", ["연차", "훈련 유형", "시간"],
     [["1~4년차", "동원훈련", "2박 3일(28시간)"], ["5~6년차", "기본훈련", "8시간"], ["7~8년차", "원격교육", "4시간"]]),
    ("p", "동원훈련은 지정된 동원 부대에 입소하여 실시하며, 기본훈련은 지역 예비군 훈련장에서 하루 동안 실시한다."),
    ("h2", "제2절 훈련 보상"),
    ("p", "2023년 동원훈련 보상비는 1인당 8만 2천 원이며, 기본훈련 참가자에게는 교통비와 중식을 제공한다."),
    ("h1", "제3장 과학화 훈련장"),
    ("p", "과학화 예비군 훈련장은 영상 모의 사격, 마일즈 장비, 자동 채점 시스템을 갖춘다. 2023년 기준 18개소를 운영한다."),
]

DOCS = [
    {"title": f"[합성] {y} 국방백서", "year": y, "date": f"{y}-02-15", "blocks": whitepaper(y), "category": "백서"}
    for y in (2022, 2024, 2026)
] + [
    {"title": "[합성] 2025 장병 복지 안내서", "year": 2025, "date": "2025-03-02", "blocks": WELFARE_2025, "category": "안내서"},
    {"title": "[합성] 2026 국방 AI 전환 추진계획", "year": 2026, "date": "2026-01-20", "blocks": AI_PLAN_2026, "category": "계획"},
    {"title": "[합성] 2023 예비전력 운영 지침", "year": 2023, "date": "2023-04-10", "blocks": RESERVE_2023, "category": "지침"},
]


# ---------------------------------------------------------------------------
# PDF 그리기
# ---------------------------------------------------------------------------

class Writer:
    def __init__(self, title: str):
        self.doc = pymupdf.open()
        self.font = pymupdf.Font("korea")
        self.title = title
        self.page = None
        self.y = 0.0
        self.new_page()

    def new_page(self) -> None:
        self.page = self.doc.new_page(width=PAGE_W, height=PAGE_H)
        self.page.insert_font(fontname=FONT, fontbuffer=self.font.buffer)
        self.page.insert_text((PAGE_W / 2 - 6, PAGE_H - 30), str(len(self.doc)), fontname=FONT, fontsize=8)
        self.y = 72.0

    def need(self, height: float) -> None:
        if self.y + height > PAGE_H - 60:
            self.new_page()

    def wrap(self, text: str, size: float, width: float) -> list[str]:
        lines, line = [], ""
        for word in text.split(" "):
            trial = f"{line} {word}".strip()
            if line and self.font.text_length(trial, fontsize=size) > width:
                lines.append(line)
                line = word
            else:
                line = trial
        return lines + ([line] if line else [])

    def text(self, text: str, size: float, gap_before: float = 0, gap_after: float = 4) -> None:
        lines = self.wrap(text, size, PAGE_W - 2 * MARGIN)
        self.need(gap_before + size * 1.6 * min(len(lines), 3))
        self.y += gap_before
        for line in lines:
            self.need(size * 1.6)
            self.y += size * 1.25
            self.page.insert_text((MARGIN, self.y), line, fontname=FONT, fontsize=size)
            self.y += size * 0.35
        self.y += gap_after

    def table(self, caption: str, header: list[str], rows: list[list[str]]) -> None:
        row_h, size = 20.0, 9.0
        width = PAGE_W - 2 * MARGIN
        cols = [width * (0.34 if i == 0 else 0.66 / (len(header) - 1)) for i in range(len(header))]
        self.need(30 + row_h * (len(rows) + 1))
        self.text(caption, 9.5, gap_before=6, gap_after=2)
        top = self.y
        for r, cells in enumerate([header, *rows]):
            x = MARGIN
            for c, cell in enumerate(cells):
                rect = pymupdf.Rect(x, top + r * row_h, x + cols[c], top + (r + 1) * row_h)
                if r == 0:
                    self.page.draw_rect(rect, color=(0, 0, 0), fill=(0.9, 0.92, 0.95), width=0.6)
                else:
                    self.page.draw_rect(rect, color=(0, 0, 0), width=0.6)
                self.page.insert_text((rect.x0 + 5, rect.y1 - 6), cell, fontname=FONT, fontsize=size)
                x += cols[c]
        self.y = top + row_h * (len(rows) + 1) + 14

    def save(self, path: Path) -> None:
        self.doc.set_metadata({"title": self.title, "subject": NOTICE, "creator": "make_synthetic_data.py"})
        self.doc.subset_fonts()
        self.doc.save(path, garbage=3, deflate=True)
        self.doc.close()


def render(doc: dict, path: Path) -> None:
    w = Writer(doc["title"])
    w.text(doc["title"], TITLE, gap_before=40, gap_after=10)
    w.text(f"발간일 {doc['date']} · {NOTICE}", BODY, gap_after=24)
    for block in doc["blocks"]:
        kind = block[0]
        if kind == "h1":
            w.text(block[1], CHAPTER, gap_before=16, gap_after=8)
        elif kind == "h2":
            w.text(block[1], SECTION, gap_before=10, gap_after=6)
        elif kind == "h3":
            w.text(block[1], NUMBERED, gap_before=6, gap_after=4)
        elif kind == "p":
            w.text(block[1], BODY, gap_after=8)
        elif kind == "table":
            w.table(block[1], block[2], block[3])
    w.save(path)


# ---------------------------------------------------------------------------
# 수집 결과 → 데이터셋 → 벡터DB
# ---------------------------------------------------------------------------

def write_runs(runs_dir: Path) -> Path:
    job = runs_dir / "synthetic_demo"
    if job.exists():
        shutil.rmtree(job)
    (job / "files").mkdir(parents=True)
    rows = []
    for i, doc in enumerate(DOCS, 1):
        name = f"synthetic_{i:02d}_{doc['year']}.pdf"
        path = job / "files" / name
        render(doc, path)
        url = f"{SOURCE_BASE}{i:02d}"
        rows.append({"status": "OK", "source_url": url, "title": doc["title"], "category": doc["category"],
                     "department": "시연용 합성데이터", "publication_date": doc["date"],
                     "attachments": [{"local_path": f"files/{name}", "display_title": f"{doc['title']}.pdf",
                                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]})
    (job / "documents.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return job


def relativize(out: Path) -> None:
    """데이터셋에 적힌 원문 경로를 demo 폴더 기준 상대경로로 바꾼다(만든 PC 의 절대경로가 남지 않게)."""
    for name in ("chunks.jsonl", "figures.jsonl"):
        path = out / "dataset" / name
        if not path.exists():
            continue
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("source_path"):
                row["source_path"] = Path(row["source_path"]).resolve().relative_to(out.resolve()).as_posix()
            rows.append(json.dumps(row, ensure_ascii=False))
        path.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "demo")
    args = parser.parse_args(argv)
    os.environ["MND_DEMO_DIR"] = str(args.out)
    import dataset_builder
    import demo_mode
    from rag_index import FuriosaClient, build_index

    out = args.out
    write_runs(out / "runs")
    for sub in ("dataset", "vectordb"):
        if (out / sub).exists():
            shutil.rmtree(out / sub)
    stats = dataset_builder.build(out / "runs", out / "dataset", vlm_dir=None)
    relativize(out)
    client = FuriosaClient(embedding_endpoint=demo_mode.ENDPOINT, embedding_model=demo_mode.EMBED_ROUTE["model"],
                           embedding_provider="offline")
    index = build_index(out / "dataset", out / "vectordb", client)
    meta_path = out / "vectordb" / "index_metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["dataset_path"] = "dataset"          # 어느 PC 로 옮겨도 같은 값이 되도록 demo 폴더 기준으로 적는다
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "vectordb" / "qdrant" / ".lock").unlink(missing_ok=True)
    print(json.dumps({"documents": stats.get("documents"), "chunks": stats.get("chunks"),
                      "index": index.get("stats", index)}, ensure_ascii=False, default=str)[:600])


if __name__ == "__main__":
    main()
