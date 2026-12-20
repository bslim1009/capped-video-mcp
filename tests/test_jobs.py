"""cancel_video·list_jobs: 진행 중인 작업 취소와 지난 작업 목록."""

import httpx
import pytest
from mcp import Client

from capped_video_mcp import ledger as L
from capped_video_mcp.providers.base import ProviderError
from capped_video_mcp.providers.fal import FalProvider
from capped_video_mcp.providers.mock import MockProvider
from capped_video_mcp.server import create_server
from capped_video_mcp.service import AppError

from .conftest import FAKE_FAL, FAKE_REPLICATE, running


async def poll(app, times: int = 3) -> None:
    for _ in range(times):
        await app.collector.poll_once()


# ── cancel_video ──

async def test_cancel_queued_job(make_app, home):
    mp = MockProvider()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    before = app.ledger.summary()["today_usd"]

    v = await app.cancel(r["job_id"])
    job = app.ledger.get(r["job_id"])
    assert v["status"] == L.CANCELING == job["status"]   # 원격이 멈췄는지는 수거기가 확인한다
    assert mp.cancelled == [job["remote_id"]]
    assert app.ledger.summary()["pending_jobs"] == 1    # 원격이 멈추기 전에는 진행 중으로 센다

    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELED
    # 취소 전에 과금이 시작됐을 수 있으므로 비용은 남기고, 진행 중 작업에서는 빠진다
    s = app.ledger.summary()
    assert s["today_usd"] == before and s["pending_jobs"] == 0
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELED
    assert not (home / "output" / f"{r['job_id']}.mp4").exists()


async def test_cancel_waits_for_collector_confirmation(make_app, monkeypatch):
    from capped_video_mcp import service

    monkeypatch.setattr(service, "CANCEL_WAIT_SEC", 5)
    app = make_app()
    async with running(app):
        r = await app.generate("a boat")
        v = await app.cancel(r["job_id"])
    assert v["status"] == L.CANCELED


async def test_cancel_is_idempotent(make_app):
    mp = MockProvider()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    await app.cancel(r["job_id"])
    assert (await app.cancel(r["job_id"]))["status"] == L.CANCELING
    await poll(app)
    assert (await app.cancel(r["job_id"]))["status"] == L.CANCELED
    assert len(mp.cancelled) == 1


async def test_cancel_does_not_discard_finished_result(make_app, home):
    """원격에서 이미 끝났으면 취소하지 않고 결과를 받는다."""
    mp = MockProvider()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    mp._calls[app.ledger.get(r["job_id"])["remote_id"]] = 5   # 다음 조회에서 succeeded
    with pytest.raises(AppError, match="이미 끝나서"):
        await app.cancel(r["job_id"])
    assert mp.cancelled == []
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.SUCCEEDED


async def test_remote_finishing_after_cancel_is_still_downloaded(make_app, home):
    """취소 요청을 보냈지만 원격이 그 전에 끝났다 (이미 과금) → canceled 로 버리지 않고 받는다."""
    class FinishesAnyway(MockProvider):
        async def cancel(self, job):
            await super().cancel(job)
            self.cancelled.remove(job["remote_id"])   # 원격은 취소를 무시하고
            self._calls[job["remote_id"]] = 5          # 끝난다

    app = make_app(provider=FinishesAnyway())
    r = await app.generate("a boat")
    assert (await app.cancel(r["job_id"]))["status"] == L.CANCELING
    await poll(app)
    job = app.ledger.get(r["job_id"])
    assert job["status"] == L.SUCCEEDED and (home / job["file"]).exists()


