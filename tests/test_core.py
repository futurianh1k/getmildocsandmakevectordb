from pathlib import Path
from rag import chunk_text, guess_toc
from storage import sanitize_filename


def test_sanitize_filename():
    assert sanitize_filename('A/B:C*D?') == 'A_B_C_D_'


def test_chunk_overlap():
    text = '가' * 3000
    chunks = chunk_text(text, 1000, 100)
    assert len(chunks) >= 3
    assert all(chunks)


def test_guess_toc():
    t = '목차\n제1장 개요\n1. 추진 배경\n2. 주요 내용\n본문'
    out = guess_toc(t)
    assert '제1장 개요' in out
    assert '1. 추진 배경' in out
