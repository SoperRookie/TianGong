"""任务记录与异步执行（F-6-1/2）。

记录入库（MySQL kv_docs，按任务一行；重启可恢复）+ 进程内 asyncio 后台执行与进度状态。
旧 outputs/tasks.json 首启自动迁移。分布式部署时执行层替换为 Celery + Redis，记录层接口不变。
"""

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger
from pydantic import BaseModel, Field

# 任务状态机：queued → running → completed / failed；拆解确认流程有 awaiting_confirmation
TASK_STATUSES = ("queued", "running", "completed", "failed", "awaiting_confirmation")


class TaskRecord(BaseModel):
    task_id: str
    status: str = "completed"
    progress: str | None = Field(default=None, description="执行阶段：analyzing / generating_reviewing / exporting")
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    created_by: str | None = Field(default=None, description="创建人（登录用户名），任务归属精确到人")
    sources: list[str] = Field(default_factory=list)
    result: dict | None = None
    error: str | None = None
    files: dict[str, str] = Field(default_factory=dict)  # 格式 -> 文件路径
    files_dirty: bool = Field(default=False, description="用例已变化、导出文件待重新生成（下载时按需导出）")
    files_hash: str | None = Field(default=None, description="上次导出时用例内容的指纹：下载时与当前内容比对，不一致即重新导出（兜底所有改动路径）")
    analysis: dict | None = Field(default=None, description="拆解确认阶段的分析结果（F-3-3）")
    context: dict | None = Field(default=None, description="待确认任务的生成上下文（需求文本/模型/模板）")
    knowledge: list[dict] = Field(default_factory=list, description="知识快照（F-7-13）：本次任务注入的知识切片留痕")
    revisions: list[dict] = Field(default_factory=list, description="多轮修订历史（F-3-5）：指令与结果留痕")
    revising: dict | None = Field(default=None, description="正在后台进行的对话修订：{by, at, instruction}；结束后清空")
    revise_error: dict | None = Field(default=None, description="最近一次后台修订失败的原因：{error, instruction, by, at}；下一次提交时清空")
    review_log: list[dict] = Field(default_factory=list, description="在线评审留痕（F-6-6）：逐条采纳/修改/删除与反馈")
    offline_review: dict | None = Field(default=None, description="离线评审终稿回传 diff（F-6-8）")
    memories: list[dict] = Field(default_factory=list, description="记忆快照（F-8-6 引用可见）：本次生成注入的记忆")
    # ---- 生成质量核心闭环（生成质量核心需求设计）----
    point_review_log: list[dict] = Field(default_factory=list, description="测试点审核留痕：逐条/批量 通过/驳回/修改/删除")
    case_reviews: dict[str, dict] = Field(default_factory=dict, description="用例审核状态机：uid -> {status, comment, reject_count, locked}")
    fix_log: list[dict] = Field(default_factory=list, description="驳回定点修改 Diff 留痕（需求三十四）：修改前 vs 修改后")
    coverage: dict | None = Field(default=None, description="测试维度覆盖矩阵（需求八）：维度 -> 已覆盖/未覆盖/不适用/待确认")
    point_review: dict | None = Field(default=None, description="测试点独立评审摘要：{issues, reviewed, batches, failed, at}；意见在各测试点的 ai_review 上")
    point_combine: dict | None = Field(default=None, description="模块级组合延伸摘要：{modules, added, skipped, failed, at}")
    coverage_notes: dict = Field(default_factory=dict)   # 维度 → 说明（如「查漏补充 12 条」）：矩阵合并后每格的来龙去脉
    dup_report: dict | None = Field(default=None, description="重复检查结果（需求十一~十三）：疑似重复对与人工处置")
    quality_cache: dict | None = Field(default=None, description="质量摘要的查重缓存（全量候选对与各用例内容签名），不对外")
    point_compare: dict | None = Field(default=None, description="人工 vs AI 测试点对比报告：匹配对、人工独有、AI 独有与覆盖率")
    reuse_hints: list[dict] = Field(default_factory=list, description="历史用例复用提示（需求二十九）：高度相关的正式用例")
    requirement_diff: dict | None = Field(default=None, description="需求变更差异分析（需求四十~四十五）：变化类型与受影响资产")
    quality: dict | None = Field(default=None, description="AI 自检评分（需求五十八）：仅作参考，不自动通过")
    rules: list[dict] = Field(default_factory=list, description="规则快照（需求三十九）：本次生成注入的团队/项目规则")
    executions: list[dict] = Field(default_factory=list, description="用例执行轮次与逐条执行记录（执行留痕；M4 起挂测试计划，此字段仅存迁移前历史）")
    checkpoint: dict | None = Field(default=None, description="断点续跑检查点：已完成的拆解结果与各模块生成结果，任务完成后清空")
    exec_migrated_to: str | None = Field(default=None, description="M4 执行迁移去向：历史执行轮次搬入的测试计划 plan_id")
    pending_fix: dict | None = Field(default=None, description="待确认的 AI 修改提案（完整需求 7.3/9.4 确认流）：接受/拒绝前不落地")
    blind_spot_reviews: dict[str, dict] = Field(default_factory=dict, description="需求盲区处置记录：bs_id -> {text, status, note, by, at, target}（转待确认事项 / 转测试点 / 需求已说明 / 忽略）")
    point_chat: list[dict] = Field(default_factory=list, description="测试点对话记录：[{id, role, text, at, by, focus_ids, ops:[{op_id, op, tp_id, module, before, after, reason, status}]}]，提案确认后才落地")
    case_chat: list[dict] = Field(default_factory=list, description="用例对话记录：结构同 point_chat，提案里 uid / case_id / changes（字段修改前后对照），确认后才落地")
    prompt_versions: dict[str, int] = Field(default_factory=dict, description="本任务用到的 Prompt 版本（核心规则 23）")
    deleted_at: str | None = Field(default=None, description="逻辑删除时间：删除后从列表与详情隐藏，管理员可在「已删除」里恢复")
    deleted_by: str | None = Field(default=None, description="删除人")