async def test_cancel_does_not_mark_job_completed_meanwhile(make_app):
    """상태 조회가 실패하는 사이 수거기가 완료를 기록했으면 (다운로드 재시도 대기로 running) 취소로 표시하지 않는다."""
    holder = {}

    class Racy(MockProvider):
        async def get_task(self, job):
            raise ProviderError("mock: 조회 실패", retryable=True)

        async def cancel(self, job):
            await super().cancel(job)
            app = holder["app"]
            app.ledger.update(holder["job_id"], status=L.RUNNING,
                              completed_at=app.ledger.now().isoformat(),
                              next_download_at=app.ledger.now().isoformat())

    app = make_app(provider=Racy())
    holder["app"] = app
    r = await app.generate("a boat")
    holder["job_id"] = r["job_id"]
    v = await app.cancel(r["job_id"])
    job = app.ledger.get(r["job_id"])
    assert v["status"] == L.RUNNING == job["status"]
    assert job["next_download_at"] is not None    # 다운로드 재시도 일정을 지우지 않는다
    assert "취소로 표시하지 않았습니다" in v["message"]


async def test_canceling_that_never_stops_times_out_as_canceled(make_app, clock, settings):
    class Ignores(MockProvider):
        async def get_task(self, job):
            from capped_video_mcp.providers.base import TaskState
            return TaskState("running")

    mp = Ignores()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    await app.cancel(r["job_id"])
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELING   # running 으로 되돌리지 않는다
    clock.advance(minutes=settings.limits.job_timeout_minutes + 1)
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELED
    assert len(mp.cancelled) == 2   # 시간 초과 때 한 번 더 취소한다


async def test_canceling_with_status_always_failing_gives_up_as_canceled(make_app, clock, settings):
    class StatusDown(MockProvider):
        async def get_task(self, job):
            raise ProviderError("mock: 조회 실패", retryable=True)

    app = make_app(provider=StatusDown())
    r = await app.generate("a boat")
    assert (await app.cancel(r["job_id"]))["status"] == L.CANCELING
    lim = settings.limits
    clock.advance(minutes=lim.job_timeout_minutes + lim.download_retry_minutes + 1)
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELED


async def test_cancel_rejects_unknown_job_status(make_app):
    app = make_app()
    r = await app.generate("a boat")
    app.ledger.update(r["job_id"], status=L.UNKNOWN)
    with pytest.raises(AppError, match="대시보드에서 직접"):
        await app.cancel(r["job_id"])


async def test_cancel_failure_keeps_job_running(make_app):
    class NoCancel(MockProvider):
        async def cancel(self, job):
            raise ProviderError("mock: 취소 거부")

    app = make_app(provider=NoCancel())
    r = await app.generate("a boat")
    with pytest.raises(AppError, match="취소 요청이 실패"):
        await app.cancel(r["job_id"])
    assert app.ledger.get(r["job_id"])["status"] == L.QUEUED


async def test_cancel_proceeds_when_status_check_fails(make_app):
    class StatusDown(MockProvider):
        async def get_task(self, job):
            raise ProviderError("mock: 조회 실패", retryable=True)

    mp = StatusDown()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    v = await app.cancel(r["job_id"])
    assert v["status"] == L.CANCELING and len(mp.cancelled) == 1


async def test_cancel_rejects_finished_and_unknown_jobs(make_app):
    app = make_app()
    r = await app.generate("a boat")
    await poll(app)
    assert app.ledger.get(r["job_id"])["status"] == L.SUCCEEDED
    with pytest.raises(AppError, match="이미 끝난 작업"):
        await app.cancel(r["job_id"])
    with pytest.raises(AppError, match="찾을 수 없습니다"):
        await app.cancel("j_none")


async def test_cancel_rejects_completed_waiting_for_download_retry(make_app):
    mp = MockProvider()
    app = make_app(provider=mp)
    r = await app.generate("a boat")
    app.ledger.update(r["job_id"], status=L.RUNNING, completed_at=app.ledger.now().isoformat())
    with pytest.raises(AppError, match="내려받는 중"):
        await app.cancel(r["job_id"])
    assert mp.cancelled == []


async def test_cancel_rejects_reserved(make_app, settings):
    app = make_app()
    from capped_video_mcp.policy import build_request

    job_id = app.ledger.reserve(build_request(settings, "a boat"), settings.limits)
    with pytest.raises(AppError, match="보내는 중"):
        await app.cancel(job_id)
    assert app.ledger.get(job_id)["status"] == L.RESERVED


