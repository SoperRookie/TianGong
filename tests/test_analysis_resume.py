"""推理耗尽输出预算的降档重试 + 分片拆解的检查点与续跑。

线上实况（2026-11-30）：同一份需求 6 个分片里有一片每次都把 32768 输出额度全花在推理上、没有正文，原样重试结果相同，
一片失败整个任务作废（其余分片几十万 token 白跑），失败后「继续完成」还返回 409。
"""
import asyncio
import json

import pytest

from app.agents.json_utils import LLMOutputError
from app.config import get_settings
from app.llm.client import ChatResult
from app.llm.schemas import UsageInfo
from tests.test_chunking import _整理稿
from tests.test_quality_loop import client, app  # noqa: F401

_REPLY = json.dumps({"modules": [{"module": "活动列表", "points": ["必填校验"]}], "blind_spots": []}, ensure_ascii=False)


def _result(content: str, finish: str | None = None, model: str = "stub") -> ChatResult:
    return ChatResult(content=content, model_name=model, provider="stub", usage=UsageInfo(), elapsed_ms=1, finish_reason=finish)


class ExhaustLLM:
    """前 n 次把输出额度全花在推理上（finish_reason=length、正文为空），之后正常回包。"""

    def __init__(self, exhaust: int):
        self.exhaust, self.calls = exhaust, []

    async def chat(self, messages, model=None, **overrides):
        self.calls.append(overrides)
        if len(self.calls) <= self.exhaust:
            return _result("", "length")
        return _result(_REPLY)


class ChunkLLM:
    """按分片序号回包：fail_chunk 那一片一直耗尽额度，其余正常。"""

    def __init__(self, fail_chunk: int | None):
        self.fail_chunk, self.chunks = fail_chunk, []

    async def chat(self, messages, model=None, **overrides):
        user = messages[-1]["content"]
        no = next((i for i in range(1, 30) if f"长需求的第 {i}/" in user), 0)
        self.chunks.append(no)
        if no and no == self.fail_chunk:
            return _result("", "length")
        return _result(_REPLY)


async def test_推理耗尽输出预算_逐次降低推理强度重试():
    from app.agents.graph import _chat_json

    llm = ExhaustLLM(2)
    data, _ = await _chat_json(llm, [{"role": "user", "content": "x"}], None, reasoning_effort="high")
    assert data["modules"][0]["module"] == "活动列表"
    assert [c.get("reasoning_effort") for c in llm.calls] == ["high", "medium", "low"]

    # 调用方没指定强度（用模型配置的默认值）：按 high 处理，同样降档
    llm = ExhaustLLM(1)
    await _chat_json(llm, [{"role": "user", "content": "x"}], None)
    assert [c.get("reasoning_effort") for c in llm.calls] == [None, "medium"]


async def test_推理耗尽输出预算_降档后仍耗尽_报出可读原因():
    from app.agents.graph import _chat_json

    llm = ExhaustLLM(99)
    with pytest.raises(LLMOutputError) as e:
        await _chat_json(llm, [{"role": "user", "content": "x"}], None, reasoning_effort="high")
    assert len(llm.calls) == 3 and "输出额度全部用在推理上" in str(e.value) and "max_tokens" in str(e.value)

    # 已经是最低档：只再试一次，不反复发同一个请求
    llm = ExhaustLLM(99)
    with pytest.raises(LLMOutputError):
        await _chat_json(llm, [{"role": "user", "content": "x"}], None, reasoning_effort="low")
    assert len(llm.calls) == 2


def _长需求() -> str:
    return f"【需求 1/2：后台】\n{_整理稿('后台', 600)}\n\n【需求 2/2：前端】\n{_整理稿('前端', 600)}"