class TaskStore:
    def __init__(self, output_dir: Path):
        from app.db import DocStore

        self.output_dir = output_dir
        self._records_path = output_dir / "tasks.json"  # 旧文件：仅用于首启迁移
        self._doc = DocStore("tasks")
        self._records: dict[str, TaskRecord] = self._load()
        self._jobs: dict[str, asyncio.Task] = {}
        self.rev = 0
        self._revs: dict[str, int] = {}

    def _load(self) -> dict[str, TaskRecord]:
        from app.db import load_with_migration

        docs = load_with_migration(
            self._doc, self._records_path,
            lambda raw: {item["task_id"]: item for item in raw if item.get("task_id")},
        )
        records = {}
        for item in docs.values():
            record = TaskRecord.model_validate(item)
            # 重启恢复：进行中的任务已随进程丢失，显式标记失败（Celery 接入后由队列重投）
            if record.status in ("queued", "running"):
                record.status = "failed"
                record.error = "服务重启导致任务中断，请重新提交"
                record.progress = None
                self._doc.put(record.task_id, record.model_dump())
            record.progress = None  # 进度是进程内状态，重启后一律清除
            records[record.task_id] = record
        return records

    def _persist(self, record: TaskRecord) -> None:
        from app.db import persist_async

        self._sorted = None  # 排序缓存失效
        self.rev += 1        # 版本号：全局一个、每个任务一个，按「任务没变就不重算」做缓存的地方用
        self._revs[record.task_id] = self.rev
        persist_async(self._doc.put, record.task_id, record.model_dump())

    def rev_of(self, task_id: str) -> int:
        """这个任务的版本号（每次保存加一；没保存过为 0）。"""
        return self._revs.get(task_id, 0)

    def new_task_dir(self) -> tuple[str, Path]:
        task_id = uuid.uuid4().hex[:12]
        task_dir = self.output_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        return task_id, task_dir

    def save(self, record: TaskRecord) -> None:
        if record.task_id not in self._records:
            self._sorted = None
        self._records[record.task_id] = record
        self._persist(record)

    def get(self, task_id: str, include_deleted: bool = False) -> TaskRecord | None:
        """已删除的任务对外视同不存在（404），只有恢复 / 已删除列表显式带 include_deleted。"""
        record = self._records.get(task_id)
        if record is None or (record.deleted_at and not include_deleted):
            return None
        return record

    _sorted: list[TaskRecord] | None = None

    def _ordered(self) -> list[TaskRecord]:
        if self._sorted is None:
            self._sorted = sorted(self._records.values(), key=lambda r: r.created_at, reverse=True)
        return self._sorted

    def list(self, status: str | None = None, limit: int = 50, project: str | None = None,
             projects: set[str] | None = None, deleted: bool | None = False) -> list[TaskRecord]:
        """倒序列表（排序结果缓存，保存时失效）；project / projects 按所属项目过滤。

        deleted：False 只列未删除（默认，所有业务统计口径）；True 只列已删除；None 全部。
        """
        records = self._ordered()
        if deleted is not None:
            records = [r for r in records if bool(r.deleted_at) == deleted]
        if project is not None:
            records = [r for r in records if (r.context or {}).get("project") == project]
        elif projects is not None:
            records = [r for r in records if (r.context or {}).get("project") in projects]
        if status:
            records = [r for r in records if r.status == status]
        return records[:limit]

    def set_progress(self, task_id: str, status: str | None = None, progress: str | None = None) -> None:
        record = self._records.get(task_id)
        if record is None:
            return
        if status:
            record.status = status
        record.progress = progress
        self._persist(record)

    # ---- 异步执行（F-6-2）：进程内后台任务，Celery 落地时替换此层 ----

    def delete(self, task_id: str, by: str | None = None) -> TaskRecord | None:
        """逻辑删除：记录保留（版本历史 / 回收站 / 审计仍可追溯），列表与详情不再可见；进行中的任务不可删。"""
        record = self._records.get(task_id)
        if record is None or record.deleted_at or record.status in ("queued", "running"):
            return None
        record.deleted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record.deleted_by = by
        self._persist(record)
        logger.info("任务 {} 已删除（{}）", task_id, by or "-")
        return record

    def restore(self, task_id: str) -> TaskRecord | None:
        record = self._records.get(task_id)
        if record is None or not record.deleted_at:
            return None
        record.deleted_at = None
        record.deleted_by = None
        self._persist(record)
        logger.info("任务 {} 已恢复", task_id)
        return record

    def job_active(self, task_id: str) -> bool:
        """该任务是否有存活的后台执行句柄（queued / running 却没有句柄 = 孤儿：句柄丢失或前台同步请求中）。"""
        job = self._jobs.get(task_id)
        return job is not None and not job.done()

    def cancel(self, task_id: str, force: bool = False) -> bool:
        """取消后台任务（任务管理）：中断执行并标记失败留痕。

        仅对后台队列中的任务有效；前台同步请求中的执行无法从此处中断。
        force=True 时没有后台句柄的 queued / running 记录也直接标记失败（孤儿任务：句柄丢失、
        投入后台前出错等导致的「一直执行中」），让「继续完成」有路可走。
        """
        record = self._records.get(task_id)
        job = self._jobs.get(task_id)
        if record is None or record.status not in ("queued", "running"):
            return False
        if job is None and not force:
            return False
        if job is not None:
            job.cancel()
            self._jobs.pop(task_id, None)
            record.error = "任务已被用户取消"
        else:
            record.error = "任务已被用户标记失败（后台执行句柄已丢失）"
        if (record.result or {}).get("cases"):
            # 已完成任务上的增量生成（为新通过的测试点生成用例）被取消：回到已完成，现有用例与审核不动，
            # 新通过的点仍是「待生成」再点一次即可；标失败会让「继续完成」整体重跑并覆盖现有用例
            record.status = "completed"
            record.error = f"{record.error}：已生成的用例保留，新通过的测试点仍待生成"
        else:
            record.status = "failed"
        record.progress = None
        self._persist(record)
        logger.info("任务 {} 已被用户{}（状态 {}）", task_id, "取消" if job is not None else "标记失败（无后台句柄）", record.status)
        return True

    def _slots(self) -> "asyncio.Semaphore":
        """任务并发闸门（按事件循环懒建）：超过 task_max_concurrency 的任务保持 queued 排队，而不是全部同时打向模型。"""
        from app.config import get_settings

        loop = asyncio.get_running_loop()
        if getattr(self, "_sem_loop", None) is not loop:
            self._sem = asyncio.Semaphore(max(1, get_settings().task_max_concurrency))
            self._sem_loop = loop
        return self._sem

    def submit(self, task_id: str, job: Callable[[], Awaitable[None]]) -> None:
        """将任务放入后台执行；job 自身负责更新最终状态。排队中（queued）的任务同样可取消。"""
        self.set_progress(task_id, status="queued")
        sem = self._slots()

        async def _run() -> None:
            async with sem:
                self.set_progress(task_id, status="running")
                logger.info("后台任务开始执行：{}", task_id)
                try:
                    await job()
                    logger.info("后台任务完成：{}", task_id)
                except Exception as e:  # 后台任务兜底：任何未捕获异常标记失败
                    logger.exception("后台任务失败：{}（{}）", task_id, e)
                    record = self.get(task_id)
                    if record is not None:
                        record.status = "failed"
                        record.error = str(e)
                        record.progress = None
                        self.save(record)
                finally:
                    # 只摘掉自己的句柄：取消后立刻「继续」会投入新句柄，旧协程收尾时不能把新句柄摘掉
                    # （否则新任务再也取消不了，只能等它自己结束）
                    if self._jobs.get(task_id) is me:
                        self._jobs.pop(task_id, None)

        me = asyncio.create_task(_run())
        self._jobs[task_id] = me