async def test_canceled_request_is_not_a_duplicate(make_app):
    app = make_app()
    r = await app.generate("a boat")
    await app.cancel(r["job_id"])
    again = await app.generate("a boat")
    assert again["job_id"] != r["job_id"] and not again.get("duplicate")


async def test_fal_cancel_without_url_raises():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    with pytest.raises(ProviderError, match="취소 URL"):
        await FalProvider(FAKE_FAL, client).cancel({"remote_id": "x", "remote_urls": {}})


# ── list_jobs ──

async def test_list_jobs_newest_first_with_prompt(make_app, clock):
    app = make_app()
    first = await app.generate("first boat")
    clock.advance(minutes=1)
    second = await app.generate("second boat " + "x" * 300)
    out = app.list_jobs()
    assert [j["job_id"] for j in out["jobs"]] == [second["job_id"], first["job_id"]]
    assert out["total"] == out["returned"] == 2
    top = out["jobs"][0]
    assert top["status"] == L.QUEUED and top["provider"] == "replicate" and "created_at" in top
    assert top["prompt"].startswith("second boat") and len(top["prompt"]) == 200
    assert out["jobs"][1]["prompt"] == "first boat"
    assert "message" not in top


async def test_list_jobs_filter_and_limit(make_app, clock):
    app = make_app()
    ids = []
    for i in range(3):
        ids.append((await app.generate(f"boat {i}"))["job_id"])
        clock.advance(minutes=1)
    await app.cancel(ids[0])
    await poll(app)
    canceled = app.list_jobs(status="canceled")
    assert [j["job_id"] for j in canceled["jobs"]] == [ids[0]] and canceled["total"] == 1
    limited = app.list_jobs(limit=1)
    assert limited["returned"] == 1 and limited["total"] == 3 and limited["jobs"][0]["job_id"] == ids[2]
    assert app.list_jobs(limit=0)["returned"] == 1     # 1 미만은 1로
    with pytest.raises(AppError, match="알 수 없는 상태"):
        app.list_jobs(status="done")


async def test_list_jobs_redacts_secrets_in_prompt(make_app):
    app = make_app()
    await app.generate(f"a boat {FAKE_REPLICATE}")
    assert FAKE_REPLICATE not in app.list_jobs()["jobs"][0]["prompt"]


async def test_list_jobs_handles_old_records_without_prompt(make_app):
    app = make_app()
    r = await app.generate("a boat")
    app.ledger.update(r["job_id"], prompt=None)
    assert "prompt" not in app.list_jobs()["jobs"][0]


# ── MCP 프로토콜 ──

async def test_cancel_and_list_via_protocol(make_app):
    server = create_server(make_app())
    async with Client(server) as c:
        r = await c.call_tool("generate_video", {"prompt": "a boat", "duration_sec": 4})
        job_id = r.structured_content["job_id"]
        lst = await c.call_tool("list_jobs", {})
        assert not lst.is_error and lst.structured_content["jobs"][0]["job_id"] == job_id
        cancel = await c.call_tool("cancel_video", {"job_id": job_id})
        # 수거기가 먼저 끝냈을 수도 있다: 그때는 취소하지 않았다는 오류가 맞다
        if cancel.is_error:
            assert "취소하지 않았습니다" in cancel.content[0].text or "이미 끝난" in cancel.content[0].text
        else:
            assert cancel.structured_content["status"] in ("canceling", "canceled")
        missing = await c.call_tool("cancel_video", {"job_id": "j_none"})
        assert missing.is_error


async def test_canceling_with_gone_remote_is_canceled_right_away(make_app):
    """취소 뒤 상태 URL 이 404 처럼 재시도해도 소용없는 오류면 기한을 기다리지 않고 canceled 로 확정한다."""
    class Gone(MockProvider):
        async def get_task(self, job):
            if job["status"] == L.CANCELING:
                raise ProviderError("mock: 요청 거부(HTTP 404).", status_code=404)
            return await super().get_task(job)

    app = make_app(provider=Gone())
    r = await app.generate("a boat")
    assert (await app.cancel(r["job_id"]))["status"] == L.CANCELING
    await poll(app, 1)
    assert app.ledger.get(r["job_id"])["status"] == L.CANCELED
