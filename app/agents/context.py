"""Agent 调用上下文：当前项目画像与任务颗粒度（随 AI 操作上下文设置，拆解 / 生成 / 评审 / 查漏等 Agent 统一取用）。

用 ContextVar 而非层层传参：后台任务由 asyncio.create_task 创建时自动复制上下文，和调用日志的 ai_context 一致。
"""

from __future__ import annotations

from contextvars import ContextVar

project_profile: ContextVar[str | None] = ContextVar("project_profile", default=None)


def set_profile(text: str | None) -> None:
    project_profile.set(text or None)


def profile_block() -> str:
    """当前项目画像的注入块（无画像时为空串，直接拼到用户消息末尾即可）。"""
    text = project_profile.get()
    if not text:
        return ""
    from app.agents.prompts import wrap_data
    from app.prompts import prompt_text

    return prompt_text("profile_block").format(profile=wrap_data("项目画像", text))


# ---- 任务颗粒度（精简 / 标准 / 详尽）----
# lean 精简：测试点把相关规则合写、用例合并，只留核心；standard 标准：测试点逐条拆、用例合并；detailed 详尽：测试点逐条拆、一个测试点至少一条用例。
# 没有记录颗粒度的老任务按 detailed（它们当时就是这么生成的），重跑查漏 / 生成不改口径。
DENSITIES = {"lean": "精简", "standard": "标准", "detailed": "详尽"}
LEGACY_DENSITY = "detailed"
task_density: ContextVar[str] = ContextVar("task_density", default=LEGACY_DENSITY)

# 各 Prompt 在各档颗粒度下追加的注入块（app/prompts.prompt_text 取正文时拼到末尾）
_LEAN_POINT_KEYS = ("analyst", "gap_check", "point_review", "point_supplement", "point_chat", "point_fix")
_CASE_KEYS = ("generator", "reviewer", "case_fix", "case_chat")
DENSITY_BLOCKS: dict[str, dict[str, tuple[str, ...]]] = {
    "lean": {**{k: ("density_points_lean",) for k in _LEAN_POINT_KEYS},
             "point_extend": ("density_extend_lean",),
             **{k: ("density_cases_merged",) for k in _CASE_KEYS},
             **{k: ("density_cases_merged", "density_cases_lean") for k in ("generator", "reviewer", "case_fix")}},
    "standard": {k: ("density_cases_merged",) for k in _CASE_KEYS},
    "detailed": {},
}


def normalize_density(value: str | None, default: str | None = None) -> str:
    v = (value or "").strip().lower()
    return v if v in DENSITIES else (default or LEGACY_DENSITY)


def set_density(value: str | None) -> None:
    task_density.set(normalize_density(value))


def current_density() -> str:
    return task_density.get()


def density_block_keys(prompt_key: str) -> tuple[str, ...]:
    return DENSITY_BLOCKS.get(task_density.get(), {}).get(prompt_key, ())
