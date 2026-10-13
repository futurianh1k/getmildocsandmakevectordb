"""추출한 글이 읽을 수 있는 글인지 판정한다. PDF 글꼴에 문자 대응표가 없으면 글자가 엉뚱한 문자로 뽑힌다."""
from __future__ import annotations

import unicodedata

GARBLED_RATIO = 0.3
MIN_SUSPECT_CHARS = 8
# 이 자료(한국어 공문서)에 정상적으로 나오는 문자 체계: 한글, 로마자, 한자, 가나, 그리스 문자
_EXPECTED_LETTERS = ((0x0041, 0x024F), (0x0370, 0x03FF), (0x1100, 0x11FF), (0x3040, 0x30FF), (0x3130, 0x318F),
                     (0x4E00, 0x9FFF), (0xAC00, 0xD7A3), (0xF900, 0xFAFF), (0xFF21, 0xFF5A))


def _suspect(char: str) -> bool:
    """정상 문서에 나올 이유가 없는 문자: 낯선 문자 체계의 글자, 사용자 정의 영역, 미배정, 대체 문자."""
    category = unicodedata.category(char)
    if category in {"Co", "Cn"} or char == "�":
        return True
    code = ord(char)
    return category[0] in "LM" and not any(low <= code <= high for low, high in _EXPECTED_LETTERS)


def garbled_ratio(text: str) -> float:
    """글자(문자·기호 제외한 문자류)와 의심 문자를 합친 것 가운데 의심 문자의 비율."""
    suspect = letters = 0
    for char in text:
        if _suspect(char):
            suspect += 1
        elif unicodedata.category(char)[0] == "L":
            letters += 1
    return suspect / (suspect + letters) if suspect >= MIN_SUSPECT_CHARS else 0.0


def is_garbled(text: str) -> bool:
    return garbled_ratio(text) >= GARBLED_RATIO
