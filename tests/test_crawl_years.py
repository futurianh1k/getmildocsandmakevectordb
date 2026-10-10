import pytest
import asyncio
import json
from pydantic import ValidationError

from crawler import _count_result, publication_year, year_allowed
from models import CrawlConfig


@pytest.mark.parametrize("date,title,expected", [
    ("2023년 2월(격년제 발간)", "2022년 국방백서", 2023),
    ("2023 3월", "안내서", 2023),
    ("2023.3", "국방혁신 4.0", 2023),
    ("조회수 1911", "2025년 병 복지 길라잡이", 2025),
    ("조회수 2024", "연도 없는 책자", None),
    ("", "2023-2037 국방과학기술혁신 기본계획", 2023),
    ("2021년 12월", "2026 정책계획", 2021),
])
def test_publication_year_precedence_and_bad_metadata(date, title, expected):
    assert publication_year(date, title) == expected


def test_five_year_boundaries_and_unknown():
    cfg = CrawlConfig(year_start=2022, year_end=2026)
    assert year_allowed(cfg, "2022년 1월", "자료")
    assert year_allowed(cfg, "2026년 12월", "자료")
    assert not year_allowed(cfg, "2021년 12월", "자료")
    assert not year_allowed(cfg, "2027년 1월", "자료")
    assert not year_allowed(cfg, "조회수 2023", "연도 미상")
    assert year_allowed(CrawlConfig(), "", "옛 자료")


def test_exclusions_do_not_consume_download_limit_or_count_as_failure():
    counters = {"processed": 0, "ok": 0, "partial": 0, "failed": 0}
    _count_result(counters, "FILTERED")
    assert counters == {"processed": 0, "ok": 0, "partial": 0, "failed": 0, "year_filtered": 1}


@pytest.mark.parametrize("values", [{"year_start": 2022}, {"year_end": 2026},
                                  {"year_start": 2026, "year_end": 2022}])
def test_invalid_year_range_refused_by_api_and_config(values):
    from app import StartRequest
    with pytest.raises(ValidationError):
        StartRequest(**values)
    with pytest.raises(ValueError):
        CrawlConfig(**values)


def test_finished_crawl_restores_after_directory_move(monkeypatch, tmp_path):
    import app as app_module
    folder = tmp_path / "data/runs-recent-2022-2026/job"
    folder.mkdir(parents=True)
    job = app_module.Job("recent-job", CrawlConfig(year_start=2022, year_end=2026), folder)
    job.status = "COMPLETED"
    job.progress.update(processed=2, ok=2, year_filtered=3)
    saved = job.public()
    saved["job_dir"] = "/old-machine/runs/job"
    (folder / "job_status.json").write_text(json.dumps(saved))
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "JOBS", {})
    asyncio.run(app_module.restore_finished_crawls())
    restored = app_module.JOBS["recent-job"]
    assert restored.status == "COMPLETED" and restored.job_dir == folder
    assert restored.progress["processed"] == 2 and restored.config.year_start == 2022


def test_finished_crawl_persists_actual_performance_and_status(monkeypatch, tmp_path):
    import app as app_module
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    async def fake_crawl(config, folder, stop, emit, progress):
        await emit("INFO", "연도 필터 테스트")
        return {"processed": 2, "ok": 2, "failed": 0, "year_filtered": 3}
    monkeypatch.setattr(app_module, "run_crawl", fake_crawl)
    job = app_module.Job("measured-job", CrawlConfig(year_start=2022, year_end=2026), tmp_path)
    asyncio.run(app_module._run_job(job))
    metrics = json.loads((tmp_path / "performance.json").read_text())
    assert metrics["status"] == "COMPLETED" and metrics["model_tokens"] == 0
    assert metrics["counters"]["year_filtered"] == 3 and metrics["resources"]["wall_seconds"] >= 0
    assert json.loads((tmp_path / "job_status.json").read_text())["job_id"] == "measured-job"