async def test_分片拆解_一片失败_其余落检查点_续跑只跑失败片():
    from app.agents.outline import requirement_chunks
    from app.agents.service import run_analysis

    brief = _长需求()
    n = len(requirement_chunks(brief, 1500)[0])
    assert n >= 3
    parts: list[dict] = []
    llm = ChunkLLM(fail_chunk=2)
    with pytest.raises(LLMOutputError) as e:
        await run_analysis(brief, llm, chunk_max_chars=1500, on_checkpoint=parts.append)
    assert "第 2 片" in str(e.value) and f"其余 {n - 1} 片已保存" in str(e.value)
    saved = {p["chunk"]["no"]: p["chunk"] for p in parts}
    assert sorted(saved) == [i for i in range(1, n + 1) if i != 2]   # 其余分片没有被取消，全部落了检查点

    checkpoint = {"chunks": {str(no): {"sig": c["sig"], "analysis": c["analysis"]} for no, c in saved.items()}}
    llm2 = ChunkLLM(fail_chunk=None)
    result = await run_analysis(brief, llm2, chunk_max_chars=1500, checkpoint=checkpoint, on_checkpoint=parts.append)
    assert llm2.chunks == [2]   # 只重跑失败的那一片
    assert result.test_points and result.test_points[0]["module"] == "活动列表"

    # 需求内容变了：签名对不上，检查点不复用
    llm3 = ChunkLLM(fail_chunk=None)
    await run_analysis(brief.replace("后台", "管理台"), llm3, chunk_max_chars=1500, checkpoint=checkpoint)
    assert 1 in llm3.chunks and len(llm3.chunks) >= n


async def test_拆解确认任务_一片失败后继续完成_只重跑失败片(client, monkeypatch):
    from app.agents.outline import requirement_chunks

    monkeypatch.setattr(get_settings(), "chunk_max_chars", 1500)
    brief = _长需求()
    n = len(requirement_chunks(brief, 1500)[0])
    app.state.llm = ChunkLLM(fail_chunk=2)
    r = await client.post("/api/v1/tasks", data={"text": brief, "confirm_points": "true"})
    assert r.status_code == 502 and "第 2 片" in r.json()["detail"]
    tid = app.state.tasks.list()[0].task_id
    t = (await client.get(f"/api/v1/tasks/{tid}")).json()
    assert t["status"] == "failed" and t["resume"]["mode"] == "resume" and t["resume"]["kept_chunks"] == n - 1

    app.state.llm = llm = ChunkLLM(fail_chunk=None)
    r = await client.post(f"/api/v1/tasks/{tid}/retry", json={})
    assert r.status_code == 200 and r.json()["mode"] == "resume" and r.json()["kept_chunks"] == n - 1
    for _ in range(100):
        await asyncio.sleep(0.05)
        t = (await client.get(f"/api/v1/tasks/{tid}")).json()
        if t["status"] not in ("queued", "running"):
            break
    assert t["status"] == "awaiting_confirmation", t.get("error")
    assert [c for c in llm.chunks if c] == [2]   # 分片拆解只调了失败的那一片
    assert t["resume"].get("kept_chunks", 0) == 0   # 拆解成功后检查点已清


async def test_上传后台任务拆解失败_保留需求文本_可以继续(client):
    """上传 + 后台模式：排队记录在解析前入库、上下文里需求是空的，失败后「继续完成」原来 409。"""
    class FailLLM:
        async def chat(self, messages, model=None, **overrides):
            return _result("", "length")

    app.state.llm = FailLLM()
    r = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录", "confirm_points": "true", "async_mode": "true"})
    assert r.status_code == 200
    tid = r.json()["task_id"]
    for _ in range(100):
        await asyncio.sleep(0.05)
        t = (await client.get(f"/api/v1/tasks/{tid}")).json()
        if t["status"] not in ("queued", "running"):
            break
    assert t["status"] == "failed" and "输出额度全部用在推理上" in t["error"]
    assert t["resume"]["resumable"] is True and (t["context"]["requirement"] or "").strip()

    app.state.llm = ChunkLLM(fail_chunk=None)
    r = await client.post(f"/api/v1/tasks/{tid}/retry", json={})
    assert r.status_code == 200
    for _ in range(100):
        await asyncio.sleep(0.05)
        t = (await client.get(f"/api/v1/tasks/{tid}")).json()
        if t["status"] not in ("queued", "running"):
            break
    assert t["status"] == "awaiting_confirmation", t.get("error")
