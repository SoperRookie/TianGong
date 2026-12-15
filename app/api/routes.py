"""API 路由。

POST /api/v1/tasks：上传需求（文件/文本）→ 解析 → 三角色编排生成 → 导出 Excel/CSV。
M1 为同步执行；M4 接入 Celery 异步队列与任务进度。
"""

import asyncio
import copy
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from loguru import logger

from pydantic import BaseModel, Field

from app.api import path_params  # noqa: F401  必须先于路由定义：注册保留编码斜杠的 str 转换器
from app.agents import run_analysis, run_generation
from app.agents.json_utils import LLMOutputError
from app.config import get_settings
from app.exporters import export_csv, export_excel, export_points_excel, export_points_xmind, export_xmind
from app.llm.client import AllModelsFailedError
from app.llm.registry import NoVisionModelError, UnknownModelError
from app.llm.schemas import MissingAPIKeyError
from app.parsers.base import UnsafeFileError
from app.parsers.sanity import content_warning
from app.parsers import (
    IMAGE_SUFFIXES,
    LinkFetchError,
    extract_urls,
    fetch_link,
    ScannedPDFError,
    UnsupportedFormatError,
    enrich_images,
    parse_file,
    parse_image,
    parse_text,
)
from app.prompts import prompt_text
from app.tasks import TaskRecord
from app.tasks.points import bump_tp_seq, tp_seq_of
from app.templates import CustomTemplate, TemplateParseError, recognize_template

router = APIRouter()


def _knowledge_service(app):
    """知识库服务惰性初始化：首次访问时构建并缓存到 app.state（避免无关链路加载向量库）。"""
    if getattr(app.state, "knowledge", None) is None:
        from app.knowledge import KnowledgeService, KnowledgeStore
        from app.llm.embeddings import EmbeddingClient, EmbeddingRegistry

        settings = get_settings()
        registry = EmbeddingRegistry.from_yaml(settings.models_config_path)
        embedder = EmbeddingClient(registry)
        store = KnowledgeStore(
            settings.knowledge_dir, dimensions=registry.get().dimensions
        )
        app.state.knowledge = KnowledgeService(
            store, embedder, chunk_max_chars=settings.knowledge_chunk_chars
        )
    return app.state.knowledge


@router.get("/health")
async def health() -> dict:
    from app import __version__

    return {"status": "ok", "version": __version__}


# ---- 登录认证与用户管理 ----


def _current_user(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if user is None:  # auth_enabled=false（测试/内网免登）时兜底为管理员语义
        return {"username": "anonymous", "role": "admin"}
    return user


def _operator(request: Request) -> str:
    """当前操作人（登录用户名）：任务归属与审核留痕精确到人。"""
    return _current_user(request)["username"]


def _require_admin(request: Request) -> dict:
    user = _current_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="该操作需要管理员权限")
    return user


def _client_ip(request: Request) -> str:
    from app.main import _client_ip as _ip

    return _ip(request)


# ---- 项目级权限与数据隔离（完整需求 3.3 / 3.4 / 3.5）----
#
# 每个业务接口按 (所属项目, 动作) 校验：系统管理员视同任一项目的项目管理员；
# 其他用户必须是该项目成员且项目角色具备该动作；未加入项目 → 403，杜绝跨项目 ID 访问。
# 历史遗留的「未指定项目」任务不属于任何项目：仅系统管理员可见可操作（M2 需求实体化后迁移归属）。


def _is_admin(request: Request) -> bool:
    return _current_user(request)["role"] == "admin"


def _perms(request: Request) -> frozenset[str]:
    """当前用户角色勾选的功能权限（系统管理员 = 全部）。每个请求只算一次。"""
    cached = getattr(request.state, "_perms", None)
    if cached is None:
        from app.permissions import ALL_ACTIONS

        role = _current_user(request)["role"]
        cached = ALL_ACTIONS if role == "admin" else request.app.state.roles.permissions(role)
        request.state._perms = cached
    return cached


def _has_perm(request: Request, action: str) -> bool:
    from app.permissions import ALL_ACTIONS

    if action not in ALL_ACTIONS:
        raise ValueError(f"未知权限动作: {action}")
    return action in _perms(request)


def _no_perm(request: Request, action: str) -> HTTPException:
    from app.permissions import ACTION_TITLES

    role = _current_user(request)["role"]
    return HTTPException(status_code=403, detail=f"当前角色「{request.app.state.roles.name_of(role)}」没有「{ACTION_TITLES[action]}」权限")


def _require_perm(request: Request, action: str) -> dict:
    """功能权限校验：当前用户的角色没勾这项 → 403。返回当前用户。"""
    if not _has_perm(request, action):
        raise _no_perm(request, action)
    return _current_user(request)


def _access_mode(request: Request) -> str:
    """数据可见范围：open 全员可见全部项目；line / member 按产品线成员与项目成员（两者现在口径相同，保留两个值只为兼容已存的设置）。
    页面设置优先，否则沿用环境变量。能做什么一律由角色的功能权限决定，与本模式无关。"""
    mode = request.app.state.auth.access_mode()
    if mode:
        return mode
    return "open" if get_settings().open_projects else "member"


def _sees_all(request: Request) -> bool:
    """数据范围不受成员关系限制：系统管理员、平台级角色、开放模式。"""
    return (_is_admin(request) or _access_mode(request) == "open"
            or request.app.state.roles.level_of(_current_user(request)["role"]) == "platform")


def _can(request: Request, project: str | None, action: str) -> bool:
    """当前用户能否在该项目上做这个动作：项目可见 + 角色有此权限。"""
    if not project or not _has_perm(request, action):
        return False
    visible = _visible_projects(request)
    return visible is None or project in visible


def _require_project(request: Request, project: str | None, action: str) -> dict | None:
    """校验当前用户对项目的动作权限；返回项目实体（未指定项目返回 None）。"""
    from app.permissions import is_write_action
    from app.reports import UNASSIGNED

    if not project or project == UNASSIGNED:
        if not _is_admin(request):
            raise HTTPException(status_code=403, detail="该数据未归属任何项目，仅系统管理员可访问")
        return None
    request.state.audit_project = project
    entity = request.app.state.projects.get(project)
    if entity is None:
        if _is_admin(request):
            return None  # 管理员访问尚未注册的历史项目名：按遗留数据放行
        raise HTTPException(status_code=403, detail="无权访问该项目")
    visible = _visible_projects(request)
    if visible is not None and project not in visible:
        raise HTTPException(status_code=403, detail="无权访问该项目")
    if not _has_perm(request, action):
        raise _no_perm(request, action)
    if entity["status"] == "archived" and is_write_action(action):
        raise HTTPException(status_code=409, detail="项目已归档，恢复后才能修改")
    return entity


def _require_delete(request: Request) -> None:
    """项目内数据（需求 / 测试点 / 用例 / 计划 / 版本 / 模块 / 知识 / 依赖）的删除：角色须勾选「删除项目内数据」。"""
    _require_perm(request, "data.delete")


def _role_label(request: Request, role: str | None) -> str:
    return request.app.state.roles.name_of(role) if role else ""


def _visible_projects(request: Request) -> set[str] | None:
    """当前用户可见的项目集合；None 表示不限（系统管理员）。每个请求只计算一次。"""
    cached = getattr(request.state, "_visible", ...)
    if cached is not ...:
        return cached
    if _sees_all(request):
        visible = None
    else:
        me = _operator(request)
        visible = {p["project"] for p in request.app.state.projects.projects_of(me)}
        # 产品线成员：线内全部项目可见（按产品线 / 按项目成员两种模式都生效）
        lines = {l["business_line"] for l in request.app.state.business_lines.lines_of(me)}
        if lines:
            visible |= {p["name"] for p in request.app.state.projects.list() if p.get("business_line") in lines}
    request.state._visible = visible
    return visible


def _visible_lines(request: Request) -> set[str] | None:
    """当前用户可见的产品线名集合；None 表示不限（系统管理员 / 开放模式）。
    可见 = 自己是成员的产品线 ∪ 可见项目所属的产品线。"""
    visible = _visible_projects(request)
    if visible is None:
        return None
    lines = {l["business_line"] for l in request.app.state.business_lines.lines_of(_operator(request))}
    lines |= {p.get("business_line") for p in request.app.state.projects.list() if p["name"] in visible}
    lines.discard("")
    lines.discard(None)
    return lines


def _line_projects(request: Request, business_line: str | None) -> set[str] | None:
    """产品线筛选：返回该产品线下的项目名集合；未指定产品线返回 None（不过滤）。"""
    if not business_line:
        return None
    return {p["name"] for p in request.app.state.projects.list() if p.get("business_line") == business_line}


def _record_visible(request: Request, project: str | None) -> bool:
    from app.reports import UNASSIGNED

    visible = _visible_projects(request)
    if visible is None:
        return True
    if not project or project == UNASSIGNED:
        return False
    return project in visible


def _density_param(value: str | None) -> str:
    """发起任务时的颗粒度参数：没传用配置默认（task_density），传了不认识的值报 400。"""
    from app.agents.context import DENSITIES, normalize_density

    v = (value or "").strip().lower()
    if v and v not in DENSITIES:
        raise HTTPException(status_code=400, detail=f"颗粒度只能是 {' / '.join(DENSITIES)}（{'、'.join(DENSITIES.values())}）")
    return v or normalize_density(get_settings().task_density, "lean")


def _ai_ctx(request: Request, record: TaskRecord | None = None, project: str | None = None,
            requirement_id: str | None = None, purpose: str | None = None) -> None:
    """进入 AI 操作前设置调用上下文（项目 / 任务 / 需求 / 发起人），调用日志据此归属。"""
    from app.llm.calllog import set_ai_context

    ctx = (record.context or {}) if record is not None else {}
    project = project or ctx.get("project")
    set_ai_context(task_id=record.task_id if record is not None else None,
                   project=project,
                   requirement_id=requirement_id or ctx.get("requirement_id"),
                   by=_operator(request), purpose=purpose)
    _set_profile_context(request.app, project)
    if record is not None:   # 任务颗粒度：这个任务后续的查漏 / 评审 / 生成 / 对话都按它发起时选的档
        from app.agents.context import set_density

        set_density(ctx.get("density"))


def _set_profile_context(app, project: str | None) -> None:
    """项目画像进入 Agent 上下文（拆解 / 生成 / 评审 / 查漏 / 需求分析统一取用）；故障降级为无画像。"""
    from app.agents.context import set_profile

    try:
        desc = (app.state.projects.get(project) or {}).get("description", "") if project else ""
        set_profile(app.state.profiles.render(project, get_settings().profile_budget_chars, description=desc))
    except Exception as e:
        logger.warning("项目画像加载失败，降级为无画像：{}", e)
        set_profile(None)


def _accumulator(app):
    from app.knowledge.accumulate import KnowledgeAccumulator

    acc = getattr(app.state, "accumulator", None)
    if acc is None:
        acc = app.state.accumulator = KnowledgeAccumulator(app)
    return acc


def _maybe_auto_profile(app, project: str | None, by: str | None = None) -> None:
    """任务有新产出后：达到刷新条件即后台提炼一版项目画像草稿（等待管理员确认），故障只记日志。"""
    from app.knowledge.profile import gather_material, should_auto_extract

    try:
        if not should_auto_extract(app, project):
            return
    except Exception as e:
        logger.warning("项目画像自动提炼判定失败：{}", e)
        return
    acc = _accumulator(app)

    async def _job() -> None:
        from app.agents.profile import run_profile_extract
        from app.llm.calllog import set_ai_context

        set_ai_context(project=project, purpose="项目画像提炼（自动）", by=by)
        material, stats = gather_material(app, project, get_settings().profile_material_chars)
        current = (app.state.profiles.get(project) or {}).get("active")
        out = await run_profile_extract(app.state.llm, material, current, None)
        app.state.profiles.save_draft(project, out["profile"], {"model": out["model_name"], "trigger": "auto",
                                                               "by": by, **stats})
        logger.info("项目画像自动提炼完成：{}（素材 需求 {} / 任务 {} / 测试点 {} / 用例 {}），等待管理员确认",
                    project, stats["requirements"], stats["tasks"], stats["points"], stats["cases"])

    acc.schedule(f"profile:{project}", _job)


def _task(request: Request, task_id: str, action: str) -> TaskRecord:
    """取任务并校验其所属项目权限（404 优先于 403，避免探测存在性；同项目内按动作细分）。"""
    record = request.app.state.tasks.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    _require_project(request, (record.context or {}).get("project"), action)
    return record


def _plan(request: Request, plan_id: str, action: str) -> dict:
    plan = request.app.state.plans.get(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"测试计划不存在: {plan_id}")
    _require_project(request, plan.get("project"), action)
    return plan


class LoginBody(BaseModel):
    username: str
    password: str
    otp: str | None = None  # 两步验证动态码（绑定用户必填，二段式提交）


@router.post("/api/v1/auth/login")
async def auth_login(request: Request, body: LoginBody) -> dict:
    from app.auth import AuthError
    from app.auth.store import IpNotAllowed, OtpRequired

    from app.audit import record as audit

    from fastapi.concurrency import run_in_threadpool

    ua = request.headers.get("User-Agent", "")
    try:
        # PBKDF2 120k 轮约 50~100ms：放线程池，避免并发登录拖住事件循环
        token, user = await run_in_threadpool(
            request.app.state.auth.login, body.username, body.password, otp=body.otp, ip=_client_ip(request)
        )
    except OtpRequired:
        # 口令正确但需动态码：不签发会话，前端展示验证码输入后重新提交
        return {"otp_required": True}
    except IpNotAllowed as e:
        # 登录 IP 白名单未命中：口令未校验即拒绝，安全日志单独记「登录被拒」并带 IP
        audit(user=body.username.strip(), ip=_client_ip(request), ua=ua, kind="auth", action="登录被拒（IP 未加白）",
              target=body.username.strip(), method="POST", path="/api/v1/auth/login", status=403, detail=str(e))
        logger.warning("登录被拒：用户 {} IP {} 不在白名单", body.username.strip(), _client_ip(request) or "-")
        raise HTTPException(status_code=403, detail=str(e))
    except AuthError as e:
        audit(user=body.username.strip(), ip=_client_ip(request), ua=ua, kind="auth", action="登录失败",
              target=body.username.strip(), method="POST", path="/api/v1/auth/login", status=401, detail=str(e))
        raise HTTPException(status_code=401, detail=str(e))
    audit(user=user["username"], ip=_client_ip(request), ua=ua, kind="auth", action="登录成功",
          target=user["username"], method="POST", path="/api/v1/auth/login", status=200)
    logger.info("用户 {} 登录成功（IP {}）", user["username"], user.get("last_login_ip") or "-")
    return {"token": token, "user": _with_memberships(request, user)}


# ---- 安全设置（系统级开关）----


def _auth_settings_view(request: Request) -> dict:
    auth = request.app.state.auth
    # totp_required 返回的是存储值（总开关关闭时保留但不生效），页面据此回显三态：关闭 / 自愿绑定 / 强制全员绑定
    return {"totp_enabled": auth.totp_policy(), "totp_required": auth.totp_required_setting(),
            "access_mode": _access_mode(request), "ip_whitelist_enabled": auth.ip_whitelist()["enabled"]}


@router.get("/api/v1/auth/settings")
async def auth_settings(request: Request) -> dict:
    """系统级开关：两步验证（总开关 + 是否强制全员绑定）、数据可见范围模式（登录用户可读，用于界面展隐）。"""
    return _auth_settings_view(request)


class AuthSettingsBody(BaseModel):
    totp_enabled: bool | None = None
    totp_required: bool | None = None   # 强制全员绑定：未绑定的账号登录后只能先绑定验证器（总开关关闭时不生效）
    access_mode: str | None = None   # open / line / member


@router.put("/api/v1/auth/settings")
async def update_auth_settings(request: Request, body: AuthSettingsBody) -> dict:
    """更新安全设置（管理员）：关闭两步验证后全平台登录不再校验动态码，也不可新绑定；
    已绑定用户的密钥保留，重新开启后继续生效。totp_required=true 为强制全员绑定：未绑定的账号
    （包括操作人自己）下一次请求起只能先绑定验证器，绑定前其余接口返回 403 must_bind_totp。"""
    _require_perm(request, "sys.settings")
    if body.totp_enabled is not None:
        request.app.state.auth.set_totp_policy(body.totp_enabled)
        logger.info("两步验证功能总开关：{}", "开启" if body.totp_enabled else "关闭")
    if body.totp_required is not None:
        request.app.state.auth.set_totp_required(body.totp_required)
        logger.info("两步验证强制全员绑定：{}", "开启" if body.totp_required else "关闭")
    if body.access_mode is not None:
        from app.auth import AuthError

        try:
            request.app.state.auth.set_access_mode(body.access_mode)
        except AuthError as e:
            raise HTTPException(status_code=400, detail=str(e))
        logger.info("数据可见范围模式：{}", body.access_mode)
    return _auth_settings_view(request)


# ---- 登录 IP 白名单（管理员）----


class IpWhitelistEntry(BaseModel):
    ip: str            # 单个 IP 或 CIDR 网段
    note: str = ""     # 备注：谁 / 哪里（≤ 64 字）


class IpWhitelistBody(BaseModel):
    enabled: bool | None = None
    entries: list[IpWhitelistEntry] | None = None   # 不传则名单不变


def _ip_whitelist_view(request: Request) -> dict:
    out = request.app.state.auth.ip_whitelist()
    out["client_ip"] = _client_ip(request)   # 服务端看到的操作人 IP：加白前先确认这个，而不是本机网卡地址
    return out


@router.get("/api/v1/auth/ip-whitelist")
async def get_ip_whitelist(request: Request) -> dict:
    """登录 IP 白名单（管理员）：开关、名单与当前请求的来源 IP。开启后只有名单内 IP 能登录。"""
    _require_perm(request, "sys.settings")
    return _ip_whitelist_view(request)


@router.put("/api/v1/auth/ip-whitelist")
async def update_ip_whitelist(request: Request, body: IpWhitelistBody) -> dict:
    """整体保存开关与名单（管理员）。开启状态下操作人当前 IP 必须在名单里，否则 400，避免把自己锁在外面。"""
    from app.auth import AuthError

    user = _require_perm(request, "sys.settings")
    try:
        request.app.state.auth.set_ip_whitelist(
            enabled=body.enabled,
            entries=[e.model_dump() for e in body.entries] if body.entries is not None else None,
            operator=user["username"], operator_ip=_client_ip(request),
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _ip_whitelist_view(request)


# ---- 两步验证（TOTP：Google Authenticator / 海月盾等标准验证器）----


@router.post("/api/v1/auth/totp/setup")
async def totp_setup(request: Request) -> dict:
    """开始绑定：返回密钥、otpauth URI 与二维码 SVG（本地生成），扫码后回填动态码确认。"""
    from app.auth import AuthError
    from app.auth.totp import otpauth_uri, qr_svg

    user = _current_user(request)
    try:
        secret = request.app.state.auth.totp_setup(user["username"])
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    uri = otpauth_uri(secret, user["username"])
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


class TotpCodeBody(BaseModel):
    code: str


@router.post("/api/v1/auth/totp/enable")
async def totp_enable(request: Request, body: TotpCodeBody) -> dict:
    from app.auth import AuthError

    user = _current_user(request)
    try:
        request.app.state.auth.totp_enable(user["username"], body.code)
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info("用户 {} 已绑定两步验证", user["username"])
    return {"ok": True, "message": "两步验证已启用，下次登录需输入动态验证码"}


class TotpDisableBody(BaseModel):
    password: str
    code: str


@router.post("/api/v1/auth/totp/disable")
async def totp_disable(request: Request, body: TotpDisableBody) -> dict:
    from app.auth import AuthError

    user = _current_user(request)
    try:
        request.app.state.auth.totp_disable(user["username"], body.password, body.code)
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info("用户 {} 已解绑两步验证", user["username"])
    return {"ok": True}


@router.post("/api/v1/auth/logout")
async def auth_logout(request: Request) -> dict:
    header = request.headers.get("Authorization", "")
    request.app.state.auth.logout(header.removeprefix("Bearer ").strip())
    return {"ok": True}


def _with_memberships(request: Request, user: dict) -> dict:
    """用户信息附加：可见项目、角色名称 / 级别 / 功能权限（前端显隐与后端同口径）、收藏 / 最近访问。"""
    mode = _access_mode(request)
    roles = request.app.state.roles
    visible = _visible_projects(request)
    projects = [{"project": p["name"], "role": user["role"], "status": p["status"]}
                for p in request.app.state.projects.list() if visible is None or p["name"] in visible]
    user = {**user, "role_name": roles.name_of(user["role"]), "role_level": roles.level_of(user["role"]),
            "permissions": sorted(_perms(request)), "sees_all": visible is None}
    return {**user, "projects": projects, "prefs": request.app.state.user_prefs.get(user["username"]),
            "open_projects": mode == "open", "access_mode": mode,
            "business_lines": request.app.state.business_lines.lines_of(user["username"])}


@router.get("/api/v1/auth/me")
async def auth_me(request: Request) -> dict:
    return _with_memberships(request, _current_user(request))


class ProfileBody(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    avatar: str | None = None  # 内联 data URL 或图片地址（≤150KB）


@router.put("/api/v1/auth/me")
async def auth_update_me(request: Request, body: ProfileBody) -> dict:
    """用户自助维护资料（3.1）。免登模式下无真实账号，直接返回。"""
    from app.auth import AuthError

    user = _current_user(request)
    if not request.app.state.auth.exists(user["username"]):
        return _with_memberships(request, user)
    try:
        updated = request.app.state.auth.update_profile(
            user["username"], **body.model_dump(exclude_none=True)
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _with_memberships(request, updated)


class PasswordBody(BaseModel):
    old_password: str
    new_password: str


@router.post("/api/v1/auth/password")
async def auth_change_password(request: Request, body: PasswordBody) -> dict:
    from app.auth import AuthError

    user = _current_user(request)
    try:
        request.app.state.auth.change_password(user["username"], body.old_password, body.new_password)
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "message": "密码已修改，请重新登录"}


class UserBody(BaseModel):
    username: str
    password: str
    role: str = "member"
    name: str = ""
    email: str = ""
    phone: str = ""


@router.get("/api/v1/auth/users")
async def auth_list_users(
    request: Request, keyword: str = "", role: str = "", status: str = "", project: str = "", totp: str = "",
    page: int = 0, page_size: int = 20,
) -> dict:
    """用户列表（管理员）：含资料/状态/最后登录，并附所属项目与项目角色（3.1「查看所属项目」）。

    keyword 匹配用户名 / 姓名 / 邮箱 / 手机 / 所属项目；role / status / project 精确筛选；totp=on/off 按两步验证筛；
    role_counts / status_counts / projects 按全集统计（不随筛选变化）；page 为 0 时返回全部（兼容内部调用）。
    """
    _require_perm(request, "sys.users")
    if totp and totp not in ("on", "off"):
        raise HTTPException(status_code=400, detail="totp 仅支持 on / off")
    pstore = request.app.state.projects
    users = request.app.state.auth.list_users()
    for u in users:
        u["projects"] = pstore.projects_of(u["username"])
        u["lines"] = [l["business_line"] for l in request.app.state.business_lines.lines_of(u["username"])]
    roles = request.app.state.roles
    for u in users:
        u["role_name"], u["role_level"] = roles.name_of(u.get("role")), roles.level_of(u.get("role"))
    role_counts = {r["key"]: sum(1 for u in users if u.get("role") == r["key"]) for r in roles.list()}
    status_counts = {st: sum(1 for u in users if u.get("status", "active") == st) for st in ("active", "disabled")}
    projects = sorted({p["project"] for u in users for p in u["projects"]})
    kw = keyword.strip().lower()
    if kw:
        users = [u for u in users if any(kw in str(u.get(k) or "").lower() for k in ("username", "name", "email", "phone"))
                 or any(kw in p["project"].lower() for p in u["projects"])]
    if role:
        users = [u for u in users if u.get("role") == role]
    if status:
        users = [u for u in users if u.get("status", "active") == status]
    if project:
        users = [u for u in users if any(p["project"] == project for p in u["projects"])]
    if totp:
        users = [u for u in users if bool(u.get("totp_enabled")) == (totp == "on")]
    total = len(users)
    meta = {"total": total, "role_counts": role_counts, "status_counts": status_counts, "projects": projects}
    if page <= 0:
        return {"users": users, **meta}
    page_size = min(max(1, page_size), 200)
    pages = max(1, -(-total // page_size))
    page = min(max(1, page), pages)
    start = (page - 1) * page_size
    return {"users": users[start:start + page_size], **meta, "page": page, "page_size": page_size, "pages": pages}


@router.get("/api/v1/auth/users/lookup")
async def auth_lookup_users(request: Request) -> dict:
    """成员添加时的用户名联想：系统管理员或任一项目的项目管理员可用，只返回正常状态用户的用户名与姓名。"""
    if not any(_has_perm(request, a) for a in ("project.members", "line.manage", "plan.assign", "sys.users")):
        raise HTTPException(status_code=403, detail="当前角色没有成员管理权限，不能查询用户列表")
    users = [{"username": u["username"], "name": u.get("name", "")}
             for u in request.app.state.auth.list_users() if u.get("status", "active") == "active"]
    return {"users": users}


@router.post("/api/v1/auth/users")
async def auth_add_user(request: Request, body: UserBody) -> dict:
    from app.auth import AuthError

    _require_perm(request, "sys.users")
    _guard_role_grant(request, body.role)
    try:
        return request.app.state.auth.add_user(
            body.username, body.password, body.role,
            name=body.name, email=body.email, phone=body.phone,
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _guard_role_grant(request: Request, role: str | None, target: str | None = None) -> None:
    """防越权：非系统管理员不能动系统管理员账号，也不能把人设成权限超出自己的角色。"""
    if _is_admin(request):
        return
    auth, roles = request.app.state.auth, request.app.state.roles
    if target and auth.exists(target) and auth.public_user(target).get("role") == "admin":
        raise HTTPException(status_code=403, detail="只有系统管理员可以修改系统管理员账号")
    if role and not roles.permissions(role) <= _perms(request):
        raise HTTPException(status_code=403, detail=f"不能授予权限超出自己的角色「{roles.name_of(role)}」")


class UserUpdateBody(BaseModel):
    role: str | None = None          # 修改角色（admin/member）
    new_password: str | None = None  # 重置密码（无需原密码，重置后该用户需重新登录）
    reset_totp: bool = False         # 重置两步验证（手机丢失等场景解绑，用户可重新绑定）
    status: str | None = None        # active / disabled（禁用即会话失效）
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    avatar: str | None = None


@router.put("/api/v1/auth/users/{username}")
async def auth_update_user(request: Request, username: str, body: UserUpdateBody) -> dict:
    """管理员管理用户（重置密码 / 修改角色 / 重置两步验证）。"""
    from app.auth import AuthError

    operator = _require_perm(request, "sys.users")
    _guard_role_grant(request, body.role, target=username)
    fields = body.model_dump(exclude_none=True)
    fields.pop("reset_totp", None)
    if not fields and not body.reset_totp:
        raise HTTPException(status_code=400, detail="请提供要修改的角色、资料、状态、新密码或重置两步验证")
    try:
        user = request.app.state.auth.admin_update(
            username, reset_totp=body.reset_totp, operator=operator["username"], **fields
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = "；".join(x for x in [
        f"角色→{_role_label(request, body.role)}" if body.role else "", f"状态→{body.status}" if body.status else "",
        "重置密码" if body.new_password else "", "重置两步验证" if body.reset_totp else "",
        "修改资料" if any(k in fields for k in ("name", "email", "phone", "avatar")) else ""] if x)
    logger.info("管理员更新用户 {}：角色={} 状态={} 重置密码={} 重置两步验证={} 资料字段={}",
                username, body.role or "-", body.status or "-", bool(body.new_password),
                body.reset_totp, [k for k in fields if k in ("name", "email", "phone", "avatar")])
    user["projects"] = request.app.state.projects.projects_of(username)
    return user


@router.delete("/api/v1/auth/users/{username}")
async def auth_delete_user(request: Request, username: str) -> dict:
    from app.auth import AuthError

    from app.projects import ProjectError

    operator = _require_perm(request, "sys.users")
    _guard_role_grant(request, None, target=username)
    try:
        request.app.state.auth.delete_user(username, operator=operator["username"])
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        request.app.state.projects.remove_user_everywhere(username)
    except ProjectError as e:  # 前置已校验，双保险
        raise HTTPException(status_code=400, detail=str(e))
    return {"deleted": username}


# ---- 角色与权限：角色 = 名称 + 级别 + 勾选的功能权限 ----


class RoleBody(BaseModel):
    name: str | None = None
    level: str | None = None          # platform / line / project / normal
    description: str | None = None
    permissions: list[str] | None = None


def _role_view(request: Request, role: dict, counts: dict[str, int]) -> dict:
    from app.permissions import ADMIN_ROLE, LEVELS

    roles = request.app.state.roles
    level = roles.level_of(role["key"])
    return {**role, "level": level, "level_label": LEVELS[level], "permissions": sorted(roles.permissions(role["key"])),
            "locked": role["key"] == ADMIN_ROLE, "users": counts.get(role["key"], 0)}


@router.get("/api/v1/roles")
async def list_roles(request: Request) -> dict:
    """角色清单 + 可勾选的权限分组（每项带所在层：勾选它至少需要的角色级别）。"""
    from app.permissions import IMPLIED_BY, LEVELS, PERMISSION_GROUPS, action_level

    if not (_has_perm(request, "sys.roles") or _has_perm(request, "sys.users")):
        raise _no_perm(request, "sys.roles")
    counts: dict[str, int] = {}
    for u in request.app.state.auth.list_users():
        counts[u["role"]] = counts.get(u["role"], 0) + 1
    groups = [{"key": g["key"], "label": g["label"],
               "items": [{"key": k, "label": label, "level": action_level(k), "implied_by": IMPLIED_BY.get(k)}
                         for k, label in g["items"]]}
              for g in PERMISSION_GROUPS]
    return {"roles": [_role_view(request, r, counts) for r in request.app.state.roles.list()],
            "groups": groups, "levels": LEVELS, "my_permissions": sorted(_perms(request))}


def _guard_role_edit(request: Request, permissions: list[str] | None) -> None:
    if permissions is not None and not _is_admin(request) and not set(permissions) <= _perms(request):
        raise HTTPException(status_code=403, detail="不能给角色勾选自己没有的权限")


@router.post("/api/v1/roles")
async def create_role(request: Request, body: RoleBody) -> dict:
    from app.roles import RoleError

    _require_perm(request, "sys.roles")
    _guard_role_edit(request, body.permissions or [])
    try:
        role = request.app.state.roles.create(body.name or "", body.description or "", body.permissions or [],
                                              level=body.level or "normal", operator=_operator(request))
    except RoleError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_target = role["key"]
    request.state.audit_detail = f"{role['name']}（{role['level']}，{len(role['permissions'])} 项权限）"
    return _role_view(request, role, {})


@router.put("/api/v1/roles/{key}")
async def update_role(request: Request, key: str, body: RoleBody) -> dict:
    from app.roles import RoleError

    _require_perm(request, "sys.roles")
    _guard_role_edit(request, body.permissions)
    roles = request.app.state.roles
    before = roles.get(key)
    if before is None:
        raise HTTPException(status_code=404, detail=f"角色不存在: {key}")
    if not _is_admin(request) and not roles.permissions(key) <= _perms(request):
        raise HTTPException(status_code=403, detail="不能修改权限超出自己的角色")
    try:
        role = roles.update(key, name=body.name, description=body.description, permissions=body.permissions,
                            level=body.level, operator=_operator(request))
    except RoleError as e:
        raise HTTPException(status_code=400, detail=str(e))
    from app.permissions import ACTION_LABELS

    old, new = set(before.get("permissions") or []), set(role["permissions"])
    added, removed = sorted(new - old), sorted(old - new)
    request.state.audit_detail = "；".join(x for x in [
        role["name"],
        "勾选 " + "、".join(ACTION_LABELS.get(a, a) for a in added) if added else "",
        "取消 " + "、".join(ACTION_LABELS.get(a, a) for a in removed) if removed else ""] if x)
    counts = {key: sum(1 for u in request.app.state.auth.list_users() if u["role"] == key)}
    return _role_view(request, role, counts)


@router.delete("/api/v1/roles/{key}")
async def delete_role(request: Request, key: str) -> dict:
    from app.roles import RoleError

    _require_perm(request, "sys.roles")
    roles = request.app.state.roles
    role = roles.get(key)
    if role is None:
        raise HTTPException(status_code=404, detail=f"角色不存在: {key}")
    using = [u["username"] for u in request.app.state.auth.list_users() if u["role"] == key]
    if using:
        raise HTTPException(status_code=400, detail=f"还有 {len(using)} 个用户在用这个角色（{'、'.join(using[:5])}），请先给他们换角色")
    if not _is_admin(request) and not roles.permissions(key) <= _perms(request):
        raise HTTPException(status_code=403, detail="不能删除权限超出自己的角色")
    try:
        roles.delete(key)
    except RoleError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = role["name"]
    return {"deleted": key}


# ---- 模型接入配置（F-1-x 管理界面）----


@router.get("/api/v1/models")
async def list_models(request: Request) -> dict:
    """模型清单（不含密钥信息），供前端任务创建时选择（F-1-4）。"""
    registry = request.app.state.registry
    return {"default_model": registry.default_model, "models": registry.list_public(),
            "requirement_extract_model": get_settings().requirement_extract_model or registry.default_model,
            "default_density": _density_param(None)}   # 新任务默认颗粒度（发起任务对话框的初始选项）


@router.get("/api/v1/models/config")
async def get_models_config(request: Request) -> dict:
    """完整模型接入配置（管理员）：含 base_url / 密钥环境变量名 / 降级链路，不含密钥值。"""
    _require_perm(request, "sys.models")
    registry = request.app.state.registry
    import os

    return {
        "default_model": registry.default_model,
        "max_retries": registry.max_retries,
        "monthly_budget_usd": registry.monthly_budget_usd,
        "models": [
            {**m.model_dump(), "api_key_set": bool(not m.api_key_env or os.environ.get(m.api_key_env))}
            for m in registry.all()
        ],
    }


class ModelsConfigBody(BaseModel):
    default_model: str | None = None  # 空时取清单第一个；清单为空则无默认
    max_retries: int = 1
    monthly_budget_usd: float = 0     # 月预算（美元），0 表示不设；AI 中心按单价折算已消费并显示余额
    models: list[dict]


@router.put("/api/v1/models/config")
async def update_models_config(request: Request, body: ModelsConfigBody) -> dict:
    """更新模型接入配置（管理员）：整体校验 → 写回 models.yaml → 热重载注册表与客户端。

    密钥仍走环境变量（api_key_env 只存变量名），配置文件不落任何密钥值。
    """
    import yaml

    from app.llm.client import LLMClient
    from app.llm.registry import ModelRegistry
    from app.llm.schemas import ModelConfig

    _require_perm(request, "sys.models")
    try:
        models = [ModelConfig.model_validate(m) for m in body.models]
        registry = ModelRegistry(
            default_model=body.default_model, models=models, max_retries=max(0, body.max_retries),
            monthly_budget_usd=body.monthly_budget_usd,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"模型配置不合法: {e}")
    for m in models:
        # 密钥变量名白名单：只允许 *_API_KEY / *_TOKEN / *_KEY 且不得指向平台自身配置，防止把任意环境变量当密钥外发
        if m.api_key_env and (not re.fullmatch(r"[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|KEY)", m.api_key_env)
                              or m.api_key_env.startswith("TIANGONG_")):
            raise HTTPException(status_code=400, detail=f"模型 {m.name} 的密钥环境变量名 {m.api_key_env} 不合法（须形如 XXX_API_KEY，且不能是 TIANGONG_ 配置项）")
        if not re.match(r"^https?://[A-Za-z0-9.\-_:\[\]]+(/.*)?$", m.base_url or ""):
            raise HTTPException(status_code=400, detail=f"模型 {m.name} 的 base_url 不合法（须为 http(s) 地址）")

    # 保留 embeddings 段原样写回（Embedding 选型已定型，不在此界面管理）
    path = get_settings().models_config_path
    existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data = {
        "default_model": registry.default_model,
        "max_retries": registry.max_retries,
        "monthly_budget_usd": registry.monthly_budget_usd,
        "models": [m.model_dump() for m in models],
    }
    for key in ("default_embedding", "embeddings"):
        if key in existing:
            data[key] = existing[key]
    header = (
        "# LLM 模型配置（F-1-1 ~ F-1-5）——本文件由平台「模型配置」界面管理，手工注释不会保留。\n"
        "# 密钥不写入本文件：api_key_env 为密钥所在环境变量名，请在部署环境/.env 中配置。\n"
    )
    import os
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".models.", suffix=".yaml")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    os.replace(tmp, path)  # 原子替换：并发写或中途崩溃不会留下半截 YAML

    request.app.state.registry = registry
    request.app.state.llm = LLMClient(registry)
    logger.info("模型配置已更新并热重载：默认={} 共 {} 个模型", registry.default_model, len(models))
    return {"default_model": registry.default_model, "models": registry.list_public()}


class ModelTestBody(BaseModel):
    name: str


@router.post("/api/v1/models/test")
async def test_model(request: Request, body: ModelTestBody) -> dict:
    _ai_ctx(request, purpose="模型连通性测试")
    """连通性测试（管理员）：向指定模型发送一次最小请求，返回耗时与结果。"""
    _require_perm(request, "sys.models")
    try:
        cfg = request.app.state.registry.get(body.name)
    except UnknownModelError as e:
        raise HTTPException(status_code=404, detail=str(e))
    import os
    if cfg.api_key_env and not os.environ.get(cfg.api_key_env):
        # 密钥缺失是最常见的接入失败原因，直接说清楚；.env 只在启动时读取，改后须重启
        return {"ok": False, "model": body.name,
                "error": f"密钥环境变量 {cfg.api_key_env} 未设置：请写入部署环境或 .env 后重启服务再测"}
    try:
        # 只测这一个模型，不走降级链路：否则密钥错/模型名错时备用模型回了 pong 也会显示成功
        result = await request.app.state.llm.chat(
            [{"role": "user", "content": "ping，请只回复 pong"}],
            model=body.name, max_tokens=64, fallback=False,
        )
        return {"ok": True, "model": result.model_name, "provider": result.provider,
                "elapsed_ms": result.elapsed_ms, "reply": result.content[:50]}
    except Exception as e:
        return {"ok": False, "model": body.name, "error": _public_error(e)}


def _safe_filename(name: str | None) -> str:
    """去掉目录部分与控制/引号字符；空名或 . / .. 兜底为 unnamed。"""
    base = Path(name or "").name
    base = re.sub(r"[\x00-\x1f<>\"'\\|]", "_", base).strip()
    if base in ("", ".", ".."):
        base = "unnamed"
    return base[:150]


def _public_error(e: Exception) -> str:
    """对外错误文案：只给异常类型与首行，细节留在日志（避免回传 base_url / 请求体等内部信息）。"""
    text = str(e).splitlines()[0] if str(e) else e.__class__.__name__
    return f"{e.__class__.__name__}: {text[:160]}"


async def _read_upload(upload: UploadFile, task_dir: Path, max_bytes: int, unique: bool = True) -> Path:
    """文件限制校验（F-2-8）：分块读取、超限即中止（不整读入内存）；落盘名加随机前缀防同名覆盖。"""
    dest_dir = task_dir / "uploads"
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_filename(upload.filename)
    dest = dest_dir / (f"{uuid.uuid4().hex[:8]}_{safe}" if unique else safe)
    size = 0
    with dest.open("wb") as fh:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                fh.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=413,
                    detail=f"文件 {upload.filename} 超过大小上限 {max_bytes // (1024 * 1024)}MB",
                )
            fh.write(chunk)
    return dest


def _upload_list(files: list[UploadFile] | None, file: UploadFile | None, what: str = "文件") -> list[UploadFile]:
    """多文件上传统一入口：`files` 多选为主，兼容旧的单文件字段 `file`；一个都没有则 400。"""
    uploads = [u for u in (files or []) if u is not None and (u.filename or "").strip()]
    if file is not None and (file.filename or "").strip():
        uploads.insert(0, file)
    if not uploads:
        raise HTTPException(status_code=400, detail=f"请选择{what}")
    return uploads


async def _save_uploads(files: list[UploadFile], text: str, save_dir: Path, max_bytes: int) -> list[tuple[Path, str]]:
    """上传落盘（请求内完成，快）：返回 [(落盘路径, 原始文件名)]；无文件也无文本时 400。"""
    try:
        saved = [(await _read_upload(upload, save_dir, max_bytes), _safe_filename(upload.filename)) for upload in files]
    except UnsafeFileError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not saved and not text.strip():
        raise HTTPException(status_code=400, detail="请上传需求文件或粘贴需求文本")
    return saved


async def _parse_saved(saved: list[tuple[Path, str]], text: str, llm) -> list:
    """解析已落盘的文件 + 粘贴文本（F-2-5 混合上传），返回 ParsedDocument 列表。

    图片文件走 Vision 模型多模态理解（F-2-3），其余格式走本地解析器。大文件 / 多图片可能耗时数分钟，
    后台模式下在任务入库之后执行（进度阶段 parsing），列表随时可见。
    """
    import asyncio

    docs = []
    failed: list[str] = []
    for path, source in saved:
        try:
            if path.suffix.lower() in IMAGE_SUFFIXES:
                doc = await parse_image(path, llm)
            else:
                # 文档解析是 CPU 密集同步代码：放线程池；内嵌图片经 Vision 理解后回填原位置
                doc = await enrich_images(await asyncio.to_thread(parse_file, path), llm)
        except (UnsupportedFormatError, ScannedPDFError, UnsafeFileError, UnicodeDecodeError, ValueError) as e:
            # 不限制上传格式：单个文件读不出来只记录并跳过，其余文件与文本照常解析；全部失败才报错
            logger.warning("需求文件跳过 {}：{}", source, e)
            failed.append(f"{source}：{e}")
            continue
        except NoVisionModelError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except AllModelsFailedError as e:
            raise HTTPException(status_code=502, detail=f"图片解析失败（Vision 模型不可用）：{e}")
        doc.source = source  # 来源显示原始文件名（落盘名带随机前缀）
        docs.append(doc)
    if text.strip():
        docs.append(parse_text(text))
    if not docs:
        if failed:
            raise HTTPException(status_code=400, detail="上传的文件都无法读取：" + "；".join(failed))
        raise HTTPException(status_code=400, detail="请上传需求文件或粘贴需求文本")
    return docs


async def _parse_inputs(
    files: list[UploadFile], text: str, save_dir: Path, max_bytes: int, llm
) -> list:
    """落盘 + 解析一步完成（同步路径 / 解析预览 / 需求附件）。"""
    return await _parse_saved(await _save_uploads(files, text, save_dir, max_bytes), text, llm)


def _merge_docs(docs: list) -> str:
    parts = []
    for doc in docs:
        if doc.source == "text":
            parts.append(doc.full_text)
        else:
            parts.append(f"【文件：{doc.source}】\n{doc.full_text}")
    return "\n\n".join(parts)


@router.post("/api/v1/parse")
async def preview_parse(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    text: str = Form(default=""),
) -> dict:
    """解析结果预览（F-2-7）：返回结构化解析结果供确认修正，修正后以 text 提交创建任务。"""
    from app.parsers.chunking import split_text

    _require_perm(request, "point.ai")
    _ai_ctx(request, purpose="解析预览")
    settings = get_settings()
    import shutil
    preview_dir = request.app.state.tasks.output_dir / "_previews" / uuid.uuid4().hex[:12]
    try:
        docs = await _parse_inputs(
            files, text, preview_dir, settings.max_upload_size_mb * 1024 * 1024, request.app.state.llm
        )
    finally:
        shutil.rmtree(preview_dir, ignore_errors=True)  # 预览文件用后即删
    merged = _merge_docs(docs)
    return {
        "documents": [
            {
                "source": doc.source,
                "doc_type": doc.doc_type,
                "sections": [s.model_dump() for s in doc.sections],
                "tables": doc.tables,
                "full_text": doc.full_text,
                "check": doc.check,
            }
            for doc in docs
        ],
        "merged_text": merged,
        "total_chars": len(merged),
        "estimated_chunks": len(split_text(merged, settings.chunk_max_chars)),
    }


@router.post("/api/v1/templates")
async def upload_template(
    request: Request,
    file: UploadFile = File(...),
    name: str | None = Form(default=None),
) -> dict:
    _require_perm(request, "sys.templates")
    """上传模板并自动识别字段结构（F-4-1）；返回识别草稿供确认调整（F-4-3）。"""
    settings = get_settings()
    content = await file.read()
    if len(content) > settings.max_upload_size_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail="模板文件超过大小上限")
    tmp = request.app.state.tasks.output_dir / "_template_uploads" / Path(file.filename or "t").name
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(content)
    try:
        template = recognize_template(tmp, name=name)
    except TemplateParseError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.app.state.templates.save(template)
    return template.model_dump()


@router.get("/api/v1/templates")
async def list_templates(request: Request) -> dict:
    store = request.app.state.templates
    return {"default_id": store.default_id, "templates": store.list()}


@router.get("/api/v1/templates/{template_id}")
async def get_template(request: Request, template_id: str) -> dict:
    template = request.app.state.templates.get(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    return template.model_dump()


@router.put("/api/v1/templates/{template_id}")
async def update_template(request: Request, template_id: str, body: CustomTemplate) -> dict:
    """字段映射确认与调整（F-4-3）：整体覆盖模板定义。"""
    _require_perm(request, "sys.templates")
    store = request.app.state.templates
    if store.get(template_id) is None:
        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    body.template_id = template_id
    return store.save(body).model_dump()


@router.delete("/api/v1/templates/{template_id}")
async def delete_template(request: Request, template_id: str) -> dict:
    _require_perm(request, "sys.templates")
    try:
        existed = request.app.state.templates.delete(template_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not existed:
        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    return {"deleted": template_id}


@router.post("/api/v1/templates/{template_id}/default")
async def set_default_template(request: Request, template_id: str) -> dict:
    _require_perm(request, "sys.templates")
    try:
        request.app.state.templates.set_default(template_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]))
    return {"default_id": template_id}


def _knowledge_spaces(app, space: str | None) -> str | list[str] | None:
    """检索范围：本项目 + 同产品线的其他项目（历史用例复用）+ 公共层（公共层由存储层自动并入）。"""
    if not space:
        return space
    try:
        siblings = app.state.projects.siblings(space)
    except Exception:
        siblings = []
    return [space, *siblings] if siblings else space


def _knowledge_query(requirement: str, limit: int = 1500) -> str:
    """检索 query：需求开头 + 全文标题行。只取开头会让长需求后半部分的模块检索不到相关知识。"""
    head = requirement[: limit // 2]
    heads = [ln.strip().lstrip("#").strip() for ln in requirement.splitlines() if ln.lstrip().startswith("#")]
    titles = "\n".join(dict.fromkeys(h for h in heads if h))
    return f"{head}\n{titles}"[:limit] if titles else requirement[:limit]


async def _gather_knowledge(
    app, requirement: str, stages: tuple[str, ...], space: str | None
) -> tuple[dict, list[dict]]:
    """知识管家编排（F-7-6）：按阶段检索三大知识库并按 5:3:2 配额装填。

    知识链路任何故障均降级为无知识注入，不阻塞生成主链路（容错优先）。
    返回 ({"cases": 历史用例文本, "refs": 需求/规则文本}, 知识快照)。
    """
    from app.knowledge.steward import KnowledgeSteward

    out: dict = {"cases": None, "refs": None}
    snapshot: list[dict] = []
    try:
        service = _knowledge_service(app)
        if not service.store.list_docs():
            return out, snapshot
        steward = KnowledgeSteward(service, budget_chars=get_settings().knowledge_budget_chars)
        query = _knowledge_query(requirement)
        space = _knowledge_spaces(app, space)
        if "analysis" in stages:
            bundle = await steward.for_analysis(query, space=space)
            if not bundle.empty:
                out["cases"] = bundle.render()
                snapshot.extend(bundle.snapshot)
        if "generation" in stages:
            bundle = await steward.for_generation(query, space=space)
            if not bundle.empty:
                out["refs"] = bundle.render()
                snapshot.extend(bundle.snapshot)
        if snapshot:
            logger.info("知识注入：{} 个切片，共 {} 字", len(snapshot), sum(x["chars"] for x in snapshot))
    except Exception as e:
        logger.warning("知识检索故障，降级为无知识注入：{}", e)
        return {"cases": None, "refs": None}, snapshot
    return out, snapshot


def _gather_memories(app, requirement: str, project: str | None) -> tuple[str | None, list[dict]]:
    """记忆检索注入（F-8-7）：用户偏好 + 当前项目记忆，独立预算，故障降级不阻塞主链路。"""
    try:
        notes, snapshot = app.state.memory.retrieve(
            _knowledge_query(requirement), project=project, budget_chars=get_settings().memory_budget_chars
        )
        if snapshot:
            logger.info("记忆注入：{} 条（项目={}）", len(snapshot), project or "-")
        return notes, snapshot
    except Exception as e:
        logger.warning("记忆检索故障，降级为无记忆注入：{}", e)
        return None, []


def _gather_rules(app, project: str | None) -> tuple[str | None, list[dict]]:
    """规则注入（需求三十九）：已确认生效的团队/项目规则，独立预算，故障降级不阻塞。"""
    try:
        notes, snapshot = app.state.rules.render(
            project=project, budget_chars=get_settings().rules_budget_chars
        )
        if snapshot:
            logger.info("规则注入：{} 条（项目={}）", len(snapshot), project or "-")
        return notes, snapshot
    except Exception as e:
        logger.warning("规则检索故障，降级为无规则注入：{}", e)
        return None, []


async def _reuse_hints(app, requirement: str, space: str | None) -> list[dict]:
    """历史用例复用提示（需求二十九）：向量检索测试用例库，高相似即提示复用。"""
    try:
        service = _knowledge_service(app)
        spaces = _knowledge_spaces(app, space)
        scope = spaces if isinstance(spaces, list) else [spaces]
        if not any(service.store.list_docs(s, "test_cases") for s in scope):
            return []
        hits = await service.search(
            _knowledge_query(requirement), top_k=5, category="test_cases", space=spaces, mode="vector"
        )
        threshold = get_settings().reuse_hint_score
        return [
            {"source": h.source, "text": h.text, "score": round(h.score, 3), "space": h.space,
             "from_project": h.space if (space and h.space != space and h.space not in ("public", "default")) else None,
             "hint": "发现历史正式用例与当前需求高度相关，可复用/作为参考/忽略"}
            for h in hits if h.score >= threshold
        ][:3]
    except Exception as e:
        logger.warning("复用提示检索故障，跳过：{}", e)
        return []


async def _run_point_quality_checks(app, task_id: str, requirement: str, model: str | None) -> None:
    """拆解后的质量闭环（需求六十一：测试点生成 → 独立覆盖检查 → 重复检查）。

    独立查漏 Agent 产出覆盖矩阵与新增建议（只新增）；重复检查产出疑似重复对交人工处置。
    任何一步故障均降级跳过，不阻塞拆解确认主链路。
    """
    from app.agents.quality import run_dup_judge, run_gap_check
    from app.tasks.points import add_points, duplicate_candidates

    store = app.state.tasks
    record = store.get(task_id)
    modules = (record.analysis or {}).get("test_points", [])
    try:
        gap = await run_gap_check(app.state.llm, requirement, modules, model)
        record.coverage = gap["coverage"]
        record.coverage_notes = gap.get("coverage_notes") or {}
        added = add_points(
            modules,
            [{"module": a.get("module", ""), "point": a.get("point", ""),
              "dimension": a.get("dimension", ""), "ref": a.get("ref", "")} for a in gap["additions"]],
            source="gap", seq_floor=tp_seq_of(record.analysis),
        )
        bump_tp_seq(record.analysis)
        if added:
            logger.info("独立查漏新增 {} 条待审核测试点", len(added))
    except Exception as e:
        logger.warning("独立查漏故障，跳过（不阻塞主链路）：{}", e)
    from app.agents.context import current_density

    if get_settings().point_combine and current_density() != "lean":   # 模块级组合延伸：单条规则叠在一起的交叉场景，每模块一次调用；精简档不自动跑（测试点页仍可手动点）
        from app.agents.quality import run_point_combine

        try:
            cb = await run_point_combine(app.state.llm, requirement, modules, model)
            added = add_points(modules, cb["additions"], source="combined", seq_floor=tp_seq_of(record.analysis))
            bump_tp_seq(record.analysis)
            record.point_combine = {"modules": cb["modules"], "added": len(added), "skipped": len(cb["skipped"]), "failed": cb["failed"],
                                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if added:
                logger.info("模块级组合延伸新增 {} 条待审核测试点", len(added))
        except Exception as e:
            logger.warning("模块级组合延伸故障，跳过（不阻塞主链路）：{}", e)
    try:
        pairs = duplicate_candidates(modules)
        judged = await run_dup_judge(app.state.llm, requirement, pairs, model) if pairs else []
        record.dup_report = {"points": judged, "resolved": []}
    except Exception as e:
        logger.warning("重复检查故障，跳过（不阻塞主链路）：{}", e)
    if get_settings().point_review:   # 独立评审：挑硬伤标到条目上，人先看带标记的
        from app.agents.quality import run_point_review
        from app.tasks.points import apply_ai_review

        try:
            rv = await run_point_review(app.state.llm, requirement, modules, model)
            n = apply_ai_review(modules, rv["issues"])
            record.point_review = {"issues": len(rv["issues"]), "reviewed": rv["reviewed"], "batches": rv["batches"],
                                   "failed": rv["failed"], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            logger.info("测试点独立评审：{} 条标上意见", n)
        except Exception as e:
            logger.warning("测试点独立评审故障，跳过（不阻塞主链路）：{}", e)
    from app.terminals import fill_point_terminals, share_client_points

    fill_point_terminals(record.analysis)   # 查漏 / 组合新增的点按模块归端
    share_client_points(record.analysis)    # 新增的点里 PC / H5 相同的并入通用（幂等，审过的不动）
    store.save(record)


# ---- 长期记忆（F-8-2/3/6）----


class MemoryBody(BaseModel):
    content: str
    scope: str = "user"
    project: str | None = None


class MemoryUpdateBody(BaseModel):
    content: str


@router.get("/api/v1/memories")
async def list_memories(
    request: Request, scope: str | None = None, project: str | None = None
) -> dict:
    """记忆可见（F-8-6）：列出全部记忆；defaults 为使用习惯沉淀的默认模板/模型（F-8-2）。"""
    store = request.app.state.memory
    return {
        "memories": [e.model_dump() for e in store.list(scope, project)],
        "defaults": store.defaults(),
    }


@router.post("/api/v1/memories")
async def create_memory(request: Request, body: MemoryBody) -> dict:
    """手工维护记忆（仅管理员；member 的记忆由使用习惯自动沉淀）。"""
    _require_perm(request, "sys.learning")
    try:
        entry = request.app.state.memory.add(body.content, scope=body.scope, project=body.project)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return entry.model_dump()


@router.put("/api/v1/memories/{memory_id}")
async def update_memory(request: Request, memory_id: str, body: MemoryUpdateBody) -> dict:
    """记忆纠错（F-8-6，仅管理员）：直接改写记忆内容。"""
    _require_perm(request, "sys.learning")
    try:
        entry = request.app.state.memory.update(memory_id, body.content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if entry is None:
        raise HTTPException(status_code=404, detail=f"记忆不存在: {memory_id}")
    return entry.model_dump()


@router.delete("/api/v1/memories/{memory_id}")
async def delete_memory(request: Request, memory_id: str) -> dict:
    _require_perm(request, "sys.learning")
    if not request.app.state.memory.delete(memory_id):
        raise HTTPException(status_code=404, detail=f"记忆不存在: {memory_id}")
    return {"deleted": memory_id}


@router.delete("/api/v1/memories")
async def clear_memories(
    request: Request, scope: str | None = None, project: str | None = None
) -> dict:
    """一键清空（F-8-6，仅管理员），可按维度/项目过滤。"""
    _require_perm(request, "sys.learning")
    return {"cleared": request.app.state.memory.clear(scope, project)}


# ---- 知识库（F-7-1/3/4）----


@router.get("/api/v1/knowledge/categories")
async def list_categories() -> dict:
    """三大知识分类枚举 + 三层枚举，供上传时选择。"""
    from app.knowledge import CATEGORIES
    from app.knowledge.schemas import LEVELS

    return {"categories": CATEGORIES, "levels": LEVELS}


def _knowledge_scope(request: Request, level: str, project: str, module: str) -> tuple[str, str, str]:
    """入库/删除的层级校验：公共层仅系统管理员；项目/模块层需项目 knowledge.manage。返回 (space, level, module)。"""
    from app.knowledge.schemas import LEVELS, PUBLIC_SPACE

    if level not in LEVELS:
        raise HTTPException(status_code=400, detail=f"未知知识层级: {level}（可用 {'/'.join(LEVELS)}）")
    if level == "public":
        _require_perm(request, "sys.knowledge")
        return PUBLIC_SPACE, "public", ""
    project = (project or "").strip()
    if not project:
        raise HTTPException(status_code=400, detail="项目/模块层知识必须指定项目")
    _require_project(request, project, "knowledge.manage")
    if request.app.state.projects.get(project) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project}")
    module = (module or "").strip()
    if level == "module" and not module:
        raise HTTPException(status_code=400, detail="模块层知识必须指定模块")
    return project, level, module if level == "module" else ""


def _knowledge_visible(request: Request, doc) -> bool:
    from app.knowledge.schemas import DEFAULT_SPACE, PUBLIC_SPACE

    if doc.level == "public" or doc.space in (PUBLIC_SPACE, DEFAULT_SPACE):
        return True
    return _record_visible(request, doc.space)


@router.post("/api/v1/knowledge/docs")
async def ingest_knowledge(
    request: Request,
    category: str = Form(...),
    level: str = Form(default="project"),
    project: str = Form(default=""),
    module: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
    text: str = Form(default=""),
    source: str = Form(default="text"),
) -> dict:
    """知识文档入库（16 章三层）：公共 / 项目 / 模块；解析 → 切片 → 向量化 → 入库。"""
    import openai as _openai

    from app.knowledge import InvalidCategoryError

    settings = get_settings()
    space, level, module = _knowledge_scope(request, level, project, module)
    meta = {"level": level, "module": module, "created_by": _operator(request)}
    service = _knowledge_service(request.app)
    save_dir = request.app.state.tasks.output_dir / "_knowledge_uploads"
    docs = []
    try:
        for upload in files:
            saved = await _read_upload(upload, save_dir, settings.max_upload_size_mb * 1024 * 1024)
            docs.append(await service.ingest_file(saved, category=category, space=space, **meta))
        if text.strip():
            docs.append(await service.ingest_text(text, source=source, category=category, space=space, **meta))
    except (InvalidCategoryError, UnsupportedFormatError, ScannedPDFError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, _openai.APIConnectionError, _openai.APIStatusError) as e:
        raise HTTPException(status_code=502, detail=f"Embedding 服务调用失败: {e}")
    if not docs:
        raise HTTPException(status_code=400, detail="请上传知识文件或提供文本内容")
    return {"ingested": [d.model_dump() for d in docs]}


@router.post("/api/v1/knowledge/cases")
async def ingest_history_cases(
    request: Request,
    files: list[UploadFile] = File(...),
    level: str = Form(default="project"),
    project: str = Form(default=""),
    module: str = Form(default=""),
) -> dict:
    """历史用例入库（F-7-2）：Excel/CSV/XMind 存量用例导入测试用例库（按三层归属）。"""
    import openai as _openai

    from app.knowledge.importers import CaseImportError

    settings = get_settings()
    space, level, module = _knowledge_scope(request, level, project, module)
    meta = {"level": level, "module": module, "created_by": _operator(request)}
    service = _knowledge_service(request.app)
    save_dir = request.app.state.tasks.output_dir / "_knowledge_uploads"
    docs = []
    try:
        for upload in files:
            saved = await _read_upload(upload, save_dir, settings.max_upload_size_mb * 1024 * 1024)
            docs.append(await service.ingest_cases(saved, space=space, **meta))
    except CaseImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, _openai.APIConnectionError, _openai.APIStatusError) as e:
        raise HTTPException(status_code=502, detail=f"Embedding 服务调用失败: {e}")
    return {"ingested": [d.model_dump() for d in docs]}


@router.post("/api/v1/knowledge/bugs")
async def ingest_history_bugs(
    request: Request,
    files: list[UploadFile] = File(...),
    level: str = Form(default="project"),
    project: str = Form(default=""),
    module: str = Form(default=""),
) -> dict:
    """历史缺陷入库：禅道 / Jira / TAPD 导出的缺陷表（xlsx / csv / 禅道 xls）导入历史缺陷库，拆解与查漏阶段注入。"""
    import openai as _openai

    from app.knowledge.importers import CaseImportError

    settings = get_settings()
    space, level, module = _knowledge_scope(request, level, project, module)
    meta = {"level": level, "module": module, "created_by": _operator(request)}
    service = _knowledge_service(request.app)
    save_dir = request.app.state.tasks.output_dir / "_knowledge_uploads"
    docs = []
    try:
        for upload in files:
            saved = await _read_upload(upload, save_dir, settings.max_upload_size_mb * 1024 * 1024)
            docs.append(await service.ingest_bugs(saved, space=space, **meta))
    except CaseImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, _openai.APIConnectionError, _openai.APIStatusError) as e:
        raise HTTPException(status_code=502, detail=f"Embedding 服务调用失败: {e}")
    return {"ingested": [d.model_dump() for d in docs]}


@router.get("/api/v1/knowledge/docs")
async def list_knowledge_docs(
    request: Request, space: str | None = None, category: str | None = None, level: str | None = None,
) -> dict:
    """知识台账：公共层人人可见；项目/模块层只对项目成员可见。"""
    from app.knowledge.schemas import LEVELS

    service = _knowledge_service(request.app)
    docs = [d for d in service.store.list_docs(space, category, level) if _knowledge_visible(request, d)]
    from app.knowledge.schemas import ORIGINS

    return {"documents": [{**d.model_dump(), "level_label": LEVELS.get(d.level, d.level),
                           "origin_label": ORIGINS.get(d.origin, d.origin)} for d in docs],
            "levels": LEVELS, "origins": ORIGINS}


@router.get("/api/v1/knowledge/docs/{doc_id}")
async def get_knowledge_doc(request: Request, doc_id: str) -> dict:
    """知识文档详情：台账元数据 + 全部切片原文（按切片顺序），看清楚入库的到底是什么、怎么切的。"""
    from app.knowledge.schemas import CATEGORIES, LEVELS, ORIGINS

    service = _knowledge_service(request.app)
    doc = service.store.get_doc(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"知识文档不存在: {doc_id}")
    if not _knowledge_visible(request, doc):
        raise HTTPException(status_code=403, detail="无权查看该项目的知识")
    chunks = service.store.doc_chunks(doc_id)
    return {**doc.model_dump(), "level_label": LEVELS.get(doc.level, doc.level),
            "category_label": CATEGORIES.get(doc.category, doc.category),
            "origin_label": ORIGINS.get(doc.origin, doc.origin),
            "chunks": [{"chunk_index": h.chunk_index, "text": h.text, "chars": len(h.text)} for h in chunks],
            "total_chars": sum(len(h.text) for h in chunks)}


@router.delete("/api/v1/knowledge/docs/{doc_id}")
async def delete_knowledge_doc(request: Request, doc_id: str) -> dict:
    service = _knowledge_service(request.app)
    doc = service.store.get_doc(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"知识文档不存在: {doc_id}")
    if doc.level == "public" or doc.space in ("public", "default"):
        _require_perm(request, "sys.knowledge")
    else:
        _require_project(request, doc.space, "knowledge.manage")
        _require_delete(request)
    service.store.delete_doc(doc_id)
    service.invalidate_cache()
    return {"deleted": doc_id}


class KnowledgeSearchBody(BaseModel):
    query: str
    top_k: int = 5
    category: str | None = None
    space: str | None = None


@router.post("/api/v1/knowledge/search")
async def search_knowledge(request: Request, body: KnowledgeSearchBody) -> dict:
    """语义检索：按分类/知识空间过滤，返回相似度排序的切片。"""
    import openai as _openai

    from app.knowledge import InvalidCategoryError

    from app.knowledge.schemas import PUBLIC_SPACE

    service = _knowledge_service(request.app)
    space = (body.space or "").strip() or None
    if space and space not in (PUBLIC_SPACE, "default"):
        _require_project(request, space, "knowledge.view")
    elif space is None and not _is_admin(request):
        space = PUBLIC_SPACE  # 非管理员无项目上下文时只检索公共层
    try:
        hits = await service.search(
            body.query, top_k=body.top_k, category=body.category, space=space
        )
    except InvalidCategoryError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, _openai.APIConnectionError, _openai.APIStatusError) as e:
        raise HTTPException(status_code=502, detail=f"Embedding 服务调用失败: {e}")
    return {"hits": [h.model_dump() for h in hits]}


@router.post("/api/v1/tasks")
async def create_task(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    text: str = Form(default=""),
    model: str | None = Form(default=None),
    reviewer_model: str | None = Form(default=None),
    template_id: str | None = Form(default=None),
    confirm_points: bool = Form(default=False),
    knowledge_space: str | None = Form(default=None),
    project: str | None = Form(default=None),
    async_mode: bool = Form(default=False),
    density: str | None = Form(default=None),
) -> dict:
    settings = get_settings()
    store = request.app.state.tasks
    density = _density_param(density)   # 颗粒度：lean 精简 / standard 标准 / detailed 详尽，没传取配置默认
    template = request.app.state.templates.get(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    # 0. 先校验项目权限，再落盘解析（避免无权限用户消耗 Vision token 与磁盘）
    project = (project or "").strip() or None
    if project is None and not _is_admin(request):
        raise HTTPException(status_code=400, detail="请选择任务所属项目")
    if project and _is_admin(request):  # 管理员直传的新项目名自动注册
        request.app.state.projects.ensure([project], created_by=_operator(request))
    _require_project(request, project, "point.ai")
    task_id, task_dir = store.new_task_dir()
    max_bytes = settings.max_upload_size_mb * 1024 * 1024

    # 1. 上传落盘（请求内，快）；解析（PDF 提取 / 图片 Vision 理解，可能数分钟）后台模式下入库后再做
    try:
        saved = await _save_uploads(files, text, task_dir, max_bytes)
    except HTTPException:
        import shutil
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    sources = [name for _, name in saved] + (["text"] if text.strip() else [])
    # 使用习惯沉淀（F-8-2）：直接生成与拆解确认两条路径统一在此记录模板/模型使用
    request.app.state.memory.record_usage("template", template.template_id)
    if model:
        request.app.state.memory.record_usage("model", model)
    logger.info(
        "任务 {} 创建：来源={}（项目={} 模板={} 确认拆解={} 异步={}）",
        task_id, sources, project or "-", template.template_id, confirm_points, async_mode,
    )
    launch_args = (template, model, reviewer_model, knowledge_space, project, confirm_points)

    if async_mode:
        # 任务立即入库（进度 parsing），列表 / 详情随时可见；解析失败也留痕为失败任务而不是"消失"
        creator = _operator(request)
        context = {"requirement": "", "confirm_points": confirm_points, "model": model, "reviewer_model": reviewer_model,
                   "template_id": template.template_id, "knowledge_space": knowledge_space, "project": project,
                   "density": density}
        record = _queued_record(store, task_id, sources, context, creator)
        record.progress = "parsing"
        store.save(record)

        async def _parse_then_launch() -> None:
            store.set_progress(task_id, progress="parsing")
            try:
                docs = await _parse_saved(saved, text, request.app.state.llm)
            except HTTPException as e:
                _mark_failed(store, task_id, Exception(e.detail), sources, context, creator)
                return
            requirement = _merge_docs(docs)
            logger.info("任务 {} 解析完成：{} 个来源共 {} 字，进入拆解 / 生成", task_id, len(docs), len(requirement))
            try:
                await _launch_task(request, task_id, task_dir, sources, requirement, *launch_args, async_mode=False,
                                   extra_context={"density": density})
            except HTTPException as e:  # 同步路径已把任务标为失败，这里只吞掉响应异常
                logger.warning("任务 {} 后台执行失败：{}", task_id, e.detail)

        store.submit(task_id, _parse_then_launch)
        return {"task_id": task_id, "status": "queued", "poll_url": f"/api/v1/tasks/{task_id}"}

    docs = await _parse_saved(saved, text, request.app.state.llm)
    requirement = _merge_docs(docs)
    return await _launch_task(
        request, task_id, task_dir, sources, requirement, *launch_args, async_mode=False,
        extra_context={"density": density},
    )


async def _launch_task(
    request: Request, task_id: str, task_dir: Path, sources: list[str], requirement: str,
    template, model: str | None, reviewer_model: str | None, knowledge_space: str | None,
    project: str | None, confirm_points: bool, async_mode: bool,
    extra_context: dict | None = None, resume: bool = False,
) -> dict:
    """任务启动（拆解确认 / 直接生成，同步或后台）；需求中心发起测试设计复用此函数。

    resume=True 为断点续跑：沿用记录里的检查点（已拆解 / 已生成模块），只补缺失部分。
    """
    settings = get_settings()
    store = request.app.state.tasks
    if not resume:
        _rec0 = store.get(task_id)
        if _rec0 is not None and _rec0.checkpoint:
            _rec0.checkpoint = None
            store.save(_rec0)
    _ai_ctx(request, project=project, requirement_id=(extra_context or {}).get("requirement_id"))
    from app.llm.calllog import set_ai_context
    set_ai_context(task_id=task_id)
    from app.agents.context import normalize_density, set_density

    # 颗粒度：新任务没指定取配置默认；续跑沿用任务当初的档（没记录的老任务按详尽，与它已生成的部分一致）
    density = normalize_density((extra_context or {}).get("density"), None if resume else _density_param(None))
    extra_context = {**(extra_context or {}), "density": density}
    set_density(density)
    knowledge_space = (knowledge_space or "").strip() or project  # 16 章：检索范围 = 本项目 + 公共层
    if knowledge_space != project and knowledge_space not in ("public", "default"):
        _require_project(request, knowledge_space, "knowledge.view")  # 禁止借他项目知识空间检索
    task_context = {
        "requirement": requirement,
        "confirm_points": confirm_points,
        "model": model,
        "reviewer_model": reviewer_model,
        "template_id": template.template_id,
        "knowledge_space": knowledge_space,
        "project": project,
        **(extra_context or {}),
    }
    if not resume and not task_context.get("requirement_id"):
        # 知识沉淀：需求原文进项目需求文档库（需求中心发起的任务由需求实体沉淀，避免重复）
        _acc = _accumulator(request.app)
        _mod = _acc.module_path(task_context.get("module_id"))
        _by = _operator(request)
        _acc.schedule(f"requirement:{task_id}", lambda: _acc.ingest_text(
            project, _mod, f"任务 {task_id} · 需求原文", requirement, "requirement_docs", "task", task_id, _by))

    # 1.5 拆解确认流程（F-3-3）：只做需求分析，等待用户确认测试点。
    # 支持后台执行：任务先落库（queued），拆解与查漏/查重在后台跑，列表随时可见可管理。
    if confirm_points:
        async def _analyze() -> dict:
            # 拆解阶段注入历史用例做覆盖度查漏（知识管家 F-7-6，检索时机约束）
            knowledge, snapshot = await _gather_knowledge(
                request.app, requirement, ("analysis",), knowledge_space
            )
            store.set_progress(task_id, progress="analyzing")
            section_terms = dict(task_context.get("terminals") or {})   # 整理稿章节 → 端（需求提取时判定；上传路径为空）
            _rec = store.get(task_id)
            if _rec is None:   # 同步路径预建记录：分片检查点有处可存，失败留痕也有主
                _rec = TaskRecord(task_id=task_id, status="running", sources=sources,
                                  context=task_context, created_by=_operator(request))
                store.save(_rec)
            elif not (_rec.context or {}).get("requirement"):
                # 上传后台路径：排队记录的上下文里需求还是空的，这里补上，拆解失败后才能「继续完成」
                _rec.context = {**(_rec.context or {}), **task_context}
                store.save(_rec)
            analysis = await run_analysis(
                requirement,
                llm=request.app.state.llm,
                model=model,
                knowledge_cases=knowledge["cases"],
                section_terminals=section_terms or None,
                # 断点续跑：已跑完的端到端场景 / 分片直接复用，只重跑失败的片
                checkpoint=((_rec.checkpoint or {}).get("analysis_run") if (resume and _rec is not None) else None) or None,
                on_checkpoint=lambda part: _save_analysis_checkpoint(store, task_id, part),
            )
            from app.tasks.points import assign_entities
            from app.terminals import fill_point_terminals

            analysis_data = analysis.model_dump()
            # 测试点实体化：tp_id + 审核状态机（通过/驳回/锁定），支撑逐条与批量审核
            prior = store.get(task_id)
            analysis_data["test_points"] = assign_entities(
                analysis_data["test_points"], seq_floor=tp_seq_of(prior.analysis if prior else None)
            )
            bump_tp_seq(analysis_data)
            # 测试点归端：模块名按整理稿章节对回端（H5 / 游戏后台管理 / 商户后台），对不上按关键词；端到端场景点固定「端到端」
            analysis_data["terminal_rules"] = {"sections": section_terms, "titles": list(task_context.get("requirement_titles") or [])}
            fill_point_terminals(analysis_data)
            # PC 与 H5 大体相同：相同的测试点只留一份归「PC/H5 通用」，各端特有的留在各自的端（之后按端各自审核、生成、导出）
            from app.terminals import share_client_points

            shared = share_client_points(analysis_data)
            if shared and (shared["merged"] or shared["pc_only"] or shared["h5_only"]):
                logger.info("任务 {} PC / H5 通用拆分：两端相同合并 {} 条，PC 特有 {} 条，H5 特有 {} 条",
                            task_id, shared["merged"], shared["pc_only"], shared["h5_only"])
            record = prior or TaskRecord(task_id=task_id)
            record.created_by = record.created_by or _operator(request)
            record.status = "awaiting_confirmation"
            record.progress = "quality_check"  # 拆解已可审核，查漏/查重继续后台补充
            record.error = None
            record.checkpoint = None   # 拆解已成功：分片检查点用完即清
            record.sources = sources
            record.analysis = analysis_data
            record.knowledge = snapshot
            record.reuse_hints = await _reuse_hints(request.app, requirement, knowledge_space)
            record.context = task_context
            store.save(record)
            # 拆解后自动执行：独立覆盖检查 + 重复检查（需求六十一闭环；故障降级不阻塞）
            await _run_point_quality_checks(request.app, task_id, requirement, model)
            store.set_progress(task_id, progress=None)
            record = store.get(task_id)
            from app.llm.calllog import prompt_versions_for_task
            record.prompt_versions = prompt_versions_for_task(task_id)
            store.save(record)
            # 版本历史（完整需求 10 章）：拆解产出即记 AI 原始版本（查漏新增的点一并入册）
            from app.versions import ensure_versions, point_entities
            ensure_versions(task_id, "point",
                            point_entities((record.analysis or {}).get("test_points", [])),
                            by=record.created_by)
            _maybe_auto_profile(request.app, project, record.created_by)
            return {
                "task_id": task_id,
                "status": record.status,
                "test_points": (record.analysis or {}).get("test_points", []),
                "blind_spots": analysis.blind_spots,
                "coverage": record.coverage,
                "dup_report": record.dup_report,
                "reuse_hints": record.reuse_hints,
                "confirm_url": f"/api/v1/tasks/{task_id}/confirm",
            }

        if async_mode:
            store.save(_queued_record(store, task_id, sources, task_context, _operator(request)))
            store.submit(task_id, _analyze)
            return {"task_id": task_id, "status": "queued", "poll_url": f"/api/v1/tasks/{task_id}"}
        try:
            return await _analyze()
        except UnknownModelError as e:
            _mark_failed(store, task_id, e, sources, task_context, _operator(request))
            raise HTTPException(status_code=400, detail=str(e))
        except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
            _mark_failed(store, task_id, e, sources, task_context, _operator(request))
            raise HTTPException(status_code=502, detail=str(e))
        except Exception as e:  # 任何未预期异常：不能让任务"消失"或卡在中间态
            _mark_failed(store, task_id, e, sources, task_context, _operator(request))
            raise

    # 2. 编排生成（超长需求自动分片并行，F-2-6）；知识管家按时机注入（F-7-6）

    creator = _operator(request)

    async def _generate() -> dict:
        if store.get(task_id) is None:  # 同步路径预建记录：归属与失败留痕都有主
            store.save(TaskRecord(task_id=task_id, status="running", sources=sources,
                                  context=task_context, created_by=creator))
        knowledge, snapshot = await _gather_knowledge(
            request.app, requirement, ("analysis", "generation"), knowledge_space
        )
        # 记忆检索注入（F-8-7）：独立预算，不占知识库配额
        memory_notes, memory_snapshot = _gather_memories(request.app, requirement, project)
        # 规则注入（需求三十九）：已确认生效的团队/项目规则
        rule_notes, rule_snapshot = _gather_rules(request.app, project)
        store.set_progress(task_id, progress="analyzing")
        _rec = store.get(task_id)
        checkpoint = (_rec.checkpoint if (resume and _rec is not None) else None) or None
        result = await run_generation(
            requirement,
            llm=request.app.state.llm,
            model=model,
            reviewer_model=reviewer_model,
            template=template,
            knowledge_refs=knowledge["refs"],
            knowledge_cases=knowledge["cases"],
            memory_notes=memory_notes,
            rule_notes=rule_notes,
            on_analyzed=lambda: store.set_progress(task_id, progress="generating_reviewing"),
            checkpoint=checkpoint,
            on_analysis=lambda a: _save_checkpoint(store, task_id, analysis=a),
            on_module_done=lambda m, r: _save_checkpoint(store, task_id, module=(m, r)),
        )
        store.set_progress(task_id, progress="exporting")
        response = _finalize_task(
            store, task_id, task_dir, sources, result, template,
            knowledge=snapshot, context=task_context, memories=memory_snapshot,
            rules=rule_snapshot,
        )
        _maybe_auto_profile(request.app, project, creator)
        return response

    # 异步模式（F-6-1/2）：立即返回 task_id，后台执行，GET /tasks/{id} 轮询进度
    if async_mode:
        store.save(_queued_record(store, task_id, sources, task_context, creator))
        store.submit(task_id, _generate)
        return {"task_id": task_id, "status": "queued", "poll_url": f"/api/v1/tasks/{task_id}"}

    try:
        return await _generate()
    except UnknownModelError as e:
        _mark_failed(store, task_id, e, sources, task_context, creator)
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        _mark_failed(store, task_id, e, sources, task_context, creator)
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:  # 未预期异常：标记失败而不是永远 running
        _mark_failed(store, task_id, e, sources, task_context, creator)
        raise


def _save_checkpoint(store, task_id: str, analysis: dict | None = None, module: tuple | None = None) -> None:
    """生成过程中的检查点落盘：拆解结果 / 单个模块的生成结果；失败后据此断点续跑。"""
    record = store.get(task_id)
    if record is None:
        return
    ck = dict(record.checkpoint or {})
    if analysis is not None:
        if analysis.get("chunk_no"):   # 分片直接生成：每片的拆解结果分开存
            chunks = dict(ck.get("chunks") or {})
            chunks[str(analysis["chunk_no"])] = {k: v for k, v in analysis.items() if k != "chunk_no"}
            ck["chunks"] = chunks
        else:
            ck["analysis"] = analysis
    if module is not None:
        name, result = module
        mods = dict(ck.get("modules") or {})
        mods[name] = result.model_dump() if hasattr(result, "model_dump") else result
        ck["modules"] = mods
    ck["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.checkpoint = ck
    store.save(record)


def _save_analysis_checkpoint(store, task_id: str, part: dict) -> None:
    """拆解确认流程的检查点落盘：端到端场景 / 单个分片的拆解结果，存在 checkpoint["analysis_run"]；
    某一片失败后「继续完成」只重跑失败的片（原来一片失败整个任务作废，其余分片几十万 token 白跑）。"""
    record = store.get(task_id)
    if record is None:
        return
    ck = dict(record.checkpoint or {})
    run = dict(ck.get("analysis_run") or {})
    if part.get("e2e"):
        run["e2e"] = part["e2e"]
    if part.get("chunk"):
        c = part["chunk"]
        chunks = dict(run.get("chunks") or {})
        chunks[str(c["no"])] = {"sig": c["sig"], "analysis": c["analysis"]}
        run["chunks"] = chunks
    ck["analysis_run"] = run
    ck["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.checkpoint = ck
    store.save(record)


_QUOTA_HINTS = ("insufficient_quota", "insufficient quota", "billing", "quota", "余额", "欠费", "credit", "hard limit",
                "exceeded your current", "402", "payment required", "balance")


def _error_kind(error: str | None) -> str | None:
    """失败原因分类：quota（欠费 / 配额用尽）、auth（密钥）、model（模型不可用）、cancelled、其他。"""
    if not error:
        return None
    e = error.lower()
    if any(h in e for h in _QUOTA_HINTS):
        return "quota"
    if "取消" in error:
        return "cancelled"
    if "密钥" in error or "api key" in e or "401" in e or "invalid_api_key" in e:
        return "auth"
    if "模型" in error or "全链路失败" in error or "429" in e or "rate limit" in e or "timeout" in e or "timed out" in e:
        return "model"
    return "other"


def _submit_or_fail(store, task_id: str, job, request: Request, record: TaskRecord) -> None:
    """置 running 并投入后台；中间任何一步出错都把任务放回 failed（否则记录停在 running 却没有后台句柄，
    页面「一直执行中」、取消 409、继续 409，只能等重启）。"""
    store.set_progress(task_id, status="running", progress="generating_reviewing")
    try:
        _ai_ctx(request, record)
        store.submit(task_id, job)
    except Exception as e:
        rec = store.get(task_id)
        if rec is not None:
            rec.status, rec.error, rec.progress = "failed", f"投入后台执行失败：{e}"[:1000], None
            store.save(rec)
        logger.exception("任务 {} 投入后台执行失败：{}", task_id, e)
        raise HTTPException(status_code=500, detail=f"投入后台执行失败：{e}")


def _progress_detail(store, record: TaskRecord) -> dict | None:
    """执行中任务的进展摘要（页面据此判断是在跑还是卡住）：是否有后台句柄、检查点里已完成的模块数与最近落盘时间。"""
    if record.status not in ("queued", "running"):
        return None
    ck = record.checkpoint or {}
    return {"job_active": store.job_active(record.task_id),
            "modules_done": len(ck.get("modules") or {}),
            "analysis_done": bool(ck.get("analysis") or ck.get("chunks")),
            "checkpoint_at": ck.get("updated_at")}


def _resume_info(record: TaskRecord) -> dict:
    """断点续跑摘要：失败任务 = 检查点里已完成的模块；完成任务 = 生成失败可补全的模块。"""
    ctx = record.context or {}
    ck = record.checkpoint or {}
    done = sorted((ck.get("modules") or {}).keys())
    failed = list(((record.result or {}).get("failed_modules") or []))
    if record.status == "failed" and (record.result or {}).get("cases") and not done:
        # 已完成任务上的增量生成失败 / 被取消后留在失败（旧记录）：不能整体重跑覆盖现有用例，只把状态恢复回已完成
        return {"resumable": True, "mode": "restore", "kept_modules": [], "analysis_kept": True, "failed_modules": []}
    if record.status == "failed":
        resumable = bool((ctx.get("requirement") or "").strip())
        confirmed = (ctx.get("resume_stage") == "confirmed" or bool(ctx.get("confirm_points"))) \
            and bool((record.analysis or {}).get("test_points"))
        run = ck.get("analysis_run") or {}   # 拆解确认流程：已跑完的分片 / 端到端场景
        kept_chunks = len(run.get("chunks") or {})
        return {"resumable": resumable,
                "mode": "resume" if (done or ck.get("analysis") or confirmed or kept_chunks or run.get("e2e")) else "retry",
                "kept_modules": done, "analysis_kept": bool(ck.get("analysis") or confirmed),
                "kept_chunks": kept_chunks, "failed_modules": []}
    if record.status == "completed" and failed:
        return {"resumable": True, "mode": "fill", "kept_modules": [], "analysis_kept": True, "failed_modules": failed}
    return {"resumable": False, "mode": None, "kept_modules": [], "analysis_kept": False, "failed_modules": []}


def _queued_record(store, task_id: str, sources: list[str], context: dict, creator: str) -> TaskRecord:
    """排队记录：重试时复用既有记录（保留创建人/时间/审核留痕），只重置状态与上下文。"""
    record = store.get(task_id) or TaskRecord(task_id=task_id, created_by=creator)
    record.status, record.progress, record.error = "queued", None, None
    record.sources, record.context = sources, context
    record.created_by = record.created_by or creator
    return record


def _mark_failed(store, task_id: str, error: Exception, sources: list[str], context: dict, creator: str) -> None:
    record = store.get(task_id) or TaskRecord(task_id=task_id, sources=sources, created_by=creator)
    record.status, record.error, record.progress = "failed", str(error)[:1000], None
    if not ((record.context or {}).get("requirement") or "").strip():
        # 上传后台路径的排队记录上下文里需求是空的（解析前就入库）：失败时补全，否则「继续完成」409
        record.context = {**(record.context or {}), **context}
    store.save(record)


def _finalize_task(
    store, task_id: str, task_dir: Path, sources: list[str], result, template,
    knowledge: list[dict] | None = None, context: dict | None = None,
    memories: list[dict] | None = None, rules: list[dict] | None = None,
) -> dict:
    """导出多格式产物（F-5-1/2/3/4）并落库，返回任务响应。

    复用既有记录（异步任务/修订任务），保留 created_at 与修订历史等留痕。
    用例分配稳定 uid（审核状态跟随 uid，不受编号重排影响）并初始化审核状态机。
    """
    from app.tasks.points import new_uid

    for case in result.cases:
        if not case.uid:
            case.uid = new_uid()

    # 导出按需生成（下载时在线程里导出）：每次审核动作不再重做三种格式的全量导出
    files_map: dict[str, str] = {}
    if result.cases:
        files_map = {"xlsx": str(task_dir / "测试用例.xlsx"), "csv": str(task_dir / "测试用例.csv"),
                     "xmind": str(task_dir / "测试用例.xmind")}
    logger.info("任务 {} 结果落库：{} 条用例，导出格式={}（按需生成）", task_id, len(result.cases), list(files_map))
    record = store.get(task_id) or TaskRecord(task_id=task_id)
    # AI 修订/需求变更等改了内容的用例：追加 ai_fix 版本，保证计划快照引用与内容一致（需求 12/10 章）
    from app.versions import latest_version_no as _lv
    from app.versions import record_version as _rv
    previous = {str(c.get("uid")): c for c in ((record.result or {}).get("cases") or []) if c.get("uid")}
    for case in result.cases:
        old = previous.get(case.uid)
        if old is None:
            continue
        old_content = {k: v for k, v in old.items() if k not in ("uid", "version", "case_id")}
        new_content = {k: v for k, v in case.model_dump().items() if k not in ("uid", "version", "case_id")}
        if old_content != new_content:
            if case.version <= int(old.get("version", 1) or 1):
                case.version = int(old.get("version", 1) or 1) + 1
            # 人工修改/恢复等路径已自行记版本（版本表已达当前号）；AI 修订/需求变更路径这里补记
            if _lv(task_id, "case", case.uid) < case.version:
                _rv(task_id, "case", case.uid, "ai_fix", case.model_dump(), by=record.created_by, reason="AI 修订/需求变更更新")
    record.status = "completed"
    record.progress = None
    record.error = None
    record.checkpoint = None  # 断点续跑检查点只在失败期间保留
    record.sources = sources
    record.result = result.model_dump()
    record.files = files_map
    record.files_dirty = True
    # 用例审核状态机：新 uid 初始化为 pending；已不存在的 uid 清理
    uids = {c.uid for c in result.cases}
    record.case_reviews = {
        uid: state for uid, state in record.case_reviews.items() if uid in uids
    }
    for uid in uids:
        record.case_reviews.setdefault(
            uid, {"status": "pending", "comment": "", "reject_count": 0, "locked": False}
        )
    record.quality = _quality_report(record, result)
    if knowledge is not None:
        record.knowledge = knowledge
    if context is not None:
        record.context = context
    if memories is not None:
        record.memories = memories
    if rules is not None:
        record.rules = rules
    from app.llm.calllog import prompt_versions_for_task
    record.prompt_versions = {**record.prompt_versions, **prompt_versions_for_task(task_id)}
    store.save(record)
    # 版本历史（完整需求 10 章）：为尚无版本的用例补记首版（生成产出 / 存量任务打底）
    from app.versions import case_entities, ensure_versions
    ensure_versions(task_id, "case", case_entities(record.result["cases"]), by=record.created_by)
    return {
        "task_id": task_id,
        "status": record.status,
        "case_count": len(result.cases),
        "passed": result.passed,
        "review_rounds": result.review_rounds,
        "chunks": result.chunks,
        "unresolved": result.unresolved,
        "blind_spots": result.blind_spots,
        "quality": record.quality,
        "downloads": {fmt: f"/api/v1/tasks/{task_id}/files/{fmt}" for fmt in files_map},
    }


def _quality_report(record: TaskRecord, result) -> dict:
    """AI 自检评分（需求五十八）：由确定性信号汇总，仅作参考，不作为自动通过依据。"""
    from app.tasks.blind_spots import open_blind_spots
    from app.tasks.points import case_duplicate_candidates

    coverage = record.coverage or {}
    applicable = [d for d, s in coverage.items() if s in ("已覆盖", "未覆盖", "待确认")]
    covered = [d for d in applicable if coverage[d] == "已覆盖"]
    coverage_score = round(len(covered) / len(applicable) * 100) if applicable else None

    import hashlib as _hl
    # 查重缓存按「uid + 内容」签名（不带编号：删除会重排编号，带编号的签名每删一条都失效、上千条用例每次评审都重算 O(n²) 还卡住事件循环）
    case_sigs = {c.uid: _hl.sha1(f"{c.title}#{c.precondition}#{c.steps}".encode()).hexdigest()[:16] for c in result.cases}
    sig = _hl.sha1("|".join(f"{u}#{h}" for u, h in sorted(case_sigs.items())).encode()).hexdigest()
    prev_q = record.quality or {}
    cache = record.quality_cache or {}
    prev_sigs, prev_pairs = cache.get("case_sigs") or {}, cache.get("dup_pairs")
    if prev_q.get("_sig") == sig and "疑似重复用例对" in prev_q:
        dup_pairs = prev_pairs if prev_pairs is not None else (prev_q.get("_dup_pairs") or prev_q["疑似重复用例对"])  # 用例未变化：复用上次结果
    elif prev_pairs is not None and all(prev_sigs.get(u) == h for u, h in case_sigs.items()):
        # 只删没改（现有用例的内容签名都在上次里）：从上次结果里去掉涉及已删用例的对即可，不重算
        dup_pairs = [p for p in prev_pairs if p.get("a_uid") in case_sigs and p.get("b_uid") in case_sigs]
    else:
        dup_pairs = case_duplicate_candidates([c.model_dump() for c in result.cases])
    # 删除后过滤用的全量候选（上限 2000 对，超过的不缓存、下次改动重算）与各用例内容签名；单独字段，不进接口
    record.quality_cache = {"dup_pairs": dup_pairs if len(dup_pairs) <= 2000 else None, "case_sigs": case_sigs}
    dup_risk = "高" if len(dup_pairs) >= 3 else "中" if dup_pairs else "低"
    return {
        "测试维度覆盖度": coverage_score,
        "重复风险": dup_risk,
        "疑似重复用例对": dup_pairs[:10],
        "待确认问题": len(open_blind_spots(record, list(dict.fromkeys(
            [*((record.analysis or {}).get("blind_spots") or []), *result.blind_spots])))),
        "未解决评审问题": len(result.unresolved),
        "历史用例参考": sum(1 for k in record.knowledge if k.get("category") == "test_cases"),
        "评审轮次": result.review_rounds,
        "note": "评分仅供参考，不作为自动通过依据（需求五十八）",
        "_sig": sig, "_dup_pairs": dup_pairs[:10],
    }


class ConfirmBody(BaseModel):
    test_points: list[dict] | None = None  # 缺省沿用拆解草稿；传入则以用户修改后的为准
    async_mode: bool = False               # True：后台生成并立即返回（页面轮询），可取消、不受代理超时影响
    terminal: str | None = None            # 只为这个端（h5 / game_admin / merchant_admin / e2e / 文档自有的端名称 …）的测试点生成用例：各端审完各自生成、各自评审


@router.post("/api/v1/tasks/{task_id}/confirm")
async def confirm_task(request: Request, task_id: str, body: ConfirmBody | None = None) -> dict:
    """确认（或修改后确认）测试点，继续生成（F-3-3 第二阶段）。多模块按模块并行生成。"""
    from app.terminals import fill_point_terminals, label_of, task_terminal

    store = request.app.state.tasks
    record = _task(request, task_id, "point.review")
    _ai_ctx(request, record)
    async_mode = bool(body and body.async_mode)
    terminal = (body.terminal or "").strip() if body else ""
    if _fill_terminals(request, record):
        store.save(record)
    if terminal and not task_terminal(record.analysis, terminal):   # 端清单里的端，或这个任务里文档自有的端
        raise HTTPException(status_code=400, detail=f"未知的端：{terminal}")
    if record.status == "completed":
        # 分批审核、分批生成：第一批生成后又审核通过了新的测试点 → 只为这些点增量生成，并入现有用例
        pending = _points_pending_generation(record, terminal or None)
        if not pending:
            raise HTTPException(status_code=409, detail=(f"「{label_of(terminal)}」没有新通过、尚未生成用例的测试点" if terminal
                                                        else "没有新通过、尚未生成用例的测试点"))
        store.set_progress(task_id, status="running", progress="generating_reviewing")
        record.checkpoint = None
        record.context = {**(record.context or {}), "resume_stage": "incremental"}  # 失败 / 取消回到已完成，不整体重跑
        store.save(record)
        return await _run_confirmed(request, store, task_id, pending, async_mode, merge_existing=True)
    if record.status != "awaiting_confirmation":
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，无待确认的拆解结果")
    if record.progress == "quality_check":
        raise HTTPException(status_code=409, detail="查漏/查重仍在后台进行，请稍候再确认（避免新增测试点漏生成）")

    from app.tasks.points import confirmable_points, normalize_points

    ctx = record.context or {}
    if body and body.test_points:
        # 用户直接提交修改后的测试点（兼容 JSON 编辑路径）；带 tp_id 的保留，用例 point_ids 与分批生成记录才有依据
        from app.tasks.points import generation_view

        test_points = normalize_points(body.test_points)
        test_points = [
            {"module": e["module"], "points": [generation_view(p) for p in e["points"]]}
            for e in test_points if e.get("points")
        ]
    else:
        # 正式测试点（需求六十一）：有审核记录时只用已通过的；驳回项永不进入生成；按端生成时只取该端
        test_points = confirmable_points((record.analysis or {}).get("test_points", []), terminal or None)
    if not test_points:
        raise HTTPException(status_code=400, detail=(f"「{label_of(terminal)}」没有可生成的测试点（请先通过该端至少一条测试点）" if terminal
                                                    else "测试点为空，无法生成（请先通过至少一条测试点）"))
    # 确认即锁定：状态先置 running（重复点击/重复请求直接 409，避免并行重复生成）
    store.set_progress(task_id, status="running", progress="generating_reviewing")
    record.checkpoint = None  # 全新确认：不沿用旧检查点
    # 确认后的失败（含服务重启）一律从已确认测试点续跑，不重新拆解（否则审核记录会被新拆解覆盖）
    record.context = {**ctx, "resume_stage": "confirmed", **({"confirm_terminal": terminal} if terminal else {})}   # 失败续跑仍只跑这个端
    store.save(record)
    _acc = _accumulator(request.app)
    _by = _operator(request)
    _acc.schedule(f"points:{task_id}", lambda: _acc.ingest_points(record, _by))  # 知识沉淀：确认的测试点
    return await _run_confirmed(request, store, task_id, test_points, async_mode)


async def _run_confirmed(request: Request, store, task_id: str, test_points: list[dict], async_mode: bool,
                         merge_existing: bool = False) -> dict:
    """确认后的生成：同步在请求内完成，或投入后台队列（可取消、不受网关超时影响，页面轮询进度）。"""
    if not async_mode:
        return await _generate_confirmed(request, task_id, test_points, merge_existing=merge_existing)

    async def _job() -> None:
        store.set_progress(task_id, status="running", progress="generating_reviewing")
        try:
            await _generate_confirmed(request, task_id, test_points, merge_existing=merge_existing)
        except HTTPException as e:
            # _generate_confirmed 已按故障类型恢复状态（待确认 / 已完成 / 失败）；后台没有响应体，把原因留在任务上
            rec = store.get(task_id)
            if rec is not None:
                rec.error = str(e.detail)[:1000]
                store.save(rec)
            logger.warning("任务 {} 确认生成失败：{}", task_id, e.detail)
        except Exception as e:
            # 未预期异常：_generate_confirmed 已把状态放回待确认 / 已完成，这里只留原因（不能再被兜底标成失败）
            rec = store.get(task_id)
            if rec is not None:
                rec.error = f"生成失败：{e}"[:1000]
                store.save(rec)
            logger.exception("任务 {} 确认生成出现未预期异常：{}", task_id, e)

    store.submit(task_id, _job)
    return {"task_id": task_id, "status": "queued", "poll_url": f"/api/v1/tasks/{task_id}"}


def _generated_tp_ids(record: TaskRecord) -> set[str]:
    generated = set((record.context or {}).get("generated_tp_ids") or [])
    if not generated:  # 旧任务没有记录：以用例的 point_ids 追溯为准
        for c in (record.result or {}).get("cases") or []:
            generated.update(str(x) for x in (c.get("point_ids") or []))
    return generated


def _points_pending_generation(record: TaskRecord, terminal: str | None = None) -> list[dict]:
    """已通过但尚未生成过用例的测试点（按模块分组），供任务完成后的增量生成；terminal 给了只看该端。"""
    from app.tasks.points import generation_view, iter_points
    from app.terminals import point_terminal

    generated = _generated_tp_ids(record)
    out: dict[str, list[dict]] = {}
    for entry, p in iter_points((record.analysis or {}).get("test_points") or []):
        if p.get("status") == "approved" and p.get("tp_id") and p["tp_id"] not in generated \
                and (not terminal or point_terminal(p) == terminal):
            out.setdefault(entry["module"], []).append(generation_view(p))
    return [{"module": m, "points": pts} for m, pts in out.items()]


async def _generate_confirmed(request: Request, task_id: str, test_points: list[dict], resume: bool = False,
                              merge_existing: bool = False) -> dict:
    """已确认测试点 → 生成（多模块并行）。resume=True 时复用检查点里已生成的模块，只补缺失模块；
    merge_existing=True 为增量生成：只生成传入的测试点，结果并入现有用例（现有用例、审核状态与 uid 不变）。

    模型全链路失败（如欠费）时任务置失败但保留检查点，「继续完成」从断点恢复。
    """
    store = request.app.state.tasks
    record = store.get(task_id)
    ctx = record.context or {}
    template = request.app.state.templates.get(ctx.get("template_id"))
    checkpoint = (record.checkpoint if resume else None) or None

    # 生成前注入需求/规则库；历史用例注入评审 Agent（知识管家 F-7-6）
    knowledge, snapshot = await _gather_knowledge(
        request.app, ctx.get("requirement", ""), ("analysis", "generation"), ctx.get("knowledge_space")
    )
    memory_notes, memory_snapshot = _gather_memories(
        request.app, ctx.get("requirement", ""), ctx.get("project")
    )
    rule_notes, rule_snapshot = _gather_rules(request.app, ctx.get("project"))
    # 故障恢复的落点：首次确认回到待确认（再点确认即可）；增量生成回到已完成（现有用例不动，新通过的点仍待生成）
    fallback = "completed" if merge_existing else "awaiting_confirmation"
    requirement = ctx.get("requirement", "")
    if ctx.get("manual"):   # 人工 / 导入的用例集没有需求文档：测试点来自导入的用例标题，生成与评审都按标题和常识来
        requirement = (f"{requirement}\n\n本用例集没有需求文档。测试点是导入的历史用例标题（脑图等只有标题、没有步骤的格式），"
                       "测试点的「依据」里带了脑图原文的，前置、步骤、预期以原文为准，原文没写到的再依常识补；没带原文的按测试点描述与模块名、"
                       "依常识补全前置条件、操作步骤与预期结果。每个测试点只生成一条用例，标题沿用测试点原文；"
                       "拿不准的具体数值、文案不要编造，写成「按产品设定」。评审时不要因为没有需求原文而判不通过。")
    try:
        result = await run_generation(
            requirement,
            llm=request.app.state.llm,
            model=ctx.get("model"),
            reviewer_model=ctx.get("reviewer_model"),
            template=template,
            test_points=test_points,
            knowledge_refs=knowledge["refs"],
            knowledge_cases=knowledge["cases"],
            memory_notes=memory_notes,
            rule_notes=rule_notes,
            checkpoint=checkpoint,
            on_module_done=lambda m, r: _save_checkpoint(store, task_id, module=(m, r)),
        )
    # 故障恢复的落点：首次确认回到待确认（再点确认即可）；增量生成回到已完成（现有用例不动，新通过的点仍待生成）
    except (MissingAPIKeyError, LLMOutputError) as e:
        # 可重试的故障：恢复待确认 / 已完成状态，用户可再次点击生成
        store.set_progress(task_id, status=fallback, progress=None)
        raise HTTPException(status_code=502, detail=str(e))
    except UnknownModelError as e:
        store.set_progress(task_id, status=fallback, progress=None)
        raise HTTPException(status_code=400, detail=str(e))
    except AllModelsFailedError as e:
        record = store.get(task_id)
        if merge_existing:
            record.status, record.error, record.progress = "completed", str(e)[:1000], None
        else:
            record.status, record.error, record.progress = "failed", str(e)[:1000], None
            record.context = {**(record.context or {}), "resume_stage": "confirmed"}  # 续跑时不再重新拆解
        store.save(record)
        raise HTTPException(status_code=502, detail=str(e))
    except Exception:
        store.set_progress(task_id, status="completed" if merge_existing else "awaiting_confirmation", progress=None)
        raise

    # 导入的测试点在原文件里标了优先级的：只对应这一个测试点的用例沿用它（模型另定的不算）
    from app.tasks.points import iter_points as _iter_points

    given = {p["tp_id"]: p["priority"] for _, p in _iter_points((record.analysis or {}).get("test_points") or [])
             if p.get("tp_id") and p.get("priority")}
    for case in result.cases if given else []:
        if len(case.point_ids) == 1 and case.point_ids[0] in given:
            case.priority = given[case.point_ids[0]]

    if merge_existing and (record.result or {}).get("cases"):
        from app.agents.service import GenerationResult
        from app.templates import TestCase

        old = record.result or {}
        existing = [TestCase.model_validate(c) for c in old.get("cases") or []]
        new_modules = {str(tp.get("module", "")) for tp in test_points}
        result = GenerationResult(
            cases=existing + list(result.cases),
            passed=bool(old.get("passed", True)) and result.passed,
            review_rounds=max(int(old.get("review_rounds", 0) or 0), result.review_rounds),
            unresolved=[u for u in old.get("unresolved") or [] if u.get("module") not in new_modules] + result.unresolved,
            blind_spots=list(dict.fromkeys([*(old.get("blind_spots") or []), *result.blind_spots])),
            resolved_blind_spots=[*(old.get("resolved_blind_spots") or []), *result.resolved_blind_spots],
            missing=list(dict.fromkeys([*(old.get("missing") or []), *result.missing])),
            suggestions=list(dict.fromkeys([*(old.get("suggestions") or []), *result.suggestions])),
            test_points=_merge_module_points(old.get("test_points") or [], result.test_points),
            trace=[*(old.get("trace") or []), {"agent": "主控", "action": "增量生成", "modules": sorted(new_modules)}, *result.trace],
            failed_modules=[m for m in old.get("failed_modules") or [] if m not in new_modules] + result.failed_modules,
        )
        from app.agents.service import _renumber
        _renumber(result.cases)  # 两批用例在同一模块内连续编号（uid 不变，审核状态跟随 uid）

    task_dir = store.output_dir / task_id
    response = _finalize_task(
        store, task_id, task_dir, record.sources, result, template,
        knowledge=record.knowledge + snapshot,  # 拆解阶段 + 生成阶段的知识快照合并留痕
        memories=memory_snapshot, rules=rule_snapshot,
    )
    # 保留拆解阶段留痕；记录已生成过用例的测试点，供分批生成判断
    saved = store.get(task_id)
    saved.analysis = record.analysis
    done = set((saved.context or {}).get("generated_tp_ids") or []) if merge_existing else set()
    done.update(p["tp_id"] for tp in test_points for p in tp.get("points", []) if isinstance(p, dict) and p.get("tp_id"))
    saved.context = {**{k: v for k, v in (saved.context or {}).items() if k not in ("resume_stage", "confirm_terminal")},
                     "generated_tp_ids": sorted(done)}
    store.save(saved)
    _maybe_auto_profile(request.app, ctx.get("project"), saved.created_by)
    return response


def _merge_module_points(old: list[dict], new: list[dict]) -> list[dict]:
    merged: dict[str, list] = {}
    for tp in [*old, *new]:
        merged.setdefault(str(tp.get("module", "")), []).extend(tp.get("points", []))
    return [{"module": m, "points": pts} for m, pts in merged.items()]


class ReviseBody(BaseModel):
    instruction: str
    model: str | None = None           # 缺省沿用任务创建时的模型
    reviewer_model: str | None = None
    background: bool = False           # True：立即返回，修订在后台跑（用例多时要几分钟，网关等不了那么久会报 524）；进度看任务的 revising / revise_error


REVISE_STALE_SECONDS = 45 * 60   # 后台修订超过这么久还没结束（多半是服务重启过）视为已中断，允许重新提交
_BG_JOBS: set = set()            # 后台协程的强引用，防止被回收


def _revising(record) -> dict | None:
    """任务上还在进行的后台修订；超时的视为已中断。"""
    r = getattr(record, "revising", None)
    if not r:
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(r["at"])).total_seconds()
    except Exception:
        return None
    return r if age < REVISE_STALE_SECONDS else None


@router.post("/api/v1/tasks/{task_id}/revise")
async def revise_task(request: Request, task_id: str, body: ReviseBody) -> dict:
    """多轮对话修订（F-3-5）：修订要求走「定点修正→评审」回环，增量更新并重导出。

    短期会话记忆（F-8-1）：本任务此前的修订指令随 Prompt 注入，保持多轮一致性。
    """
    from app.agents import run_revision

    store = request.app.state.tasks
    record = _task(request, task_id, "case.ai")
    _ai_ctx(request, record)
    if record.status != "completed" or not (record.result or {}).get("cases"):
        raise HTTPException(
            status_code=409, detail=f"任务状态为 {record.status}，无可修订的用例结果"
        )
    if not body.instruction.strip():
        raise HTTPException(status_code=400, detail="修订要求不能为空")
    logger.info("任务 {} 发起修订（第 {} 轮）：{}", task_id, len(record.revisions) + 1, body.instruction)

    if _revising(record):
        raise HTTPException(status_code=409, detail=f"这个任务有一轮修订正在进行（{record.revising.get('by') or ''} 发起），等它结束后再提交")
    operator = _operator(request)

    async def _run() -> dict:
        ctx = record.context or {}
        template = request.app.state.templates.get(ctx.get("template_id"))
        # 评审 Agent 仍可参考历史用例（知识管家时机约束）；知识故障降级不阻塞修订
        knowledge, snapshot = await _gather_knowledge(
            request.app, ctx.get("requirement", ""), ("analysis",), ctx.get("knowledge_space")
        )
        memory_notes, memory_snapshot = _gather_memories(
            request.app, ctx.get("requirement", ""), ctx.get("project")
        )
        rule_notes, rule_snapshot = _gather_rules(request.app, ctx.get("project"))
        # 使用习惯沉淀（F-8-2）：跨任务重复的修订指令固化为偏好，后续生成主动满足
        request.app.state.memory.record_usage("revision", body.instruction, ref=task_id)
        # 已锁定用例退出 AI 修改队列（需求五十四）：不进入修订上下文，修订后原样合并回来
        all_cases: list[dict] = record.result["cases"]
        locked_uids = {uid for uid, s in record.case_reviews.items() if s.get("locked")}
        unlocked = [c for c in all_cases if str(c.get("uid") or "") not in locked_uids]
        locked = [c for c in all_cases if str(c.get("uid") or "") in locked_uids]
        try:
            result = await run_revision(
                ctx.get("requirement", ""),
                cases=unlocked,
                instruction=body.instruction,
                llm=request.app.state.llm,
                model=body.model or ctx.get("model"),
                reviewer_model=body.reviewer_model or ctx.get("reviewer_model"),
                template=template,
                test_points=(record.result or {}).get("test_points") or None,
                history=[r["instruction"] for r in record.revisions],
                knowledge_cases=knowledge["cases"],
                memory_notes=memory_notes,
                rule_notes=rule_notes,
            )
        except UnknownModelError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
            raise HTTPException(status_code=502, detail=str(e))
        # 预计工时是人填的，不交给模型：按 uid 带回修订后的用例
        hours = {str(c.get("uid") or ""): c.get("hours") for c in unlocked if c.get("hours")}
        for c in result.cases:
            if c.uid in hours:
                c.hours = hours[c.uid]

        if locked:
            from app.agents.service import _renumber
            from app.templates import TestCase as _TestCase

            result.cases.extend(_TestCase.model_validate(c) for c in locked)
            # 锁定用例保持原有位置（编号不因修订而漂移）；新生成的用例排在原序列之后
            order = {str(c.get("uid") or ""): i for i, c in enumerate(all_cases)}
            result.cases.sort(key=lambda c: order.get(str(c.uid or ""), len(order)))
            _renumber(result.cases)

        task_dir = store.output_dir / task_id
        response = _finalize_task(
            store, task_id, task_dir, record.sources, result, template,
            knowledge=record.knowledge + snapshot, memories=memory_snapshot, rules=rule_snapshot,
        )
        saved = store.get(task_id)
        saved.analysis = record.analysis
        saved.revisions = record.revisions + [
            {
                "by": operator,
                "instruction": body.instruction,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "passed": result.passed,
                "review_rounds": result.review_rounds,
                "case_count": len(result.cases),
            }
        ]
        store.save(saved)
        response["revision_no"] = len(saved.revisions)
        return response

    if not body.background:
        return await _run()
    record.revising = {"by": operator, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "instruction": body.instruction.strip()}
    record.revise_error = None
    store.save(record)

    async def _bg() -> None:
        err = None
        try:
            await _run()
        except HTTPException as e:
            err = str(e.detail)
        except Exception as e:   # 后台任务不能把异常丢掉：记到任务上，页面能看到
            logger.exception("任务 {} 后台修订失败", task_id)
            err = str(e)[:500]
        cur = store.get(task_id)
        if cur is not None:
            cur.revising = None
            cur.revise_error = ({"error": err, "instruction": body.instruction.strip(), "by": operator,
                                 "at": datetime.now(timezone.utc).isoformat(timespec="seconds")} if err else None)
            store.save(cur)

    job = asyncio.create_task(_bg())
    _BG_JOBS.add(job)
    job.add_done_callback(_BG_JOBS.discard)
    return {"task_id": task_id, "background": True, "revising": record.revising}


# 用例字段级驳回定位可选值（完整需求 9.2：标题/前置条件/操作步骤/预期结果/优先级/标签等）
CASE_REJECT_FIELDS = ("title", "precondition", "steps", "expected", "priority", "keywords", "module", "remark")


class ReviewItem(BaseModel):
    case_id: str
    action: str  # approve / reject / modify / delete / unlock（accept 为 approve 的兼容别名）
    case: dict | None = None  # modify 时提交修改后的完整用例
    comment: str = ""  # reject 时的驳回原因（AI 定点修改的输入）
    feedback: str = ""  # 一键反馈：问题类型或意见（学习语料）
    # 结构化驳回（完整需求 6.4/9.2）
    reject_types: list[str] = []  # 驳回类型，多选必填
    fix_request: str = ""         # 修改要求（告诉 AI 应该怎么改）
    fix_note: str = ""            # 修改备注
    fix_scope: str = ""           # 修改范围：当前项/选中项/只补遗漏/当前项重生成/整批重生成
    fields: list[str] = []        # 字段级定位：只允许 AI 修改这些字段
    steps: list[int] = []         # 步骤级定位：只允许 AI 修改第 N 步（1 起）
    base_version: int | None = None  # 乐观锁（完整需求 11 章）：modify 时基于的版本号，不一致则 409


class ReviewBody(BaseModel):
    items: list[ReviewItem]


@router.post("/api/v1/tasks/{task_id}/review")
async def review_task(request: Request, task_id: str, body: ReviewBody) -> dict:
    """在线评审（F-6-6 + 需求四十八/四十九/五十/五十四）：逐条与批量 通过/驳回/修改/删除。

    - 通过（approve）即锁定（APPROVED+LOCKED），退出 AI 修改队列；
    - 驳回（reject）必须带审核意见，供 AI 定点修改；连续驳回 2 次以上提示人工介入；
    - 人工修改（modify）视为人工定稿，直接通过并锁定；
    - 留痕（含修改前后对照与反馈）是学习 Agent 归因与 Prompt 优化的核心语料。
    """
    from app.agents import GenerationResult
    from app.agents.service import _renumber
    from app.tasks.points import (
        REJECT_HINT_THRESHOLD, ConcurrencyError, PointReviewError, check_base_version,
        clear_reject_fields, validate_rejection,
    )
    from app.templates import TestCase

    store = request.app.state.tasks
    record = _task(request, task_id, "case.review")
    request.state.audit_detail = f"批量 {len(body.items)} 条"
    if record.status != "completed" or not (record.result or {}).get("cases"):
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，无可评审的用例结果")

    from app.versions import case_entities, ensure_versions, record_version

    import copy
    from functools import partial

    if any(i.action == "delete" for i in body.items):
        _require_delete(request)
    from app.tasks.points import attach_dup_uids
    attach_dup_uids(record)   # 按编号记录的旧查重报告：删除会重排编号，动手前先把配对身份换成 uid
    cases: list[dict] = list(record.result["cases"])
    by_id = {str(c.get("case_id")): c for c in cases}
    operator = _operator(request)
    # 存量任务打底：改动前先以当前内容补记首版（新任务已在生成时记录，此处幂等跳过）
    ensure_versions(task_id, "case", case_entities(cases), by=record.created_by)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts = {"approve": 0, "reject": 0, "modify": 0, "delete": 0, "unlock": 0, "submit": 0}
    hints: list[str] = []
    deleted_any = False
    # 批量原子性：任一条校验失败即整批不生效——内存对象回滚到快照，版本/回收站写入延迟到全部通过后执行
    snapshot = copy.deepcopy((record.result, record.case_reviews, record.review_log))
    deferred: list = []
    try:
      for item in body.items:
          action = "approve" if item.action == "accept" else item.action
          origin = by_id.get(item.case_id)
          if origin is None:
              raise HTTPException(status_code=400, detail=f"用例不存在: {item.case_id}")
          uid = str(origin.get("uid") or "")
          state = record.case_reviews.setdefault(
              uid, {"status": "pending", "comment": "", "reject_count": 0, "locked": False}
          )
          entry: dict = {"case_id": item.case_id, "uid": uid, "action": action, "by": _operator(request),
                         "comment": item.comment, "feedback": item.feedback, "at": now}
          if action == "submit":  # 草稿 → 待评审（14 章：人工新增/导入/复制的用例先以草稿存在）
              if state.get("status") != "draft":
                  raise HTTPException(status_code=400, detail=f"用例 {item.case_id} 不是草稿，无需提交评审")
              state.update(status="pending", locked=False)
          elif action == "approve":
              if state.get("status") == "draft":
                  raise HTTPException(status_code=409, detail=f"用例 {item.case_id} 是草稿，请先提交评审")
              state.update(status="approved", locked=True)
              clear_reject_fields(state)
              state.update(fields=[], steps=[])
              # 版本历史：评审通过即记终稿版本（需求 10.1）
              deferred.append(partial(record_version, task_id, "case", uid, "final", origin, by=operator, reason="评审通过"))
          elif action == "reject":
              try:
                  rejection = validate_rejection(
                      {**item.model_dump(), "comment": item.comment.strip() or item.feedback.strip()},
                      f"用例 {item.case_id}",
                  )
              except PointReviewError as e:
                  raise HTTPException(status_code=400, detail=str(e))
              bad_fields = [f for f in item.fields if f not in CASE_REJECT_FIELDS]
              if bad_fields:
                  raise HTTPException(
                      status_code=400,
                      detail=f"驳回用例 {item.case_id} 的指定字段不合法: {'、'.join(bad_fields)}"
                             f"（可用 {'/'.join(CASE_REJECT_FIELDS)}）",
                  )
              step_total = len(origin.get("steps") or [])
              bad_steps = [n for n in item.steps if n < 1 or n > step_total]
              if bad_steps:
                  raise HTTPException(
                      status_code=400,
                      detail=f"驳回用例 {item.case_id} 的指定步骤越界: {bad_steps}（共 {step_total} 步）",
                  )
              state.update(status="rejected", locked=False, **rejection,
                           fields=list(item.fields), steps=list(item.steps))
              entry.update(rejection, fields=list(item.fields), steps=list(item.steps))
              state["reject_count"] = int(state.get("reject_count", 0)) + 1
              if state["reject_count"] >= REJECT_HINT_THRESHOLD:
                  hints.append(
                      f"{item.case_id} 已连续 {state['reject_count']} 次未通过审核，"
                      "建议检查：1) 需求是否存在歧义 2) 是否需要人工直接修改 3) 是否需要补充需求信息"
                  )
          elif action == "delete":
              entry["before"] = origin
              # 逻辑删除（需求 14.4）：完整快照移入回收站，可恢复；管理员永久删除才抹掉
              from app.recycle import add_to_bin
              deferred.append(partial(add_to_bin, task_id, "case", uid, f"{item.case_id} {origin.get('title', '')}",
                                      {"case": origin, "review": dict(state)}, by=operator))
              cases.remove(origin)
              record.case_reviews.pop(uid, None)
              deleted_any = True
          elif action == "modify":
              if not item.case:
                  raise HTTPException(status_code=400, detail=f"修改操作需提交 case 字段: {item.case_id}")
              try:  # 乐观锁（需求 11）：并发修改冲突拦截
                  check_base_version(item.model_dump(), origin.get("version", 1), f"用例 {item.case_id}")
              except ConcurrencyError as e:
                  raise HTTPException(status_code=409, detail=str(e))
              try:
                  updated = TestCase.model_validate({**item.case, "uid": uid}).model_dump()
              except Exception as e:
                  raise HTTPException(status_code=400, detail=f"修改后的用例不合法: {e}")
              updated["version"] = int(origin.get("version", 1)) + 1
              entry["before"], entry["after"] = origin, updated
              cases[cases.index(origin)] = updated
              by_id[item.case_id] = updated
              deferred.append(partial(record_version, task_id, "case", uid, "manual", updated, by=operator,
                                      reason=item.feedback.strip() or item.comment.strip() or "人工修改"))
              # 人工定稿即通过并锁定（人工修改优于 AI 再改）
              state.update(status="approved", locked=True)
              clear_reject_fields(state)
              state.update(fields=[], steps=[])
          elif action == "unlock":
              state.update(status="pending", locked=False)
          else:
              raise HTTPException(
                  status_code=400,
                  detail=f"未知评审操作: {action}（可用 approve/reject/modify/delete/unlock/submit）",
              )
          counts[action] += 1
          record.review_log.append(entry)
    except HTTPException:
        record.result, record.case_reviews, record.review_log = snapshot
        raise
    for write in deferred:
        write()

    logger.info(
        "任务 {} 在线评审：通过 {} / 驳回 {} / 修改 {} / 删除 {} / 解锁 {}",
        task_id, counts["approve"], counts["reject"], counts["modify"], counts["delete"], counts["unlock"],
    )
    result = GenerationResult.model_validate({**record.result, "cases": cases})
    if deleted_any:  # 删除后重排各模块编号（审核状态跟随 uid，不受编号重排影响）
        _renumber(result.cases)
    task_dir = store.output_dir / task_id
    response = _finalize_task(store, task_id, task_dir, record.sources, result,
                              request.app.state.templates.get((record.context or {}).get("template_id")))
    response["review"] = {**counts, "log_entries": len(record.review_log), "hints": hints}
    if not counts["modify"] and not counts["delete"]:
        # 只改了审核状态（通过 / 驳回 / 解锁 / 提交）：把变化的部分带回去，页面就地更新，不必每点一下都重拉整份任务详情
        new_log = record.review_log[len(snapshot[2]):]
        response["patch"] = {"case_reviews": {e["uid"]: record.case_reviews.get(e["uid"]) or {} for e in new_log},
                             "review_log": new_log}
    if any(counts[k] for k in ("approve", "modify", "delete", "unlock")):
        # 知识沉淀：评审通过 / 人工定稿的用例进测试用例库（整任务按来源替换）
        # 同任务只保留一个在跑的作业、连续评审合并成一次（延迟 knowledge_ingest_delay_seconds），只给变化的用例算向量
        _acc = _accumulator(request.app)
        _acc.schedule(f"cases:{task_id}", lambda: _acc.ingest_cases(store.get(task_id), operator),
                      delay=get_settings().knowledge_ingest_delay_seconds)
    return response


# ---- M4b：人工新增 / 复制 / Excel 导入五步校验 / 批量维护（完整需求 14 章）----

_IMPORT_CACHE: dict[str, dict] = {}  # token -> {task_id, rows, at}


class ManualTaskBody(BaseModel):
    title: str = "人工用例集"
    template_id: str | None = None


@router.post("/api/v1/projects/{name}/manual-task")
async def create_manual_task(request: Request, name: str, body: ManualTaskBody) -> dict:
    """人工用例集：不经 AI 的用例容器任务（人工新增 / Excel 导入的落脚点），用例以草稿进入评审流。"""
    record = _new_manual_task(request, name, body.title, body.template_id)
    return {"task_id": record.task_id, "status": record.status, "project": name, "title": record.sources[0]}


def _manual_task_guard(request: Request, name: str, template_id: str | None):
    """人工用例集的前置校验：项目写权限、项目存在、模板存在；返回模板。"""
    _require_project(request, name, "case.edit")
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    template = request.app.state.templates.get(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    return template


def _new_manual_task(request: Request, name: str, title: str | None, template_id: str | None) -> TaskRecord:
    template = _manual_task_guard(request, name, template_id)
    store = request.app.state.tasks
    task_id, task_dir = store.new_task_dir()
    title = (title or "人工用例集").strip()[:80] or "人工用例集"
    record = TaskRecord(
        task_id=task_id, status="completed", sources=[title], created_by=_operator(request),
        result={"cases": [], "passed": True, "review_rounds": 0, "unresolved": [], "blind_spots": [],
                "missing": [], "suggestions": [], "test_points": [], "trace": [], "chunks": 1},
        context={"requirement": f"人工用例集：{title}", "project": name, "template_id": template.template_id,
                 "manual": True, "confirm_points": False},
    )
    store.save(record)
    logger.info("项目 {} 创建人工用例集 {}（{}）", name, task_id, title)
    return record


class TaskProjectBody(BaseModel):
    project: str


def _assign_task_project(request: Request, record: TaskRecord, project: str) -> dict:
    from app.reports import UNASSIGNED

    ctx = dict(record.context or {})
    if ctx.get("project"):
        raise HTTPException(status_code=409, detail=f"任务 {record.task_id} 已归属项目「{ctx['project']}」，不允许改挂")
    entity = request.app.state.projects.get(project)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project}")
    if entity.get("status") == "archived":
        raise HTTPException(status_code=409, detail="项目已归档，不能接收任务")
    ctx["project"] = project
    ctx.setdefault("requirement", "")
    record.context = ctx
    request.app.state.tasks.save(record)
    from app.requirements import migrate_task
    migrated = migrate_task(record, request.app.state.requirements, request.app.state.tasks)
    moved_plans = 0
    if record.exec_migrated_to:  # 迁移期为该任务自动生成的执行计划挂在「未指定」，随任务一起归属
        plan = request.app.state.plans.get(record.exec_migrated_to)
        if plan and plan.get("project") == UNASSIGNED:
            plan["project"] = project
            request.app.state.plans.save(plan)
            moved_plans = 1
    logger.info("遗留任务 {} 归属项目 {}（需求迁移 {}，改挂计划 {}）", record.task_id, project, migrated, moved_plans)
    return {"task_id": record.task_id, "project": project, "requirement_id": (record.context or {}).get("requirement_id"),
            "requirement_migrated": migrated, "plans_moved": moved_plans}


@router.put("/api/v1/tasks/{task_id}/project")
async def assign_task_project(request: Request, task_id: str, body: TaskProjectBody) -> dict:
    """存量迁移（验收周）：把「未指定项目」的遗留任务归属到项目；归属后立即按 M2 规则建需求实体并回填关联，
    其迁移期自动生成的执行计划一并改挂到该项目。仅系统管理员可操作，已归属任务不允许改挂（业务数据绑定项目后不漂移）。"""
    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="仅系统管理员可归属遗留任务")
    record = request.app.state.tasks.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return _assign_task_project(request, record, body.project.strip())


class MigrationAssignBody(BaseModel):
    task_ids: list[str]
    project: str


@router.post("/api/v1/admin/migration/assign")
async def migration_assign(request: Request, body: MigrationAssignBody) -> dict:
    """批量归属遗留任务（存量迁移正式执行）：逐个处理，失败的行带原因返回，不影响其他行。"""
    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="仅系统管理员可归属遗留任务")
    project = body.project.strip()
    if request.app.state.projects.get(project) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {project}")
    done, failed = [], []
    for task_id in dict.fromkeys(body.task_ids):
        record = request.app.state.tasks.get(task_id)
        if record is None:
            failed.append({"task_id": task_id, "reason": "任务不存在"}); continue
        try:
            done.append(_assign_task_project(request, record, project))
        except HTTPException as e:
            failed.append({"task_id": task_id, "reason": e.detail})
    return {"assigned": done, "failed": failed}


@router.get("/api/v1/admin/migration")
async def migration_report(request: Request) -> dict:
    """存量迁移报告（验收周）：任务归属 / 需求实体化 / 执行轮次迁移的完成度与待处理清单。仅系统管理员。"""
    from app.reports import UNASSIGNED

    if not _is_admin(request):
        raise HTTPException(status_code=403, detail="仅系统管理员可查看迁移报告")
    tasks = request.app.state.tasks.list(limit=1000000)
    unassigned, no_requirement, legacy_exec = [], [], []
    with_project = 0
    for t in tasks:
        ctx = t.context or {}
        if not ctx.get("project"):
            unassigned.append({"task_id": t.task_id, "sources": t.sources, "created_by": t.created_by,
                               "created_at": t.created_at, "cases": len((t.result or {}).get("cases") or [])})
            continue
        with_project += 1
        if not ctx.get("requirement_id") and (ctx.get("requirement") or "").strip() and not ctx.get("manual"):
            no_requirement.append(t.task_id)
        if t.executions:
            legacy_exec.append(t.task_id)
    plans = request.app.state.plans.list()
    return {
        "tasks_total": len(tasks), "tasks_with_project": with_project,
        "tasks_unassigned": len(unassigned), "unassigned": unassigned,
        "tasks_without_requirement": no_requirement,
        "tasks_with_legacy_executions": legacy_exec,
        "requirements_migrated": sum(1 for r in request.app.state.requirements.list() if r.get("source_type") == "migrated"),
        "plans_migrated": sum(1 for t in tasks if t.exec_migrated_to),
        "plans_unassigned": sum(1 for p in plans if p.get("project") == UNASSIGNED),
        "complete": not unassigned and not no_requirement and not legacy_exec,
    }


def _case_task(request: Request, task_id: str, action: str = "case.edit") -> TaskRecord:
    record = _task(request, task_id, action)
    if record.status != "completed" or record.result is None:
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，尚无可维护的用例集")
    return record


def _append_cases(request: Request, record: TaskRecord, raw_cases: list[dict], source: str,
                  version_source: str, reason: str) -> list[dict]:
    """把新用例（人工/导入/复制）追加进任务：分配 uid、来源类型、草稿状态，重排编号，记首版，标记导出待生成。"""
    from app.agents import GenerationResult
    from app.agents.service import _renumber
    from app.tasks.points import new_uid
    from app.templates.default import TestCase
    from app.versions import ensure_versions

    added: list[TestCase] = []
    for raw in raw_cases:
        data = {**raw, "uid": new_uid(), "source": source, "version": 1}
        data.setdefault("case_id", f"TC-{data.get('module') or '未分组'}-000")
        added.append(TestCase.model_validate(data))
    result = GenerationResult.model_validate(record.result)
    result.cases.extend(added)
    _renumber(result.cases)
    record.result = result.model_dump()
    for c in added:
        record.case_reviews[c.uid] = {"status": "draft", "comment": "", "reject_count": 0, "locked": False}
    record.files_dirty = True
    request.app.state.tasks.save(record)
    ensure_versions(record.task_id, "case", {c.uid: c.model_dump() for c in added},
                    by=_operator(request), source=version_source, reason=reason)
    return [c.model_dump() for c in added]


class ManualCaseBody(BaseModel):
    module: str
    title: str
    priority: str = "P2"
    precondition: str = ""
    steps: list[dict]
    keywords: str = ""
    remark: str = ""
    extras: dict[str, str] = {}
    point_ids: list[str] = []


@router.post("/api/v1/tasks/{task_id}/cases")
async def add_manual_case(request: Request, task_id: str, body: ManualCaseBody) -> dict:
    """人工新增用例（14.2）：以草稿进入版本历史（来源 manual），提交评审后才进入待评审。"""
    record = _case_task(request, task_id)
    try:
        [case] = _append_cases(request, record, [body.model_dump()], "manual", "manual", "人工新增")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"用例不合法: {e}")
    request.state.audit_detail = f"新增 {case['case_id']}"
    return {"task_id": task_id, "case": case, "cases": record.result["cases"]}


class CaseHoursBody(BaseModel):
    items: dict[str, float]   # uid -> 预计工时（小时，0 = 清空）


@router.post("/api/v1/tasks/{task_id}/cases/hours")
async def set_case_hours(request: Request, task_id: str, body: CaseHoursBody) -> dict:
    """填写用例的预计执行工时（小时）。工时是排期用的附加信息：不改版本、不影响审核状态，已通过锁定的用例也能填。"""
    record = _case_task(request, task_id)
    by_uid = {str(c.get("uid") or ""): c for c in record.result["cases"]}
    changed = 0
    for uid, hours in body.items.items():
        case = by_uid.get(uid)
        if case is None:
            raise HTTPException(status_code=404, detail=f"用例不存在: {uid}")
        if not (0 <= hours <= 999):
            raise HTTPException(status_code=400, detail=f"工时须在 0–999 小时之间: {hours}")
        hours = round(float(hours), 2)
        if (case.get("hours") or 0) != hours:
            case["hours"] = hours
            changed += 1
    if changed:
        record.files_dirty = True
        request.app.state.tasks.save(record)
    request.state.audit_detail = f"{changed} 条"
    return {"task_id": task_id, "changed": changed,
            "total_hours": round(sum(c.get("hours") or 0 for c in record.result["cases"]), 2)}


@router.post("/api/v1/tasks/{task_id}/cases/{uid}/copy")
async def copy_case(request: Request, task_id: str, uid: str) -> dict:
    """复制用例（14.2）：副本为草稿，来源 copy，标题加「（副本）」。"""
    record = _case_task(request, task_id)
    origin = next((c for c in record.result["cases"] if str(c.get("uid")) == uid), None)
    if origin is None:
        raise HTTPException(status_code=404, detail=f"用例不存在: {uid}")
    raw = {k: v for k, v in origin.items() if k not in ("uid", "version", "case_id", "source")}
    raw["title"] = f"{origin.get('title', '')}（副本）"
    [case] = _append_cases(request, record, [raw], "copy", "manual", f"复制自 {origin.get('case_id')}")
    request.state.audit_detail = f"{origin.get('case_id')} → {case['case_id']}"
    return {"task_id": task_id, "case": case, "cases": record.result["cases"]}


def _validate_import_rows(existing_titles: set[str], parsed: list[dict]) -> list[dict]:
    """逐行校验：标题必填、优先级合法、模块缺省——错误行不得静默导入。
    existing_titles 为目标任务里已有的用例标题；导入到新建的用例集时为空集。

    两种情况不算错误，照常导入：
    - 没有操作步骤（脑图里只有标题的节点很常见）：as_point=True，作为测试点导入，由 AI 补齐步骤与预期；
    - 标题重复（与任务内已有用例，或文件内 / 跨文件）：dup=True，导入后标为「需人工处理」。
      同标题的几行里，第一条有步骤的算原件（都没步骤就取第一条），其余的 dup_of 指向它在 rows 里的下标；
      与任务内已有用例重复的 dup_of 为 None。
    步骤缺预期只给警告（历史用例多有简化，导入后可在用例维护中补充），不阻止导入。"""
    from app.templates.default import TestCase

    rows = []
    multi = len({raw.get("_file") for raw in parsed}) > 1
    for i, raw in enumerate(parsed, 1):
        errors, warnings = [], []
        file_name = raw.get("_file") or ""
        row_no = int(raw.get("_row") or i)
        title = str(raw.get("title", "")).strip()
        if not title:
            errors.append("缺少用例标题")
        steps = [s for s in raw.get("steps") or [] if str(s.get("action", "")).strip()]
        as_point = not steps
        organized = bool(raw.get("organized"))   # 「AI 整理成测试点」整理出来的：本来就是测试点，不提示「没有步骤」
        if organized and raw.get("fallback"):
            warnings.append("AI 没有整理到这个节点，按脑图原文补入，请核对")
        elif as_point and not organized:
            warnings.append("没有操作步骤：作为测试点导入，由 AI 补齐步骤与预期")
        else:
            missing = [i for i, s in enumerate(steps, 1) if not str(s.get("expected", "")).strip()]
            if missing:
                warnings.append(f"第 {', '.join(map(str, missing))} 步无预期结果，按空导入（可在用例维护中补充）")
        pr = str(raw.get("priority", "")).strip().upper() or "P2"
        if pr not in ("P0", "P1", "P2", "P3"):
            errors.append(f"优先级 {raw.get('priority')} 不合法（P0–P3）")
        module = str(raw.get("module", "")).strip()
        if not module:
            warnings.append("缺少模块，按「未分组」导入")
            module = "未分组"
        case = {"module": module, "title": title, "priority": pr, "precondition": str(raw.get("precondition", "")),
                "steps": steps or [{"action": "", "expected": ""}], "keywords": str(raw.get("keywords", "")),
                "remark": str(raw.get("remark", "")), "extras": raw.get("extras") or {}}
        if not errors and not as_point:
            try:
                TestCase.model_validate({**case, "case_id": "TC-X-001"})
            except Exception as e:
                errors.append(f"字段不合法: {str(e).splitlines()[0][:80]}")
        rows.append({"row": row_no, "file": file_name, "case": case, "errors": errors, "warnings": warnings,
                     "label": f"{file_name} 第 {row_no} 行" if multi else f"第 {row_no} 行",
                     "as_point": as_point, "dup": False, "dup_of": None, "organized": organized,
                     "detail": str(raw.get("detail") or ""), "priority_given": bool(str(raw.get("priority", "")).strip()),
                     "source_module": str(raw.get("module", "")).strip()})

    by_title: dict[str, list[int]] = {}
    for idx, r in enumerate(rows):
        if r["case"]["title"] and not r["errors"]:   # 错误行不导入，不参与重复判断
            by_title.setdefault(r["case"]["title"], []).append(idx)
    for title, idxs in by_title.items():
        if title in existing_titles:
            primary = None
        elif len(idxs) > 1:
            primary = next((k for k in idxs if not rows[k]["as_point"]), idxs[0])
        else:
            continue
        for k in idxs:
            if k == primary:
                continue
            r = rows[k]
            r["dup"], r["dup_of"] = True, primary
            target = "任务内已有用例" if primary is None else rows[primary]["label"]
            if r["as_point"]:   # 重复的测试点不自动补齐：留在待审核，人工确认要保留再生成
                r["warnings"] = [w for w in r["warnings"] if not w.startswith("没有操作步骤")]
                r["warnings"].append(f"与{target}标题重复：作为测试点导入，留在待审核、标为「需人工处理」，不自动生成用例" if r["organized"] else
                                     f"没有操作步骤且与{target}标题重复：作为测试点导入，留在待审核、标为「需人工处理」，不自动补齐")
            else:
                r["warnings"].append(f"与{target}标题重复：照常导入，导入后标为「需人工处理」")
    return rows


def _import_module_groups(request: Request, project: str | None, rows: list[dict]) -> tuple[list[dict], list[str]]:
    """识别导入用例归属的项目模块：按文件里的模块名分组，逐组对到项目模块树上给出建议；文件里没写模块的按标题猜。
    每行写入 group（分组键），返回（分组清单, 项目模块路径清单）。建议只是预填，归属以确认导入时提交的为准。"""
    from app.knowledge.importers import guess_module_from_title, match_module

    mstore = request.app.state.modules
    nodes = [{"name": m["name"], "path": mstore.path(m["module_id"])} for m in mstore.list(project)] if project else []
    groups: dict[str, dict] = {}
    for r in rows:
        source = r["source_module"]
        if source:
            key = source
            suggested, match = match_module(source, nodes)
        else:  # 没写模块：按标题猜，同一猜测结果的归一组
            suggested = guess_module_from_title(r["case"]["title"], nodes)
            match = "title" if suggested else "none"
            key = f"::{suggested}"
        g = groups.setdefault(key, {"key": key, "source": source, "suggested": suggested, "match": match,
                                    "count": 0, "valid": 0, "titles": []})
        g["count"] += 1
        g["valid"] += 0 if r["errors"] else 1
        if len(g["titles"]) < 3:
            g["titles"].append(r["case"]["title"])
        r["group"] = key
    return list(groups.values()), sorted(n["path"] for n in nodes)


def _apply_module_map(request: Request, project: str | None, rows: list[dict], module_map: dict[str, str] | None,
                      create_modules: list[str] | None = None,
                      create_paths: dict[str, str] | None = None) -> tuple[int, int]:
    """按确认的归属改写用例模块，返回（改写的行数, 新建的模块数）。

    module_map 为 分组键 → 项目模块路径，空串表示保留文件里的模块名；目标必须是项目模块树里现有的模块。
    create_modules 为要建进模块树的分组键：按文件里的模块路径逐级补建（已有的层级复用），该组用例归到建出来的模块。
    create_paths 为 分组键 → 人工改过的新建路径（用 / 分层级），给了就按它建而不按文件里的路径；
    文件里模块名本身带 / 的（禅道导出分不清层级）或没写模块的组靠它指定。
    建模块需要「维护版本与模块」权限；所有检查都在动手建之前做完，任何一项不过就什么都不建。
    """
    from app.projects import MODULE_MAX_DEPTH, ProjectError, check_name

    module_map = dict(module_map or {})
    mstore = request.app.state.modules
    valid = {mstore.path(m["module_id"]) for m in mstore.list(project)} if project else set()
    bad = sorted({t for t in module_map.values() if t and t not in valid})
    if bad:
        raise HTTPException(status_code=400, detail=f"归属的模块不在项目模块树里：{'、'.join(bad[:3])}")

    importable = {r.get("group") for r in rows if not r["errors"]}  # 整组都是错误行的不建
    sources = {r.get("group"): r["source_module"] for r in rows}
    to_create: dict[str, list[str]] = {}
    create_paths = {k: str(v or "").strip() for k, v in (create_paths or {}).items()}
    for key in dict.fromkeys([*(create_modules or []), *[k for k, v in create_paths.items() if v]]):
        if key not in importable:
            continue
        source = create_paths.get(key) or sources.get(key)
        if not source:
            raise HTTPException(status_code=400, detail="文件里没写模块的用例要新建模块，请填写新建路径，或改选已有模块")
        segs = [seg.strip() for seg in source.split("/") if seg.strip()]
        if not segs:
            raise HTTPException(status_code=400, detail=f"新建路径「{source}」无效，请填写模块名，多级用 / 分隔")
        if len(segs) > MODULE_MAX_DEPTH:
            raise HTTPException(status_code=400, detail=f"模块「{source}」有 {len(segs)} 级，模块树最多 {MODULE_MAX_DEPTH} 级，请改选已有模块")
        try:
            for seg in segs:
                check_name(seg, "模块名称", 60)
        except ProjectError as e:
            raise HTTPException(status_code=400, detail=f"模块「{source}」无法新建：{e}")
        to_create[key] = segs
    if to_create:
        if not project:
            raise HTTPException(status_code=400, detail="任务未归属项目，无法新建模块")
        if not _has_perm(request, "version.manage"):
            raise HTTPException(status_code=403, detail="新建模块需要「维护版本与模块」权限，请联系项目管理员建好模块后再归属，或保留文件里的模块名导入")

    created = 0
    for key, segs in to_create.items():
        parent_id = None
        for seg in segs:
            node = next((m for m in mstore.list(project) if m["parent_id"] == parent_id and m["name"] == seg), None)
            if node is None:
                node = mstore.create(project, seg, parent_id=parent_id, created_by=_operator(request))
                created += 1
            parent_id = node["module_id"]
        module_map[key] = mstore.path(parent_id)

    changed = 0
    for r in rows:
        target = module_map.get(r.get("group", ""))
        if target and r["case"]["module"] != target:
            r["case"] = {**r["case"], "module": target}
            changed += 1
    return changed, created


def _import_preview_data(request: Request, token: str, parsed: list[dict], names: list[str], project: str | None,
                         can_create: bool, can_ai: bool) -> tuple[list[dict], dict]:
    """解析结果 → 逐行校验 + 模块归属识别，返回（rows, 预览响应）。"""
    cached = _IMPORT_CACHE[token]
    rows = _validate_import_rows(cached.get("existing_titles") or set(), parsed)
    groups, project_modules = _import_module_groups(request, project, rows)
    return rows, {"token": token, "filename": "、".join(names), "files": names, "rows": rows,
                  "module_groups": groups, "project_modules": project_modules, "can_create_modules": can_create,
                  "total": len(rows), "errors": sum(1 for r in rows if r["errors"]),
                  "warnings": sum(1 for r in rows if r["warnings"] and not r["errors"]),
                  # 没步骤的行作为测试点导入、AI 补齐；标题重复的照常导入、标「需人工处理」
                  "as_points": sum(1 for r in rows if r["as_point"] and not r["errors"]),
                  "duplicates": sum(1 for r in rows if r["dup"] and not r["errors"]),
                  "can_ai_fill": can_ai}


async def _import_preview(request: Request, uploads: list[UploadFile], save_key: str,
                          existing_titles: set[str], owner: dict, project: str | None,
                          mode: str = "cases", model: str | None = None) -> dict:
    """导入第 1~4 步的公共部分：逐个解析上传文件、合并逐行校验、缓存预览（30 分钟）。owner 记预览归属（任务或项目）。

    mode=cases：按固定层级 / 列头解析成用例（没步骤的行作为测试点）。
    mode=points：XMind 不按固定层级解析，交模型整理成测试点（格式不统一的脑图用；其余格式照常解析）。整理要调模型、
    脑图大时要几十秒到几分钟，所以在后台做：这里立即返回 {token, organizing: true}，页面轮询
    GET /cases/import/preview/{token} 取进度与结果。
    """
    import asyncio

    from app.knowledge.importers import CaseImportError, parse_cases_file

    if mode not in ("cases", "points"):
        raise HTTPException(status_code=400, detail=f"不支持的导入方式: {mode}")
    organize = mode == "points" and any(_safe_filename(u.filename).lower().endswith(".xmind") for u in uploads)
    if organize and not _has_perm(request, "case.ai"):
        raise HTTPException(status_code=403, detail="「AI 整理成测试点」需要「用例 AI 操作」权限")
    save_dir = request.app.state.tasks.output_dir / "_imports" / save_key
    max_bytes = get_settings().max_upload_size_mb * 1024 * 1024
    parts: list[tuple[str, list[dict] | None, list[dict] | None]] = []   # (文件名, 解析出的行, 待整理的脑图)
    for upload in uploads:
        name = _safe_filename(upload.filename)
        saved = await _read_upload(upload, save_dir, max_bytes)
        try:
            if organize and name.lower().endswith(".xmind"):
                from app.knowledge.xmind_points import load_xmind_tree

                parts.append((name, None, await asyncio.to_thread(load_xmind_tree, saved)))
            else:
                parts.append((name, await asyncio.to_thread(parse_cases_file, saved), None))
        except (CaseImportError, UnsafeFileError, UnicodeDecodeError, ValueError) as e:
            logger.warning("用例文件 {} 解析失败：{}", name, e)   # 提示只回给页面的话事后查不到原因
            raise HTTPException(status_code=400, detail=f"{name}：{e}" if len(uploads) > 1 else str(e))
        finally:
            saved.unlink(missing_ok=True)
    names = [name for name, _, _ in parts]
    token = uuid.uuid4().hex[:16]
    now = datetime.now(timezone.utc)
    for k in [k for k, v in _IMPORT_CACHE.items() if (now - v["at"]).total_seconds() > 1800]:
        _IMPORT_CACHE.pop(k, None)
    can_create = bool(project) and _has_perm(request, "version.manage")
    can_ai = _has_perm(request, "case.ai")
    cached = {**owner, "rows": None, "at": now, "by": _operator(request), "existing_titles": existing_titles}
    _IMPORT_CACHE[token] = cached

    def finish(organized: dict[str, dict]) -> dict:
        parsed: list[dict] = []
        for name, items, _ in parts:
            if items is None:   # 整理出来的测试点：只有标题的行，原文带在 detail 上
                items = [{"case_id": "", "module": p["module"], "title": p["point"], "priority": p["priority"], "precondition": "",
                          "steps": [], "remark": "", "detail": p["detail"], "organized": True, "fallback": bool(p.get("fallback"))}
                         for p in organized[name]["points"]]
            parsed.extend({**raw, "_file": name, "_row": i} for i, raw in enumerate(items, 1))
        rows, preview = _import_preview_data(request, token, parsed, names, project, can_create, can_ai)
        if organized:
            preview["organized"] = [{"file": name, **o["stats"], "skipped_nodes": o["skipped"][:50]} for name, o in organized.items()]
        cached.update(rows=rows, preview=preview, organizing=False)
        return preview

    if not organize:
        return finish({})

    _ai_ctx(request, project=project, purpose="脑图整理成测试点")
    cached.update(organizing=True, progress={"done": 0, "total": 0, "file": ""}, error=None)
    llm = request.app.state.llm

    async def _job() -> None:
        from app.knowledge.xmind_points import organize_xmind

        organized: dict[str, dict] = {}
        try:
            for name, _, roots in parts:
                if roots is None:
                    continue

                def progress(done: int, total: int, round_no: int, name=name) -> None:
                    cached["progress"] = {"done": done, "total": total, "file": name, "round": round_no}

                organized[name] = await organize_xmind(llm, roots, model, on_progress=progress)
            finish(organized)
            logger.info("导入预览 {}：脑图整理完成，{} 个文件共 {} 条测试点", token, len(organized),
                        sum(o["stats"]["points"] for o in organized.values()))
        except Exception as e:   # 后台任务不能把异常丢掉：记到预览上，轮询时返回给页面
            logger.exception("导入预览 {} 脑图整理失败", token)
            cached.update(organizing=False, error=str(e)[:500] or type(e).__name__)

    job = asyncio.create_task(_job())
    _BG_JOBS.add(job)
    job.add_done_callback(_BG_JOBS.discard)
    return {"token": token, "organizing": True, "files": names, "filename": "、".join(names), "progress": cached["progress"]}


def _import_cached(request: Request, token: str, **owner) -> dict:
    """取确认导入用的预览：不存在 / 不属于这个任务或项目 → 404；脑图还在整理 → 409。"""
    cached = _IMPORT_CACHE.get(token)
    if not cached or any(cached.get(k) != v for k, v in owner.items()):
        raise HTTPException(status_code=404, detail="预览已过期或不属于该" + ("任务" if "task_id" in owner else "项目") + "，请重新上传")
    if cached.get("rows") is None:
        raise HTTPException(status_code=409, detail="脑图还在整理中，请等预览出来后再确认" if cached.get("organizing")
                            else f"脑图整理失败：{cached.get('error') or '未知原因'}，请重新上传")
    return cached


@router.get("/api/v1/cases/import/preview/{token}")
async def import_preview_status(request: Request, token: str) -> dict:
    """「AI 整理成测试点」的预览进度：整理中返回 {organizing: true, progress}；完成返回与普通预览相同的结果；失败 502。
    只有发起预览的人能取。"""
    cached = _IMPORT_CACHE.get(token)
    if not cached or cached.get("by") != _operator(request):
        raise HTTPException(status_code=404, detail="预览已过期，请重新上传")
    if cached.get("organizing"):
        return {"token": token, "organizing": True, "progress": cached.get("progress") or {}}
    if cached.get("rows") is None:
        _IMPORT_CACHE.pop(token, None)
        raise HTTPException(status_code=502, detail=f"脑图整理失败：{cached.get('error') or '未知原因'}")
    return cached["preview"]


def _import_rows_to_add(rows: list[dict], only_valid: bool) -> tuple[list[dict], list[dict], int]:
    """确认导入前的把关：有错误行须显式只导有效行；返回（按用例导入的行, 按测试点导入的行, 跳过行数）。"""
    bad = [r for r in rows if r["errors"]]
    if bad and not only_valid:
        raise HTTPException(status_code=400, detail=f"{len(bad)} 行存在错误，请修正后重新上传，或选择「只导入无错误行」")
    good = [r for r in rows if not r["errors"]]
    if not good:
        raise HTTPException(status_code=400, detail="没有可导入的有效行")
    return [r for r in good if not r["as_point"]], [r for r in good if r["as_point"]], len(bad)


IMPORT_DUP_REASON = "导入时标题相同，需人工处理：删除其中一条，或确认两条都保留"


def _import_apply(request: Request, record: TaskRecord, rows: list[dict], case_rows: list[dict], point_rows: list[dict],
                  ai_fill: bool) -> dict:
    """导入落库。有步骤的行追加为草稿用例；没步骤的行落成测试点（来源 import）；标题重复的标「需人工处理」：
    - 重复的用例：和原件配成一对记进用例查重报告（dup_report.cases，source=import），在「疑似重复」里人工处置；
    - 重复的测试点（与原件、任务内已有用例或已有测试点同文）：留在待审核并带警告，不自动补齐，人工审过再生成。
    其余测试点在 ai_fill 且有「用例 AI 操作」权限时直接置为已通过，交给增量生成补齐步骤（见 _import_ai_fill）。

    返回 {cases: 新增用例, points: 新增测试点, duplicates: 需人工处理条数, to_fill: 待 AI 补齐的测试点（按模块分组）}。
    """
    from app.tasks.points import (add_points, bump_tp_seq, find_point, generation_view, iter_points, same_point_text,
                                  tp_seq_of)
    from app.versions import ensure_versions

    store = request.app.state.tasks
    operator = _operator(request)
    before = {str(c.get("title", "")).strip(): c for c in reversed((record.result or {}).get("cases") or [])}
    added = _append_cases(request, record, [r["case"] for r in case_rows], "import", "import",
                          f"用例导入（{len(case_rows)} 条）") if case_rows else []
    uid_of = {id(r): c["uid"] for r, c in zip(case_rows, added)}
    current = {str(c.get("uid")): c for c in record.result["cases"]}

    pairs: list[dict] = []
    for r in case_rows:
        if not r["dup"]:
            continue
        origin = before.get(r["case"]["title"]) if r["dup_of"] is None else current.get(uid_of.get(id(rows[r["dup_of"]]), ""))
        mine = current.get(uid_of[id(r)])
        if origin is None or mine is None:
            continue
        pairs.append({"a": str(origin.get("case_id")), "a_title": str(origin.get("title")), "a_uid": str(origin.get("uid")),
                      "b": str(mine.get("case_id")), "b_title": str(mine.get("title")), "b_uid": str(mine.get("uid")),
                      "similarity": 1.0, "verdict": "重复", "source": "import", "reason": IMPORT_DUP_REASON})
    if pairs:
        report = record.dup_report or {"points": [], "resolved": []}
        record.dup_report = {**report, "cases": [*(report.get("cases") or []), *pairs]}

    points: list[dict] = []
    to_fill: dict[str, list[dict]] = {}
    dup_points = 0
    if point_rows:
        analysis = record.analysis if record.analysis is not None else {}
        modules = analysis.setdefault("test_points", [])
        existing_points = [(p.get("tp_id"), p.get("point", "")) for _, p in iter_points(modules)]
        auto = ai_fill and _has_perm(request, "case.ai")
        for r in point_rows:
            case = r["case"]
            if r.get("detail"):   # 脑图里带了前置 / 步骤 / 预期：生成用例时以原文为准
                basis = "脑图原文（生成用例时前置、步骤、预期以此为准，一个测试点一条用例）：\n" + r["detail"]
            else:
                basis = "导入的用例只有标题、没有步骤：按标题补全前置条件、操作步骤与预期结果，一个测试点一条用例，标题沿用测试点原文"
            if r.get("priority_given", True):
                basis += f"\n优先级 {case['priority']}" if r.get("detail") else f"；优先级 {case['priority']}"
            if case["precondition"].strip():
                basis += f"；前置条件：{case['precondition'].strip()}"
            [pt] = add_points(modules, [{"module": case["module"], "point": case["title"], "basis": basis,
                                         **({"priority": case["priority"]} if r.get("priority_given", True) else {})}], source="import",
                              seq_floor=tp_seq_of(analysis), skip_similar=False)
            _, point = find_point(modules, pt["tp_id"])
            same = next((tp for tp, text in existing_points if same_point_text(text, case["title"])), None)
            if r["dup"] or same:
                target = ("任务内已有用例" if r["dup_of"] is None else f"导入的{rows[r['dup_of']]['label']}") if r["dup"] else f"已有测试点 {same}"
                point["warnings"] = [*point.get("warnings", []), f"导入时与{target}标题重复，需人工处理：确认要保留再审核通过并生成用例，否则删除"]
                dup_points += 1
            elif auto:
                point["status"], point["locked"] = "approved", True
                to_fill.setdefault(case["module"], []).append(generation_view(point))
            points.append(dict(point, module=case["module"]))
        bump_tp_seq(analysis)
        record.analysis = analysis
        ensure_versions(record.task_id, "point", {p["tp_id"]: p for p in points}, by=operator, source="import",
                        reason="用例导入：没有步骤的行作为测试点")
    if pairs or points:
        store.save(record)
    return {"cases": added, "points": points, "duplicates": len(pairs) + dup_points,
            "to_fill": [{"module": m, "points": pts} for m, pts in to_fill.items()]}


async def _import_ai_fill(request: Request, record: TaskRecord, to_fill: list[dict]) -> None:
    """导入的测试点交给 AI 补齐成用例：走任务完成后的增量生成（后台执行，结果并入现有用例，页面轮询任务状态）。
    失败 / 取消回到已完成，这些测试点仍是「已通过、待生成」，在测试点页可以再点生成。"""
    store = request.app.state.tasks
    _ai_ctx(request, record)
    store.set_progress(record.task_id, status="running", progress="generating_reviewing")
    record.checkpoint = None
    record.context = {**(record.context or {}), "resume_stage": "incremental"}
    store.save(record)
    await _run_confirmed(request, store, record.task_id, to_fill, True, merge_existing=True)


def _import_summary(outcome: dict, skipped: int, remapped: int, created: int) -> tuple[dict, str]:
    """确认导入的返回字段与操作日志文案（任务内导入 / 导入到项目共用）。"""
    filling = sum(len(tp["points"]) for tp in outcome["to_fill"])
    stats = {"imported": len(outcome["cases"]), "skipped": skipped, "modules_created": created,
             "points_imported": len(outcome["points"]), "ai_filling": filling, "duplicates": outcome["duplicates"]}
    detail = (f"导入 {len(outcome['cases'])} 条，跳过 {skipped} 行"
              + (f"，{len(outcome['points'])} 行没有步骤作为测试点导入" + (f"（{filling} 条交 AI 补齐）" if filling else "") if outcome["points"] else "")
              + (f"，{outcome['duplicates']} 条标题重复需人工处理" if outcome["duplicates"] else "")
              + (f"，{remapped} 行归属到项目模块" if remapped else "") + (f"，新建 {created} 个模块" if created else ""))
    return stats, detail


@router.post("/api/v1/tasks/{task_id}/cases/import/preview")
async def import_cases_preview(
    request: Request, task_id: str,
    files: list[UploadFile] = File(default=[]), file: UploadFile | None = File(default=None),
    mode: str = Form("cases"),
) -> dict:
    """Excel 导入第 1~4 步：上传 → 解析 → 预览 → 逐行校验（Excel / CSV / XMind）。

    支持一次选多个文件：逐个解析后合并预览，行号按文件内计，标题重复校验跨文件生效。
    mode=points：格式不统一的 XMind 交模型整理成测试点（后台进行，见 _import_preview）。
    """
    record = _case_task(request, task_id)
    uploads = _upload_list(files, file, "要导入的文件")
    existing = {str(c.get("title", "")).strip() for c in record.result.get("cases", [])}
    return await _import_preview(request, uploads, task_id, existing, {"task_id": task_id},
                                 (record.context or {}).get("project"), mode, (record.context or {}).get("model"))


class ImportConfirmBody(BaseModel):
    token: str
    only_valid: bool = False  # 有错误行时必须显式选择「只导入无错误行」，否则拒绝（错误禁止静默导入）
    module_map: dict[str, str] | None = None  # 确认的模块归属：分组键 → 项目模块路径，空串保留文件里的模块名
    create_modules: list[str] = []            # 要按文件里的模块路径建进项目模块树的分组键（需「维护版本与模块」权限）
    create_paths: dict[str, str] = {}         # 分组键 → 人工改过的新建路径（/ 分层级），给了就按它建
    ai_fill: bool = True                      # 没步骤的行作为测试点导入后，是否立即交 AI 补齐成用例（否则留在测试点页待审核）


@router.post("/api/v1/tasks/{task_id}/cases/import/confirm")
async def import_cases_confirm(request: Request, task_id: str, body: ImportConfirmBody) -> dict:
    """Excel 导入第 5 步：确认导入。含错误行时须显式只导有效行；导入用例为草稿、来源 import、记首版。
    没步骤的行作为测试点导入并交 AI 补齐成用例（后台增量生成，任务暂为生成中）；标题重复的照常导入并标「需人工处理」。"""
    record = _case_task(request, task_id)
    cached = _import_cached(request, body.token, task_id=task_id)
    _import_rows_to_add(cached["rows"], body.only_valid)  # 先把关，不过就不建模块
    remapped, created = _apply_module_map(request, (record.context or {}).get("project"), cached["rows"],
                                          body.module_map, body.create_modules, body.create_paths)
    case_rows, point_rows, skipped = _import_rows_to_add(cached["rows"], body.only_valid)
    outcome = _import_apply(request, record, cached["rows"], case_rows, point_rows, body.ai_fill)
    _IMPORT_CACHE.pop(body.token, None)
    stats, request.state.audit_detail = _import_summary(outcome, skipped, remapped, created)
    logger.info("任务 {} 导入用例 {} 条、测试点 {} 条（跳过错误行 {}）", task_id, stats["imported"], stats["points_imported"], skipped)
    if outcome["to_fill"]:
        await _import_ai_fill(request, record, outcome["to_fill"])
    return {"task_id": task_id, **stats, "status": record.status, "cases": record.result["cases"]}


@router.post("/api/v1/projects/{name}/cases/import/preview")
async def import_project_cases_preview(
    request: Request, name: str,
    files: list[UploadFile] = File(default=[]), file: UploadFile | None = File(default=None),
    mode: str = Form("cases"),
) -> dict:
    """直接导入到项目（历史用例迁移）：不需要先建任务，上传即解析预览；确认时自动建一个用例集承接。"""
    _manual_task_guard(request, name, None)
    uploads = _upload_list(files, file, "要导入的文件")
    return await _import_preview(request, uploads, f"project-{uuid.uuid4().hex[:8]}", set(), {"project": name}, name, mode)


class ProjectImportConfirmBody(ImportConfirmBody):
    title: str = ""                  # 用例集名称，缺省取文件名
    template_id: str | None = None


@router.post("/api/v1/projects/{name}/cases/import/confirm")
async def import_project_cases_confirm(request: Request, name: str, body: ProjectImportConfirmBody) -> dict:
    """直接导入到项目的确认步：先把关（预览有效、有可导入行、模板存在），再新建用例集并落库，失败不留空用例集。"""
    _manual_task_guard(request, name, body.template_id)
    cached = _import_cached(request, body.token, project=name)
    _import_rows_to_add(cached["rows"], body.only_valid)  # 先把关，不过就不建模块、不建用例集
    remapped, created = _apply_module_map(request, name, cached["rows"], body.module_map, body.create_modules, body.create_paths)
    case_rows, point_rows, skipped = _import_rows_to_add(cached["rows"], body.only_valid)
    record = _new_manual_task(request, name, body.title or "导入用例集", body.template_id)
    outcome = _import_apply(request, record, cached["rows"], case_rows, point_rows, body.ai_fill)
    _IMPORT_CACHE.pop(body.token, None)
    stats, detail = _import_summary(outcome, skipped, remapped, created)
    request.state.audit_detail = f"新建用例集「{record.sources[0]}」，{detail}"
    logger.info("项目 {} 导入用例 {} 条、测试点 {} 条到新用例集 {}（跳过错误行 {}）", name, stats["imported"],
                stats["points_imported"], record.task_id, skipped)
    if outcome["to_fill"]:
        await _import_ai_fill(request, record, outcome["to_fill"])
    return {"task_id": record.task_id, "project": name, "title": record.sources[0], **stats, "status": record.status}


@router.get("/api/v1/cases/import-template")
async def import_template(request: Request) -> FileResponse:
    """导入模板：按默认用例模板列头生成示例 Excel。"""
    import asyncio

    from app.templates.default import TestCase

    sample = TestCase(case_id="TC-登录-001", module="登录", title="正确账号密码登录成功", priority="P1",
                      precondition="已注册账号", steps=[{"action": "输入正确账号密码并提交", "expected": "跳转首页并展示昵称"}],
                      keywords="登录、正常流程", remark="示例行，导入前删除")
    path = get_settings().outputs_dir / "_imports" / "用例导入模板.xlsx"
    path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(export_excel, [sample], path, request.app.state.templates.get(None))
    return FileResponse(path, media_type=_MEDIA_TYPES.get("xlsx"), filename="用例导入模板.xlsx")


class CaseBatchBody(BaseModel):
    uids: list[str]
    action: str                       # set_priority / set_module / set_keywords / add_keywords / submit / delete
    value: str = ""
    base_versions: dict[str, int] = {}  # 乐观锁：uid -> 页面看到的版本，不一致的行冲突跳过


@router.post("/api/v1/tasks/{task_id}/cases/batch")
async def batch_cases(request: Request, task_id: str, body: CaseBatchBody) -> dict:
    """批量维护（14.3）：改优先级 / 模块 / 标签、提交评审、删除（入回收站）；逐行乐观锁，冲突行跳过并返回。"""
    import copy

    from app.agents import GenerationResult
    from app.agents.service import _renumber
    from app.recycle import add_to_bin
    from app.versions import ensure_versions, record_version

    record = _case_task(request, task_id)
    if body.action not in ("set_priority", "set_module", "set_keywords", "add_keywords", "submit", "delete"):
        raise HTTPException(status_code=400, detail=f"未知批量操作: {body.action}")
    if body.action == "delete":
        _require_delete(request)
    if body.action == "set_priority" and body.value.upper() not in ("P0", "P1", "P2", "P3"):
        raise HTTPException(status_code=400, detail="优先级须为 P0–P3")
    if body.action in ("set_module", "set_keywords", "add_keywords") and not body.value.strip():
        raise HTTPException(status_code=400, detail="请提供要设置的值")
    operator = _operator(request)
    cases = copy.deepcopy(record.result["cases"])
    by_uid = {str(c.get("uid")): c for c in cases}
    applied, conflicts, skipped, deferred = [], [], [], []
    for uid in body.uids:
        c = by_uid.get(uid)
        if c is None:
            skipped.append({"uid": uid, "reason": "用例不存在"})
            continue
        base = body.base_versions.get(uid)
        if base is not None and int(base) != int(c.get("version", 1) or 1):
            conflicts.append({"uid": uid, "case_id": c.get("case_id"), "current": c.get("version", 1), "base": base})
            continue
        state = record.case_reviews.setdefault(uid, {"status": "pending", "comment": "", "reject_count": 0, "locked": False})
        if body.action == "submit":
            if state.get("status") != "draft":
                skipped.append({"uid": uid, "case_id": c.get("case_id"), "reason": "不是草稿"})
                continue
            state.update(status="pending", locked=False)
        elif body.action == "delete":
            deferred.append(lambda c=c, uid=uid, st=dict(state): add_to_bin(
                task_id, "case", uid, f"{c.get('case_id')} {c.get('title', '')}", {"case": c, "review": st}, by=operator))
            cases.remove(c)
            record.case_reviews.pop(uid, None)
        else:
            if state.get("locked"):
                skipped.append({"uid": uid, "case_id": c.get("case_id"), "reason": "已通过并锁定，请先解锁"})
                continue
            if body.action == "set_priority":
                c["priority"] = body.value.upper()
            elif body.action == "set_module":
                c["module"] = body.value.strip()
            elif body.action == "set_keywords":
                c["keywords"] = body.value.strip()
            else:
                have = [k.strip() for k in re.split(r"[、,，\s]+", c.get("keywords", "") or "") if k.strip()]
                for k in re.split(r"[、,，\s]+", body.value):
                    if k.strip() and k.strip() not in have:
                        have.append(k.strip())
                c["keywords"] = "、".join(have)
            c["version"] = int(c.get("version", 1) or 1) + 1
            deferred.append(lambda c=c, uid=uid: record_version(task_id, "case", uid, "manual", c, by=operator,
                                                              reason=f"批量{body.action}"))
        applied.append({"uid": uid, "case_id": c.get("case_id")})
    if applied:
        result = GenerationResult.model_validate({**record.result, "cases": cases})
        if body.action in ("delete", "set_module"):  # 删除或换模块后编号随模块重排（审核状态跟随 uid）
            _renumber(result.cases)
        record.result = result.model_dump()
        record.files_dirty = True
        request.app.state.tasks.save(record)
        ensure_versions(task_id, "case", {str(c.get("uid")): c for c in cases}, by=record.created_by)
        for write in deferred:
            write()
    request.state.audit_detail = f"{body.action} 应用 {len(applied)} 条，冲突 {len(conflicts)}，跳过 {len(skipped)}"
    return {"task_id": task_id, "applied": applied, "conflicts": conflicts, "skipped": skipped,
            "cases": record.result["cases"], "case_reviews": record.case_reviews}


# ---- 测试点审核工作台（生成质量核心需求 · 四十六~五十六）----


class PointReviewItem(BaseModel):
    tp_id: str
    action: str  # approve / reject / modify / delete / unlock
    point: str | None = None       # modify 时的新描述
    dimension: str | None = None
    ref: str | None = None         # modify 时的设计需求页来源（页面或章节 › 需求点），None 表示不改
    terminal: str | None = None    # modify 时改所属端（h5 / game_admin / merchant_admin / common / e2e / other / 任务里文档自有的端），None 表示不改
    comment: str = ""              # reject 时的驳回原因
    # 结构化驳回（完整需求 6.4）
    reject_types: list[str] = []   # 驳回类型，多选必填
    fix_request: str = ""          # 修改要求
    fix_note: str = ""             # 修改备注
    fix_scope: str = ""            # 修改范围
    base_version: int | None = None  # 乐观锁（完整需求 11 章）：modify 时基于的版本号


class PointReviewBody(BaseModel):
    items: list[PointReviewItem]


def _points_record(request: Request, task_id: str, action: str):
    record = _task(request, task_id, action)
    modules = (record.analysis or {}).get("test_points")
    if not modules:
        raise HTTPException(status_code=409, detail="任务无测试点拆解结果")
    return record, modules


@router.post("/api/v1/tasks/{task_id}/points/review")
async def review_points(request: Request, task_id: str, body: PointReviewBody) -> dict:
    """测试点逐条/批量审核（需求四十八/四十九/五十）：✓通过（锁定）/ ✎修改 / ×驳回 / 删除。

    通过即锁定退出 AI 修改队列；驳回须带审核意见；连续驳回达阈值提示人工介入（需求三十五）。
    """
    from app.tasks.points import ConcurrencyError, PointReviewError, apply_point_review, find_point
    from app.versions import ensure_versions, point_entities, record_version

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.review")
    request.state.audit_detail = f"批量 {len(body.items)} 条"
    operator = _operator(request)
    # 存量任务打底：改动前补记首版（新任务已在拆解时记录，幂等跳过）
    ensure_versions(task_id, "point", point_entities(modules), by=record.created_by)
    import copy

    working = copy.deepcopy(modules)  # 批量原子性：任一条失败整批不生效（原对象不被部分修改）
    if any(i.action == "delete" for i in body.items):
        _require_delete(request)
    try:
        from app.terminals import task_terminal_keys

        outcome = apply_point_review(working, [i.model_dump() for i in body.items], terminals=task_terminal_keys(record.analysis))
    except ConcurrencyError as e:  # 乐观锁冲突（需求 11）：不落任何改动
        raise HTTPException(status_code=409, detail=str(e))
    except PointReviewError as e:
        raise HTTPException(status_code=400, detail=str(e))
    modules[:] = working
    # 版本历史（需求 10.1）：人工修改记 manual，通过记 final；删除移入回收站（需求 14.4）
    from app.recycle import add_to_bin

    for entry in outcome["log"]:
        if entry["action"] == "delete":
            add_to_bin(task_id, "point", entry["tp_id"], str(entry["before"].get("point", "")),
                       {"point": entry["before"], "module": entry.get("module", "")}, by=operator)
            continue
        if entry["action"] not in ("modify", "approve"):
            continue
        found = find_point(modules, entry["tp_id"])
        if found is None:
            continue
        _, point = found
        if entry["action"] == "modify":
            record_version(task_id, "point", entry["tp_id"], "manual", dict(point),
                           by=operator, reason=entry.get("comment") or "人工修改")
        else:
            record_version(task_id, "point", entry["tp_id"], "final", dict(point),
                           by=operator, reason="评审通过")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.point_review_log.extend(dict(e, at=now, by=operator) for e in outcome["log"])
    store.save(record)
    logger.info("任务 {} 测试点审核：{}", task_id, outcome["counts"])
    if any(outcome["counts"].get(k) for k in ("approve", "modify", "delete", "unlock")):
        # 知识沉淀：审核通过的测试点同步进玩法与业务规则库（整任务按来源替换）
        _acc = _accumulator(request.app)
        _acc.schedule(f"points:{task_id}", lambda: _acc.ingest_points(record, operator))
    return {
        "task_id": task_id,
        "counts": outcome["counts"],
        "hints": outcome["hints"],
        "test_points": modules,
    }


@router.post("/api/v1/tasks/{task_id}/points/fix")
async def fix_points(request: Request, task_id: str) -> dict:
    """AI 定点修改被驳回测试点（需求三十~三十四 / 完整需求 7.3）。

    只输入被驳回项+结构化驳回信息+关联需求；产出**修改提案**（不直接覆盖）：
    经 /fix/confirm 逐项接受/拒绝后才落地并回到待审核。
    """
    from app.agents.quality import run_point_fix
    from app.tasks.points import rejected_points
    from app.versions import ensure_versions, point_entities

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    if record.pending_fix:
        raise HTTPException(status_code=409, detail="存在待确认的 AI 修改提案，请先接受/拒绝后再发起新修改")
    rejected = rejected_points(modules)
    if not rejected:
        raise HTTPException(status_code=409, detail="没有被驳回的测试点，无需修改")
    operator = _operator(request)
    ensure_versions(task_id, "point", point_entities(modules), by=record.created_by)  # 存量打底
    ctx = record.context or {}
    try:
        outcome = await run_point_fix(
            request.app.state.llm, ctx.get("requirement", ""), modules, rejected, ctx.get("model")
        )
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    if not outcome["proposals"]:
        return {"task_id": task_id, "pending_fix": None, "message": "AI 未产出有效修改提案"}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.pending_fix = {"kind": "points", "at": now, "by": operator,
                          "proposals": outcome["proposals"], "model_name": outcome.get("model_name")}
    store.save(record)
    logger.info("任务 {} 测试点定点修改：产出提案 {} 条（待确认）", task_id, len(outcome["proposals"]))
    return {"task_id": task_id, "pending_fix": record.pending_fix}


class PointAddBody(BaseModel):
    points: list[dict] | None = None   # 手工新增：[{module, point, dimension?}]
    instruction: str | None = None     # AI 补充：如「补充网络切换场景」


@router.post("/api/v1/tasks/{task_id}/points/add")
async def add_task_points(request: Request, task_id: str, body: PointAddBody) -> dict:
    """审核人主动补充测试点（需求五十六）：手工直接新增，或让 AI 只生成新增内容。"""
    from app.agents.context import profile_block
    from app.agents.graph import _chat_json
    from app.agents.quality import _points_view
    from app.tasks.points import add_points

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.edit")
    _ai_ctx(request, record)
    skipped: list = []
    if body.points:
        # 人工明确要加的点不做相似度拦截（重复由查重环节提示），避免"点了新增却没反应"
        added = add_points(modules, body.points, source="manual", seq_floor=tp_seq_of(record.analysis),
                           skipped=skipped, skip_similar=False)
    elif body.instruction and body.instruction.strip():
        from app.agents.prompts import wrap_data

        ctx = record.context or {}
        import json as _json

        prompt = (
            f"需求内容：\n{wrap_data('需求原文', ctx.get('requirement', ''))}\n\n"
            f"已有测试点：\n{wrap_data('测试点', _json.dumps(_points_view(modules), ensure_ascii=False, indent=1))}\n\n"
            f"用户补充要求：{wrap_data('补充要求', body.instruction.strip())}\n\n"
            "只生成满足补充要求的**新增**测试点，不要复述或修改已有测试点。"
            '只输出 JSON：{"additions": [{"module": "模块名", "point": "测试点描述", "dimension": "维度", "ref": "页面或章节 › 需求点（需求里没有则留空）", "reason": "ref 为空时写依据"}]}'
            + profile_block()
        )
        try:
            data, _ = await _chat_json(request.app.state.llm, [
                {"role": "system", "content": prompt_text("point_supplement")},
                {"role": "user", "content": prompt},
            ], ctx.get("model"))
        except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
            raise HTTPException(status_code=502, detail=str(e))
        from app.tasks.points import point_ref
        items = []
        for a in data.get("additions", []):
            if not isinstance(a, dict):
                continue
            ref = point_ref(a)
            reason = str(a.get("reason") or "").strip()
            # 需求里没有依据的经验场景：reason 作「依据」显示（与经验延伸同一位置），有 ref 的不带
            items.append({"module": a.get("module", ""), "point": a.get("point", ""), "dimension": a.get("dimension", ""),
                          "ref": ref, **({"basis": reason} if reason and not ref else {})})
        added = add_points(modules, items, source="supplement", seq_floor=tp_seq_of(record.analysis), skipped=skipped)
    else:
        raise HTTPException(status_code=400, detail="请提供 points（手工新增）或 instruction（AI 补充）")
    bump_tp_seq(record.analysis)
    store.save(record)
    return {"task_id": task_id, "added": added, "skipped": skipped, "test_points": modules}


# ---- 测试点对话：用自然语言提要求，AI 给出修改 / 新增 / 删除提案，逐条确认后才落地 ----

_POINT_CHAT_KEEP = 100  # 每个任务保留的对话条数


class PointChatBody(BaseModel):
    message: str
    focus_ids: list[str] = []   # 提问时勾选的测试点：修改与删除默认只针对它们


@router.get("/api/v1/tasks/{task_id}/points/chat")
async def get_point_chat(request: Request, task_id: str) -> dict:
    record = _task(request, task_id, "point.view")
    return {"task_id": task_id, "messages": record.point_chat}


@router.post("/api/v1/tasks/{task_id}/points/chat")
async def point_chat(request: Request, task_id: str, body: PointChatBody) -> dict:
    """测试点对话：把用户的一句话连同需求、当前测试点与此前对话交给模型，返回回复与提案。
    提案只是建议，不改动测试点；经 /points/chat/apply 确认后才落地。"""
    from app.agents.quality import run_point_chat
    from app.tasks.points import find_point

    record, modules = _points_record(request, task_id, "point.ai")
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="请输入要求")
    if len(message) > 4000:
        raise HTTPException(status_code=400, detail="一次输入不超过 4000 字")
    _ai_ctx(request, record)
    focus = [i for i in dict.fromkeys(body.focus_ids) if find_point(modules, i)]
    ctx = record.context or {}
    try:
        outcome = await run_point_chat(request.app.state.llm, ctx.get("requirement", ""), modules,
                                       record.point_chat, message, focus, ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    operator = _operator(request)
    reply = outcome["reply"] or ("已按要求给出提案，请逐条确认。" if outcome["ops"] else "没有需要改动的内容。")
    answer = {"id": uuid.uuid4().hex[:10], "role": "assistant", "text": reply, "at": now, "ops": outcome["ops"],
              "dropped": outcome["dropped"], "model_name": outcome.get("model_name")}
    record.point_chat = [*record.point_chat,
                         {"id": uuid.uuid4().hex[:10], "role": "user", "text": message, "at": now, "by": operator,
                          "focus_ids": focus},
                         answer][-_POINT_CHAT_KEEP:]
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"提案 {len(outcome['ops'])} 条"
    logger.info("任务 {} 测试点对话：提案 {} 条，丢弃 {} 条", task_id, len(outcome["ops"]), len(outcome["dropped"]))
    return {"task_id": task_id, "message": answer, "messages": record.point_chat}


class PointChatApplyBody(BaseModel):
    msg_id: str
    op_ids: list[str]
    action: str = "apply"   # apply 应用 / reject 忽略


@router.post("/api/v1/tasks/{task_id}/points/chat/apply")
async def apply_point_chat(request: Request, task_id: str, body: PointChatApplyBody) -> dict:
    """确认对话提案：应用或忽略所选项。修改 / 删除走测试点审核的同一条落地路径（权限、乐观锁、版本、回收站都一样），
    新增按人工新增落地为待审核。提案给出后测试点又变过（被改过、被删、已通过锁定）的标为已失效并跳过，不覆盖别人的改动。"""
    from app.tasks.points import find_point

    record, modules = _points_record(request, task_id, "point.edit")
    msg = next((m for m in record.point_chat if m.get("id") == body.msg_id and m.get("role") == "assistant"), None)
    if msg is None:
        raise HTTPException(status_code=404, detail="对话记录不存在，可能已被清空")
    if body.action not in ("apply", "reject"):
        raise HTTPException(status_code=400, detail="action 只能是 apply 或 reject")
    chosen = [o for o in msg.get("ops") or [] if o["op_id"] in set(body.op_ids) and o.get("status") == "pending"]
    if not chosen:
        raise HTTPException(status_code=400, detail="没有待确认的提案")
    operator = _operator(request)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    skipped: list[dict] = []
    applied: list[str] = []
    if body.action == "reject":
        for o in chosen:
            o.update(status="rejected", by=operator, at=now)
    else:
        review_items: list[PointReviewItem] = []
        additions: list[dict] = []
        ready: list[dict] = []
        for o in chosen:
            if o["op"] == "add":
                additions.append({"module": o["module"], "point": o["after"], "dimension": o.get("dimension", ""),
                                  "ref": o.get("ref", ""), **({"basis": o["basis"]} if o.get("basis") else {})})
                ready.append(o)
                continue
            found = find_point(modules, o["tp_id"])
            why = ("测试点已不存在" if found is None
                   else "测试点已通过锁定" if found[1].get("locked") or found[1].get("status") == "approved"
                   else "提案给出后测试点又被改过" if int(found[1].get("version", 1)) != o.get("base_version") else "")
            if why:
                o.update(status="stale", note=why, at=now)
                skipped.append({"op_id": o["op_id"], "tp_id": o["tp_id"], "reason": why})
                continue
            if o["op"] == "modify":
                review_items.append(PointReviewItem(tp_id=o["tp_id"], action="modify", point=o["after"],
                                                    dimension=o.get("dimension"), base_version=o["base_version"],
                                                    comment=f"AI 对话：{o.get('reason') or '按要求修改'}"))
            else:
                review_items.append(PointReviewItem(tp_id=o["tp_id"], action="delete",
                                                    comment=f"AI 对话：{o.get('reason') or '按要求删除'}"))
            ready.append(o)
        # 先改 / 删（整批原子，权限与乐观锁由审核接口把关），成功后再新增
        if review_items:
            await review_points(request, task_id, PointReviewBody(items=review_items))
        if additions:
            await add_task_points(request, task_id, PointAddBody(points=additions))
        for o in ready:
            o.update(status="applied", by=operator, at=now)
            applied.append(o["op_id"])
    request.app.state.tasks.save(record)
    request.state.audit_detail = (f"忽略 {len(chosen)} 条" if body.action == "reject"
                                  else f"应用 {len(applied)} 条，失效跳过 {len(skipped)} 条")
    return {"task_id": task_id, "applied": applied, "skipped": skipped, "message": msg, "messages": record.point_chat,
            "test_points": (record.analysis or {}).get("test_points", [])}


@router.delete("/api/v1/tasks/{task_id}/points/chat")
async def clear_point_chat(request: Request, task_id: str) -> dict:
    """清空对话记录（已应用的改动不受影响，仍在版本历史里）。"""
    record = _task(request, task_id, "point.ai")
    cleared = len(record.point_chat)
    record.point_chat = []
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"清空 {cleared} 条"
    return {"task_id": task_id, "cleared": cleared}


# ---- 用例对话：与测试点对话同一套流程，提案确认后才落地 ----


class CaseChatBody(BaseModel):
    message: str
    focus_uids: list[str] = []   # 提问时勾选（或当前打开）的用例：只有它们的全文会给模型，修改只针对它们


@router.get("/api/v1/tasks/{task_id}/cases/chat")
async def get_case_chat(request: Request, task_id: str) -> dict:
    record = _task(request, task_id, "case.view")
    return {"task_id": task_id, "messages": record.case_chat}


@router.post("/api/v1/tasks/{task_id}/cases/chat")
async def case_chat(request: Request, task_id: str, body: CaseChatBody) -> dict:
    """用例对话：把用户的一句话连同需求、用例与此前对话交给模型，返回回复与提案。
    提案只是建议，不改动用例；经 /cases/chat/apply 确认后才落地。"""
    from app.agents.quality import run_case_chat

    record = _case_task(request, task_id, "case.ai")
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="请输入要求")
    if len(message) > 4000:
        raise HTTPException(status_code=400, detail="一次输入不超过 4000 字")
    _ai_ctx(request, record)
    cases = record.result.get("cases") or []
    known = {str(c.get("uid") or ""): str(c.get("case_id")) for c in cases}
    focus = [u for u in dict.fromkeys(body.focus_uids) if u in known]
    ctx = record.context or {}
    try:
        outcome = await run_case_chat(request.app.state.llm, ctx.get("requirement", ""), cases, record.case_reviews,
                                      record.case_chat, message, focus,
                                      request.app.state.templates.get(ctx.get("template_id")), ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reply = outcome["reply"] or ("已按要求给出提案，请逐条确认。" if outcome["ops"] else "没有需要改动的内容。")
    answer = {"id": uuid.uuid4().hex[:10], "role": "assistant", "text": reply, "at": now, "ops": outcome["ops"],
              "dropped": outcome["dropped"], "model_name": outcome.get("model_name"),
              "full": outcome["full"], "total": outcome["total"]}
    record.case_chat = [*record.case_chat,
                        {"id": uuid.uuid4().hex[:10], "role": "user", "text": message, "at": now, "by": _operator(request),
                         "focus_ids": [known[u] for u in focus]},
                        answer][-_POINT_CHAT_KEEP:]
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"提案 {len(outcome['ops'])} 条"
    logger.info("任务 {} 用例对话：提案 {} 条，丢弃 {} 条（全文 {} / {}）", task_id, len(outcome["ops"]),
                len(outcome["dropped"]), outcome["full"], outcome["total"])
    return {"task_id": task_id, "message": answer, "messages": record.case_chat}


@router.post("/api/v1/tasks/{task_id}/cases/chat/apply")
async def apply_case_chat(request: Request, task_id: str, body: PointChatApplyBody) -> dict:
    """确认用例对话提案：应用或忽略所选项。修改记 ai_fix 版本并回到待评审（草稿仍是草稿），与 AI 定点修改确认后的口径一致；
    删除入回收站（需「删除项目内数据」权限）；新增以待评审落地。提案给出后用例又变过（被改过、被删、已通过锁定）的
    标为已失效并跳过，不覆盖别人的改动。"""
    from app.agents import GenerationResult
    from app.agents.quality import _strip_case
    from app.agents.service import _renumber
    from app.recycle import add_to_bin
    from app.tasks.points import clear_reject_fields
    from app.templates import TestCase
    from app.versions import case_entities, ensure_versions, record_version

    record = _case_task(request, task_id, "case.edit")
    msg = next((m for m in record.case_chat if m.get("id") == body.msg_id and m.get("role") == "assistant"), None)
    if msg is None:
        raise HTTPException(status_code=404, detail="对话记录不存在，可能已被清空")
    if body.action not in ("apply", "reject"):
        raise HTTPException(status_code=400, detail="action 只能是 apply 或 reject")
    chosen = [o for o in msg.get("ops") or [] if o["op_id"] in set(body.op_ids) and o.get("status") == "pending"]
    if not chosen:
        raise HTTPException(status_code=400, detail="没有待确认的提案")
    operator = _operator(request)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store = request.app.state.tasks
    skipped: list[dict] = []
    applied: list[str] = []
    if body.action == "reject":
        for o in chosen:
            o.update(status="rejected", by=operator, at=now)
        store.save(record)
        request.state.audit_detail = f"忽略 {len(chosen)} 条"
        return {"task_id": task_id, "applied": [], "skipped": [], "message": msg, "messages": record.case_chat}

    if any(o["op"] == "delete" for o in chosen):
        _require_delete(request)
    cases: list[dict] = list(record.result["cases"])
    ensure_versions(task_id, "case", case_entities(cases), by=record.created_by)  # 存量打底
    by_uid = {str(c.get("uid") or ""): c for c in cases}
    titles = {str(c.get("title", "")).strip() for c in cases}
    diff: list[dict] = []
    additions: list[dict] = []
    add_ops: list[dict] = []
    deleted_any = False
    for o in chosen:
        if o["op"] == "add":
            if o["title"] in titles:
                o.update(status="stale", note="已有同名用例", at=now)
                skipped.append({"op_id": o["op_id"], "case_id": "", "reason": "已有同名用例"})
                continue
            titles.add(o["title"])
            additions.append(dict(o["after"]))
            add_ops.append(o)
            continue
        origin = by_uid.get(o["uid"])
        state = record.case_reviews.get(o["uid"]) or {}
        why = ("用例已不存在" if origin is None
               else "用例已通过锁定" if state.get("locked") or state.get("status") == "approved"
               else "提案给出后用例又被改过" if int(origin.get("version", 1)) != o.get("base_version") else "")
        if why:
            o.update(status="stale", note=why, at=now)
            skipped.append({"op_id": o["op_id"], "case_id": o.get("case_id", ""), "reason": why})
            continue
        reason = f"AI 对话：{o.get('reason') or ('按要求修改' if o['op'] == 'modify' else '按要求删除')}"
        if o["op"] == "modify":
            updated = TestCase.model_validate({**origin, **o["after"], "version": int(origin.get("version", 1)) + 1}).model_dump()
            cases[cases.index(origin)] = updated
            by_uid[o["uid"]] = updated
            record_version(task_id, "case", o["uid"], "ai_fix", dict(updated), by=operator, reason=reason)
            state = record.case_reviews.setdefault(o["uid"], {"status": "pending", "comment": "", "reject_count": 0, "locked": False})
            if state.get("status") != "draft":   # 草稿仍是草稿；其余回到待评审，驳回意见随之清掉
                state.update(status="pending", locked=False)
            clear_reject_fields(state)
            state.update(fields=[], steps=[])
            diff.append({"case_id": origin.get("case_id"), "action": "modify", "before": _strip_case(origin), "after": _strip_case(updated)})
        else:
            add_to_bin(task_id, "case", o["uid"], f"{origin.get('case_id', '')} {origin.get('title', '')}",
                       {"case": origin, "review": dict(state)}, by=operator)
            cases.remove(origin)
            by_uid.pop(o["uid"], None)
            record.case_reviews.pop(o["uid"], None)
            deleted_any = True
            diff.append({"case_id": origin.get("case_id"), "action": "delete", "before": _strip_case(origin)})
        o.update(status="applied", by=operator, at=now)
        applied.append(o["op_id"])
    if diff:
        result = GenerationResult.model_validate({**record.result, "cases": cases})
        if deleted_any or any(d["action"] == "modify" and d["before"].get("module") != d["after"].get("module") for d in diff):
            _renumber(result.cases)   # 删除或换模块后编号随模块重排（审核状态跟随 uid）
        record.result = result.model_dump()
        record.files_dirty = True
    if additions:
        added = _append_cases(request, record, additions, "ai_fix", "ai_fix", "AI 对话新增")
        for c, o in zip(added, add_ops):
            record.case_reviews[c["uid"]]["status"] = "pending"   # AI 出的、人确认过的新增直接进待评审，不用再手动提交
            diff.append({"case_id": c.get("case_id"), "action": "add", "after": _strip_case(c)})
            o.update(status="applied", by=operator, at=now, uid=c["uid"], case_id=c.get("case_id"))
            applied.append(o["op_id"])
    if diff:
        record.fix_log.append({"kind": "cases", "source": "chat", "at": now, "by": operator, "diff": diff, "rejected_proposals": 0})
    store.save(record)
    request.state.audit_detail = f"应用 {len(applied)} 条，失效跳过 {len(skipped)} 条"
    logger.info("任务 {} 用例对话提案确认：应用 {} 条，失效跳过 {} 条", task_id, len(applied), len(skipped))
    return {"task_id": task_id, "applied": applied, "skipped": skipped, "message": msg, "messages": record.case_chat}


@router.delete("/api/v1/tasks/{task_id}/cases/chat")
async def clear_case_chat(request: Request, task_id: str) -> dict:
    """清空用例对话记录（已应用的改动不受影响，仍在版本历史里）。"""
    record = _task(request, task_id, "case.ai")
    cleared = len(record.case_chat)
    record.case_chat = []
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"清空 {cleared} 条"
    return {"task_id": task_id, "cleared": cleared}


@router.post("/api/v1/tasks/{task_id}/points/gap-check")
async def gap_check_points(request: Request, task_id: str) -> dict:
    """查漏补缺（需求七~十/五十七）：独立查漏 Agent 输出覆盖矩阵，只新增不改存量。"""
    from app.agents.quality import run_gap_check
    from app.tasks.points import add_points

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    ctx = record.context or {}
    try:
        gap = await run_gap_check(
            request.app.state.llm, ctx.get("requirement", ""), modules, ctx.get("model")
        )
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    record.coverage = gap["coverage"]
    record.coverage_notes = gap.get("coverage_notes") or {}
    added = add_points(
        modules,
        [{"module": a.get("module", ""), "point": a.get("point", ""),
          "dimension": a.get("dimension", ""), "ref": a.get("ref", "")} for a in gap["additions"]],
        source="gap", seq_floor=tp_seq_of(record.analysis),
    )
    bump_tp_seq(record.analysis)
    store.save(record)
    return {"task_id": task_id, "coverage": gap["coverage"], "coverage_notes": record.coverage_notes, "added": added, "test_points": modules}


@router.post("/api/v1/tasks/{task_id}/points/extend")
async def extend_task_points(request: Request, task_id: str) -> dict:
    """经验延伸：按资深测试经验补需求没写到的场景（并发 / 中断 / 跨天 / 越权 / 脏数据），只新增、待审核，
    每条标来源「经验延伸」并带依据（basis）。拆解时默认已跑一遍（配置 point_extension），这里是手动再跑 / 给关掉了自动延伸的任务补。"""
    from app.agents.graph import extend_points
    from app.agents.outline import clean_manual_sections
    from app.tasks.points import add_points

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    ctx = record.context or {}
    try:
        ext = await extend_points(request.app.state.llm, clean_manual_sections(ctx.get("requirement", "")), modules, ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    skipped = list(ext["skipped"])
    added = add_points(modules, ext["additions"], source="derived", seq_floor=tp_seq_of(record.analysis), skipped=skipped)
    bump_tp_seq(record.analysis)
    store.save(record)
    return {"task_id": task_id, "added": added, "skipped": skipped, "test_points": modules}


class CombineBody(BaseModel):
    modules: list[str] | None = None   # 只跑这些模块；空 / 不传 = 全部（≥ 3 条未驳回测试点的）模块


@router.post("/api/v1/tasks/{task_id}/points/combine")
async def combine_task_points(request: Request, task_id: str, body: CombineBody | None = None) -> dict:
    """模块级组合延伸：每个模块一次调用，在模块内部找单条规则叠加后的组合场景（条件组合 / 流程串联 / 状态×角色×端 / 规则优先级 /
    数据流转），只新增、待审核，每条标来源「组合延伸」、带依据（basis）与来源编号（combo_from）。拆解时默认已跑一遍（配置 point_combine），
    这里是手动再跑 / 只跑某个模块（页面按模块筛选后点）。"""
    from app.agents.quality import run_point_combine
    from app.tasks.points import add_points

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    ctx = record.context or {}
    only = [m for m in (body.modules if body else None) or [] if m] or None
    try:
        cb = await run_point_combine(request.app.state.llm, ctx.get("requirement", ""), modules, ctx.get("model"), only=only)
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    skipped = list(cb["skipped"])
    added = add_points(modules, cb["additions"], source="combined", seq_floor=tp_seq_of(record.analysis), skipped=skipped)
    bump_tp_seq(record.analysis)
    if cb["modules"]:   # 一个模块都没送（筛选对不上 / 点太少）不覆盖上次的摘要
        record.point_combine = {"modules": cb["modules"], "added": len(added), "skipped": len(skipped), "failed": cb["failed"],
                                "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    store.save(record)
    return {"task_id": task_id, "added": added, "skipped": skipped, "modules": cb["modules"], "failed": cb["failed"], "test_points": modules}


class BlindSpotActionBody(BaseModel):
    action: str                    # to_question / to_point / explain / ignore / reopen
    note: str = ""                 # 处置说明（需求已说明：写原文出处；忽略：写理由）
    level: str = "must"            # to_question：待确认事项等级 must / suggest
    req_id: str | None = None      # to_question：多需求任务指定转入哪条需求（默认主需求）
    module: str = ""               # to_point：模块名（默认「需求盲区」）
    point: str = ""                # to_point：测试点描述（默认沿用盲区原文）
    dimension: str = ""            # to_point：维度


@router.get("/api/v1/tasks/{task_id}/blind-spots")
async def list_blind_spots(request: Request, task_id: str) -> dict:
    """需求盲区条目（状态 / 去向 / 处置人），待处置在前。"""
    from app.tasks.blind_spots import blind_spot_entities

    record = _task(request, task_id, "point.view")
    return {"task_id": task_id, "blind_spots": blind_spot_entities(record)}


def _apply_blind_spot_action(request: Request, record: TaskRecord, entity: dict, body: "BlindSpotActionBody",
                             operator: str) -> tuple[dict, dict]:
    """单条盲区处置（不落盘）：返回 (处置后的盲区实体, 附加信息)。校验失败抛 HTTPException。"""
    from app.tasks.blind_spots import record_blind_spot_action
    from app.tasks.points import add_points

    task_id = record.task_id
    if body.action != "reopen" and entity["status"] != "open" and not entity.get("ai_resolved"):
        raise HTTPException(status_code=409, detail=f"该盲区已处置（{entity['status']}），请先重开")
    target: dict | None = None
    extra: dict = {}
    if body.action == "to_question":
        from app.requirements import RequirementError

        ctx = record.context or {}
        req_ids = [r for r in (ctx.get("requirement_ids") or [ctx.get("requirement_id")]) if r]
        if not req_ids:
            raise HTTPException(status_code=409, detail="任务未关联需求，无法转为待确认事项；可转为测试点或在需求中心手工添加")
        req_id = body.req_id or req_ids[0]
        if req_id not in req_ids:
            raise HTTPException(status_code=400, detail="req_id 不是本任务的来源需求")
        req_item = _req(request, req_id, "requirement.edit")
        question = entity["text"] + (f"（出处：{entity['ref']}）" if entity.get("ref") and "出处" not in entity["text"] else "")
        # 所属模块：有出处按出处定（去掉需求标题与章节号，需求自己的列表里不要「后台-」前缀），没有出处沿用盲区模块
        from app.tasks.blind_spots import ref_to_module
        module = ref_to_module(entity.get("ref") or "", req_item.get("title") or "") or str(entity.get("module") or "")
        try:
            item = request.app.state.requirements.add_question(
                req_id, question, operator=operator,
                level=body.level if body.level in ("must", "suggest") else "must", assumption=body.note,
                module=module, ref=entity.get("ref") or "")
        except RequirementError as e:
            raise HTTPException(status_code=400, detail=str(e))
        q = item["questions"][-1]
        target = {"req_id": req_id, "req_title": item.get("title", ""), "q_id": q["q_id"], "level": q["level"]}
        extra["question"] = q
    elif body.action == "to_point":
        modules = (record.analysis or {}).get("test_points")
        if modules is None:
            record.analysis = {**(record.analysis or {}), "test_points": []}
            modules = record.analysis["test_points"]
        added = add_points(
            modules,
            [{"module": body.module.strip() or "需求盲区", "point": body.point.strip() or entity["text"],
              "dimension": body.dimension.strip()}],
            source="blind_spot", seq_floor=tp_seq_of(record.analysis), skip_similar=False,
        )
        bump_tp_seq(record.analysis)
        if not added:
            raise HTTPException(status_code=400, detail="测试点描述不能为空")
        from app.versions import ensure_versions, point_entities
        ensure_versions(task_id, "point", point_entities(modules), by=operator)
        target = {"tp_id": added[0]["tp_id"], "module": added[0]["module"]}
        extra["added"] = added
    elif body.action == "explain" and not body.note.strip():
        raise HTTPException(status_code=400, detail="请写明需求哪里已经说明（章节 / 原文片段），便于追溯")
    updated = record_blind_spot_action(record, entity, body.action, operator, note=body.note, target=target)
    if record.result and record.quality:  # 质量摘要里的「待确认问题」随处置实时变化
        from app.tasks.blind_spots import open_blind_spots
        record.quality = {**record.quality, "待确认问题": len(open_blind_spots(record))}
    return updated, extra


class BlindSpotBatchBody(BlindSpotActionBody):
    ids: list[str]


@router.post("/api/v1/tasks/{task_id}/blind-spots/batch")
async def act_blind_spots_batch(request: Request, task_id: str, body: BlindSpotBatchBody) -> dict:
    """批量处置盲区（全选后一键忽略 / 说明 / 转测试点 / 转待确认 / 重开）：逐条套用单条规则，
    已处置或校验不通过的条目跳过并带原因返回，其余生效；一次落盘。"""
    from app.tasks.blind_spots import ACTIONS, blind_spot_entities, find_blind_spot

    if body.action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"不支持的处置动作: {body.action}")
    ids = list(dict.fromkeys(i for i in body.ids if i))
    if not ids:
        raise HTTPException(status_code=400, detail="请先勾选盲区")
    perm = "point.edit" if body.action in ("to_point", "to_question") else "point.review"
    store = request.app.state.tasks
    record = _task(request, task_id, perm)
    operator = _operator(request)
    applied, skipped = [], []
    # 转测试点时每条用自己的原文做测试点描述（point 字段只对单条有意义）
    per_item = body.model_copy(update={"point": ""}) if body.action == "to_point" else body
    for bs_id in ids:
        entity = find_blind_spot(record, bs_id)
        if entity is None:
            skipped.append({"id": bs_id, "reason": "盲区不存在"})
            continue
        try:
            updated, _ = _apply_blind_spot_action(request, record, entity, per_item, operator)
        except HTTPException as e:
            skipped.append({"id": bs_id, "text": entity["text"], "reason": str(e.detail)})
            continue
        applied.append(updated)
    request.state.audit_detail = f"{body.action} 批量 {len(applied)} 条，跳过 {len(skipped)}"
    if applied:
        store.save(record)
    return {"task_id": task_id, "applied": applied, "skipped": skipped, "blind_spots": blind_spot_entities(record)}


@router.post("/api/v1/tasks/{task_id}/blind-spots/{bs_id}")
async def act_blind_spot(request: Request, task_id: str, bs_id: str, body: BlindSpotActionBody) -> dict:
    """盲区闭环处置：转需求待确认事项 / 转测试点 / 标记需求已说明 / 忽略 / 重开。

    盲区本身只是 AI 的提示；是否真是盲区、该去哪里由人工决定并留痕：
    - to_question：写入任务来源需求的待确认事项（must 级会阻塞该需求后续发起设计，suggest 级可带假设继续）；
    - to_point：以待审核测试点追加到拆解结果（来源「盲区转入」），进入正常的测试点审核与生成；
    - explain：需求其他地方已经说明，不是盲区（note 记原文出处）；ignore：与本次无关；reopen：撤回处置。
    """
    from app.tasks.blind_spots import ACTIONS, blind_spot_entities, find_blind_spot

    if body.action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"不支持的处置动作: {body.action}")
    perm = "point.edit" if body.action in ("to_point", "to_question") else "point.review"
    store = request.app.state.tasks
    record = _task(request, task_id, perm)
    entity = find_blind_spot(record, bs_id)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"盲区不存在: {bs_id}")
    request.state.audit_detail = f"{body.action} {entity['text'][:40]}"
    updated, extra = _apply_blind_spot_action(request, record, entity, body, _operator(request))
    store.save(record)
    return {"task_id": task_id, "blind_spot": updated, "blind_spots": blind_spot_entities(record), **extra}


class ManualPointsBody(BaseModel):
    text: str                      # 每行一条，支持「模块|测试点」
    module: str = ""               # 未写模块时的默认模块（空则「未分组」）


@router.post("/api/v1/tasks/{task_id}/points/manual-batch")
async def add_manual_points_batch(request: Request, task_id: str, body: ManualPointsBody) -> dict:
    """人工测试点批量录入（人工 vs AI 对比用）：不做相似跳过——与 AI 相同的点正是要统计的一致项。"""
    from app.tasks.points import add_points, parse_manual_points

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.edit")
    additions = parse_manual_points(body.text, body.module.strip())
    if not additions:
        raise HTTPException(status_code=400, detail="没有识别到测试点：每行一条，可写成「模块|测试点」")
    added = add_points(modules, additions, source="manual", seq_floor=tp_seq_of(record.analysis), skip_similar=False)
    bump_tp_seq(record.analysis)
    record.point_compare = None  # 人工集合变了，旧对比报告作废
    store.save(record)
    return {"task_id": task_id, "added": added, "test_points": modules}


@router.post("/api/v1/tasks/{task_id}/points/compare")
async def compare_points(request: Request, task_id: str) -> dict:
    """人工编写测试点 vs AI 生成测试点对比：语义逐条匹配，给出一致 / 部分覆盖 / AI 遗漏 / AI 额外发现与覆盖率。"""
    from app.agents.quality import run_point_compare

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    from app.tasks.points import iter_points
    if not any(p.get("source") == "manual" for _, p in iter_points(modules)):
        raise HTTPException(status_code=409, detail="还没有人工编写的测试点，请先录入（手工新增或批量录入）再对比")
    ctx = record.context or {}
    try:
        report = await run_point_compare(request.app.state.llm, ctx.get("requirement", ""), modules, ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    report["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report["by"] = _operator(request)
    record.point_compare = report
    store.save(record)
    return {"task_id": task_id, "point_compare": report}


class DupPairActionBody(BaseModel):
    action: str        # ignore（人工判定不重复 / 无需处理）/ reopen
    note: str = ""


@router.post("/api/v1/tasks/{task_id}/points/ai-review")
async def ai_review_points(request: Request, task_id: str) -> dict:
    """测试点独立评审：按章节分批逐条挑硬伤（合写 / 不可验证 / 数值改写 / ref 对不上 / UI 外观 / 超出需求 / 维度不符），
    意见标到待审核的条目上，不改动测试点；人通过 / 驳回 / 修改后意见撤掉。拆解时默认已自动跑过（配置 point_review）。"""
    from app.agents.quality import run_point_review
    from app.tasks.points import apply_ai_review

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    ctx = record.context or {}
    try:
        rv = await run_point_review(request.app.state.llm, ctx.get("requirement", ""), modules, ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    n = apply_ai_review(modules, rv["issues"])
    record.point_review = {"issues": len(rv["issues"]), "reviewed": rv["reviewed"], "batches": rv["batches"],
                           "failed": rv["failed"], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    store.save(record)
    return {"task_id": task_id, "issues": rv["issues"], "marked": n, "reviewed": rv["reviewed"], "batches": rv["batches"],
            "failed": rv["failed"], "test_points": modules}


@router.post("/api/v1/tasks/{task_id}/cases/dup-check")
async def dup_check_cases(request: Request, task_id: str) -> dict:
    """用例重复检查：文字初筛（标题 + 前置 + 步骤 + 预期）+ AI 语义裁判（重复 / 可合并 / 不重复）；AI 不删除，人工处置。"""
    from app.agents.quality import run_case_dup_judge
    from app.tasks.points import case_duplicate_candidates, dup_pair_entities

    store = request.app.state.tasks
    record = _task(request, task_id, "case.ai")
    cases = (record.result or {}).get("cases") or []
    if not cases:
        raise HTTPException(status_code=409, detail="任务没有用例")
    _ai_ctx(request, record)
    ctx = record.context or {}
    pairs = case_duplicate_candidates(cases)
    try:
        judged = await run_case_dup_judge(request.app.state.llm, ctx.get("requirement", ""), pairs, cases, ctx.get("model")) if pairs else []
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    # 导入时按标题相同标出的「需人工处理」不由 AI 复核结果覆盖：这次没判到的原样留着，人工处置后才算完
    judged_keys = {frozenset((p.get("a_uid"), p.get("b_uid"))) for p in judged}
    alive = {str(c.get("uid")) for c in cases}
    kept = [p for p in ((record.dup_report or {}).get("cases") or [])
            if p.get("source") == "import" and p.get("a_uid") in alive and p.get("b_uid") in alive
            and frozenset((p.get("a_uid"), p.get("b_uid"))) not in judged_keys]
    judged = [*judged, *kept]
    record.dup_report = {**(record.dup_report or {"points": [], "resolved": []}), "cases": judged}
    store.save(record)
    return {"task_id": task_id, "candidates": len(pairs), "duplicates": judged, "case_dup_pairs": dup_pair_entities(record, "cases")}


@router.post("/api/v1/tasks/{task_id}/cases/dup-pairs/{key}")
async def act_case_dup_pair(request: Request, task_id: str, key: str, body: DupPairActionBody) -> dict:
    """用例疑似重复对的人工处置：忽略（判定不重复 / 都保留）/ 重开。删除其中一条走用例删除，该组自动变为已处置。"""
    from app.tasks.points import dup_pair_entities, record_dup_pair_action

    store = request.app.state.tasks
    record = _task(request, task_id, "case.review")
    if not any(e["key"] == key for e in dup_pair_entities(record, "cases")):
        raise HTTPException(status_code=404, detail=f"重复对不存在: {key}")
    try:
        updated = record_dup_pair_action(record, key, body.action, _operator(request), body.note, kind="cases")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    store.save(record)
    return {"task_id": task_id, "dup_pair": updated, "case_dup_pairs": dup_pair_entities(record, "cases")}


@router.post("/api/v1/tasks/{task_id}/points/dup-check")
async def dup_check_points(request: Request, task_id: str) -> dict:
    """重复检查（需求十一~十三）：文字初筛 + 语义复核；AI 不删除，人工决定处置。"""
    from app.agents.quality import run_dup_judge
    from app.tasks.points import duplicate_candidates

    store = request.app.state.tasks
    record, modules = _points_record(request, task_id, "point.ai")
    _ai_ctx(request, record)
    ctx = record.context or {}
    pairs = duplicate_candidates(modules)
    try:
        judged = await run_dup_judge(request.app.state.llm, ctx.get("requirement", ""), pairs, ctx.get("model"))
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    record.dup_report = {"points": judged, "resolved": (record.dup_report or {}).get("resolved", [])}
    store.save(record)
    from app.tasks.points import dup_pair_entities
    return {"task_id": task_id, "duplicates": judged, "dup_pairs": dup_pair_entities(record)}


class DupPairBatchBody(DupPairActionBody):
    keys: list[str]


@router.post("/api/v1/tasks/{task_id}/points/dup-pairs/batch")
async def act_dup_pairs_batch(request: Request, task_id: str, body: DupPairBatchBody) -> dict:
    """批量忽略 / 重开疑似重复对：逐条套用单条规则，不满足的跳过并带原因返回；一次落盘。"""
    from app.tasks.points import dup_pair_entities, record_dup_pair_action

    keys = list(dict.fromkeys(k for k in body.keys if k))
    if not keys:
        raise HTTPException(status_code=400, detail="请先勾选重复对")
    store = request.app.state.tasks
    record = _task(request, task_id, "point.review")
    by_key = {e["key"]: e for e in dup_pair_entities(record)}
    applied, skipped = [], []
    for key in keys:
        entity = by_key.get(key)
        if entity is None:
            skipped.append({"key": key, "reason": "疑似重复对不存在"})
        elif body.action == "ignore" and entity["status"] != "open":
            skipped.append({"key": key, "reason": f"已处置（{entity['status']}）"})
        elif body.action == "reopen" and entity["status"] == "resolved":
            skipped.append({"key": key, "reason": "测试点已删除，无法重开"})
        else:
            try:
                applied.append(record_dup_pair_action(record, key, body.action, _operator(request), body.note))
            except ValueError as e:
                skipped.append({"key": key, "reason": str(e)})
    request.state.audit_detail = f"{body.action} 批量 {len(applied)} 组，跳过 {len(skipped)}"
    if applied:
        store.save(record)
    return {"task_id": task_id, "applied": applied, "skipped": skipped, "dup_pairs": dup_pair_entities(record)}


@router.post("/api/v1/tasks/{task_id}/points/dup-pairs/{key}")
async def act_dup_pair(request: Request, task_id: str, key: str, body: DupPairActionBody) -> dict:
    """疑似重复测试点对的处置留痕：忽略 / 重开（删除某一条走测试点删除，删除后该对自动变为已处置）。"""
    from app.tasks.points import dup_pair_entities, record_dup_pair_action

    store = request.app.state.tasks
    record = _task(request, task_id, "point.review")
    entity = next((e for e in dup_pair_entities(record) if e["key"] == key), None)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"疑似重复对不存在: {key}")
    if body.action == "ignore" and entity["status"] != "open":
        raise HTTPException(status_code=409, detail=f"该重复对已处置（{entity['status']}）")
    if body.action == "reopen" and entity["status"] == "resolved":
        raise HTTPException(status_code=409, detail="测试点已删除，该重复对无法重开")
    try:
        updated = record_dup_pair_action(record, key, body.action, _operator(request), body.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = f"{body.action} {entity['a']} ≈ {entity['b']}"
    store.save(record)
    return {"task_id": task_id, "dup_pair": updated, "dup_pairs": dup_pair_entities(record)}


# ---- 用例定点修改（需求三十~三十四/五十五）----


@router.post("/api/v1/tasks/{task_id}/cases/fix")
async def fix_cases(request: Request, task_id: str) -> dict:  # noqa: D401
    """AI 定点修改被驳回用例（完整需求 9.4）：只输入被驳回用例+结构化驳回信息；
    锁定用例确定性保护；产出**修改提案**，经 /fix/confirm 接受后才落地。"""
    from app.agents.quality import run_case_fix
    from app.versions import case_entities, ensure_versions

    store = request.app.state.tasks
    record = _task(request, task_id, "case.ai")
    _ai_ctx(request, record)
    if record.status != "completed" or not (record.result or {}).get("cases"):
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，无可修改的用例结果")
    if record.pending_fix:
        raise HTTPException(status_code=409, detail="存在待确认的 AI 修改提案，请先接受/拒绝后再发起新修改")
    if not any(s.get("status") == "rejected" for s in record.case_reviews.values()):
        raise HTTPException(status_code=409, detail="没有被驳回的用例，无需修改")
    operator = _operator(request)
    ensure_versions(task_id, "case", case_entities(record.result["cases"]),
                    by=record.created_by)  # 存量打底
    ctx = record.context or {}
    template = request.app.state.templates.get(ctx.get("template_id"))
    try:
        outcome = await run_case_fix(
            request.app.state.llm,
            ctx.get("requirement", ""),
            record.result["cases"],
            record.case_reviews,
            template,
            ctx.get("model"),
        )
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    if not outcome["proposals"]:
        reasons = "；".join(f"{x.get('case_id')}：{x.get('problem')}" for x in outcome.get("invalid", [])[:3])
        return {"task_id": task_id, "pending_fix": None, "invalid": outcome.get("invalid", []),
                "message": "AI 未产出有效修改提案" + (f"（{reasons}）" if reasons else "")}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.pending_fix = {"kind": "cases", "at": now, "by": operator,
                          "proposals": outcome["proposals"], "invalid": outcome.get("invalid", []),
                          "model_name": outcome.get("model_name")}
    store.save(record)
    logger.info("任务 {} 用例定点修改：产出提案 {} 条（待确认）", task_id, len(outcome["proposals"]))
    return {"task_id": task_id, "pending_fix": record.pending_fix}


class FixDecision(BaseModel):
    proposal_id: str
    decision: str  # accept / reject


class FixConfirmBody(BaseModel):
    decisions: list[FixDecision] = []
    accept_all: bool = False


@router.post("/api/v1/tasks/{task_id}/fix/confirm")
async def confirm_fix(request: Request, task_id: str, body: FixConfirmBody) -> dict:
    """确认 AI 修改提案（完整需求 7.3/9.4 确认流）。

    接受项落地：记 ai_fix 版本、实体回待评审重新提交；未接受项一律视为拒绝丢弃
    （被驳回状态保留，可继续 AI 优化或人工编辑）。
    """
    from app.agents import GenerationResult
    from app.agents.quality import apply_case_proposals, apply_point_proposals
    from app.tasks.points import find_point
    from app.versions import ensure_versions, point_entities, record_version

    store = request.app.state.tasks
    record = _task(request, task_id, "case.edit")
    pf = record.pending_fix
    if not pf:
        raise HTTPException(status_code=409, detail="没有待确认的 AI 修改提案")
    decided = {d.proposal_id: d.decision for d in body.decisions}
    accepted = [p for p in pf["proposals"]
                if body.accept_all or decided.get(p["proposal_id"]) == "accept"]
    rejected_count = len(pf["proposals"]) - len(accepted)
    if any(p.get("action") == "delete" for p in accepted):
        _require_delete(request)
    operator = _operator(request)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.pending_fix = None
    try:
        return await _apply_fix_confirm(request, store, record, task_id, pf, accepted, rejected_count, operator, now)
    except HTTPException:
        record.pending_fix = pf  # 校验失败：提案保留，不丢
        raise


async def _apply_fix_confirm(request, store, record, task_id, pf, accepted, rejected_count, operator, now) -> dict:
    from app.agents import GenerationResult
    from app.agents.quality import apply_case_proposals, apply_point_proposals
    from app.tasks.points import find_point
    from app.versions import ensure_versions, point_entities, record_version

    if not accepted:
        record.fix_log.append({"kind": pf["kind"], "at": now, "by": operator, "diff": [],
                               "rejected_proposals": rejected_count})
        store.save(record)
        logger.info("任务 {} AI 修改提案全部拒绝（{} 条）", task_id, rejected_count)
        return {"task_id": task_id, "applied": 0, "rejected": rejected_count}

    from app.recycle import add_to_bin

    if pf["kind"] == "points":
        modules = (record.analysis or {}).get("test_points")
        if not modules:
            raise HTTPException(status_code=409, detail="任务无测试点拆解结果")
        # 接受的删除提案：应用前把完整快照移入回收站（需求 14.4）
        for p in accepted:
            if p.get("action") == "delete" and p.get("tp_id"):
                found = find_point(modules, p["tp_id"])
                if found is not None:
                    add_to_bin(task_id, "point", p["tp_id"], str(found[1].get("point", "")),
                               {"point": dict(found[1]), "module": found[0].get("module", "")},
                               by=operator)
        outcome = apply_point_proposals(modules, accepted, seq_floor=tp_seq_of(record.analysis))
        bump_tp_seq(record.analysis)
        # 版本历史：接受的修改记 ai_fix；拆分/新增的新点以 ai_fix 入册首版
        for d in outcome["diff"]:
            if d.get("action") == "modify":
                found = find_point(modules, d["tp_id"])
                if found is not None:
                    record_version(task_id, "point", d["tp_id"], "ai_fix", dict(found[1]),
                                   by=operator, reason=d.get("comment") or "AI 定点修改")
        ensure_versions(task_id, "point", point_entities(modules),
                        by=operator, source="ai_fix", reason="AI 拆分/新增")
        record.fix_log.append({"kind": "points", "at": now, "by": operator, "diff": outcome["diff"],
                               "added": outcome["added"], "rejected_proposals": rejected_count})
        store.save(record)
        logger.info("任务 {} 测试点提案确认：应用 {} 条 / 拒绝 {} 条", task_id, len(accepted), rejected_count)
        return {"task_id": task_id, "applied": len(accepted), "rejected": rejected_count,
                "diff": outcome["diff"], "added": outcome["added"], "test_points": modules}

    # kind == cases
    for p in accepted:  # 接受的删除提案：快照入回收站（需求 14.4）
        if p.get("action") == "delete" and p.get("uid"):
            add_to_bin(task_id, "case", p["uid"],
                       f"{p.get('case_id', '')} {(p.get('before') or {}).get('title', '')}",
                       {"case": {**(p.get("before") or {}), "uid": p["uid"]},
                        "review": dict(record.case_reviews.get(p["uid"]) or {})},
                       by=operator)
    merged = apply_case_proposals(list(record.result["cases"]), accepted, record.case_reviews)
    modified_ids = {p["case_id"] for p in accepted if p["action"] == "modify"}
    for c in merged["cases"]:
        if str(c.get("case_id")) in modified_ids and c.get("uid"):
            record_version(task_id, "case", str(c["uid"]), "ai_fix", dict(c),
                           by=operator, reason="AI 定点修改")
    record.fix_log.append({"kind": "cases", "at": now, "by": operator, "diff": merged["diff"],
                           "rejected_proposals": rejected_count})
    result = GenerationResult.model_validate({**record.result, "cases": merged["cases"]})
    template = request.app.state.templates.get((record.context or {}).get("template_id"))
    response = _finalize_task(store, task_id, store.output_dir / task_id, record.sources, result, template)
    response.update(applied=len(accepted), rejected=rejected_count, diff=merged["diff"])
    logger.info("任务 {} 用例提案确认：应用 {} 条 / 拒绝 {} 条", task_id, len(accepted), rejected_count)
    return response


# ---- 版本历史与恢复（完整需求 10 章）----


@router.get("/api/v1/tasks/{task_id}/versions")
async def entity_version_chain(request: Request, task_id: str, kind: str, entity_id: str) -> dict:
    """某测试点/用例的完整版本链：版本、来源、修改人、时间、原因、字段差异。"""
    from app.versions import list_versions

    if kind not in ("point", "case"):
        raise HTTPException(status_code=400, detail="kind 须为 point 或 case")
    _task(request, task_id, "case.view")
    return {"task_id": task_id, "kind": kind, "entity_id": entity_id,
            "versions": list_versions(task_id, kind, entity_id)}


class VersionRestoreBody(BaseModel):
    kind: str        # point / case
    entity_id: str   # point: tp_id；case: uid
    version_no: int


@router.post("/api/v1/tasks/{task_id}/versions/restore")
async def restore_entity_version(request: Request, task_id: str, body: VersionRestoreBody) -> dict:
    """恢复历史版本（需求 10.1）：不覆盖历史——基于所选版本追加 manual 新版，实体回到待评审。"""
    from app.agents import GenerationResult
    from app.tasks.points import clear_reject_fields, coarse_warnings, find_point
    from app.templates import TestCase
    from app.versions import get_version, record_version

    store = request.app.state.tasks
    record = _task(request, task_id, "case.edit")
    content = get_version(task_id, body.kind, body.entity_id, body.version_no)
    if content is None:
        raise HTTPException(status_code=404, detail=f"版本不存在: {body.kind} {body.entity_id} v{body.version_no}")
    operator = _operator(request)
    reason = f"恢复自 v{body.version_no}"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if body.kind == "point":
        modules = (record.analysis or {}).get("test_points") or []
        found = find_point(modules, body.entity_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"测试点不存在: {body.entity_id}")
        _, point = found
        point["point"] = str(content.get("point", ""))
        point["dimension"] = str(content.get("dimension", ""))
        point["status"], point["locked"] = "pending", False
        point["version"] = int(point.get("version", 1)) + 1
        clear_reject_fields(point)
        point["warnings"] = coarse_warnings(point["point"])
        version_no = record_version(task_id, "point", body.entity_id, "manual", dict(point),
                                    by=operator, reason=reason)
        record.point_review_log.append(
            {"tp_id": body.entity_id, "action": "restore", "comment": reason, "at": now, "by": operator})
        store.save(record)
        logger.info("任务 {} 测试点 {} 恢复自 v{}（新版本 v{}）", task_id, body.entity_id, body.version_no, version_no)
        return {"task_id": task_id, "kind": "point", "entity_id": body.entity_id,
                "version_no": version_no, "test_points": modules}

    if body.kind != "case":
        raise HTTPException(status_code=400, detail="kind 须为 point 或 case")
    cases = list((record.result or {}).get("cases") or [])
    idx = next((i for i, c in enumerate(cases) if str(c.get("uid")) == body.entity_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"用例不存在: {body.entity_id}")
    origin = cases[idx]
    restored = dict(origin)
    for field in ("module", "title", "priority", "precondition", "steps", "keywords", "remark", "extras"):
        if field in content:
            restored[field] = content[field]
    try:  # 历史内容按当前用例规范校验（case_id/uid 保持现值，编号不回退）
        restored = TestCase.model_validate({**restored, "uid": origin.get("uid")}).model_dump()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"历史版本内容不合法: {e}")
    restored["version"] = int(origin.get("version", 1)) + 1
    cases[idx] = restored
    state = record.case_reviews.setdefault(
        body.entity_id, {"status": "pending", "comment": "", "reject_count": 0, "locked": False})
    state.update(status="pending", locked=False)
    clear_reject_fields(state)
    state.update(fields=[], steps=[])
    version_no = record_version(task_id, "case", body.entity_id, "manual", restored,
                                by=operator, reason=reason)
    record.review_log.append(
        {"case_id": restored.get("case_id"), "action": "restore", "comment": reason, "at": now, "by": operator})
    result = GenerationResult.model_validate({**record.result, "cases": cases})
    response = _finalize_task(store, task_id, store.output_dir / task_id, record.sources, result,
                              request.app.state.templates.get((record.context or {}).get("template_id")))
    response["restored"] = {"kind": "case", "entity_id": body.entity_id, "version_no": version_no}
    logger.info("任务 {} 用例 {} 恢复自 v{}（新版本 v{}）", task_id, restored.get("case_id"), body.version_no, version_no)
    return response


# ---- 回收站（完整需求 14.4）----


@router.get("/api/v1/tasks/{task_id}/recycle-bin")
async def recycle_bin_list(request: Request, task_id: str) -> dict:
    """任务回收站：被删除的测试点/用例（deleted_by / deleted_at 留痕）。"""
    from app.recycle import list_bin

    _task(request, task_id, "case.view")
    return {"task_id": task_id, "items": list_bin(task_id)}


class RecycleRestoreBody(BaseModel):
    item_id: int


@router.post("/api/v1/tasks/{task_id}/recycle-bin/restore")
async def recycle_bin_restore(request: Request, task_id: str, body: RecycleRestoreBody) -> dict:
    """从回收站恢复：放回原任务并回到待评审，记 manual 版本；回收站条目移除。"""
    from app.agents import GenerationResult
    from app.recycle import get_item, purge
    from app.tasks.points import find_point
    from app.versions import record_version

    store = request.app.state.tasks
    record = _task(request, task_id, "case.edit")
    item = get_item(task_id, body.item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"回收站条目不存在: {body.item_id}")
    operator = _operator(request)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if item["kind"] == "point":
        modules = (record.analysis or {}).get("test_points")
        if modules is None:
            raise HTTPException(status_code=409, detail="任务无测试点拆解结果")
        if find_point(modules, item["entity_id"]) is not None:
            raise HTTPException(status_code=409, detail=f"测试点 {item['entity_id']} 已存在，无法恢复")
        point = dict(item["payload"]["point"])
        point.update(status="pending", locked=False,
                     version=int(point.get("version", 1)) + 1)
        module = item["payload"].get("module") or "未分组"
        entry = next((e for e in modules if e["module"] == module), None)
        if entry is None:
            entry = {"module": module, "points": []}
            modules.append(entry)
        entry["points"].append(point)
        record_version(task_id, "point", item["entity_id"], "manual", dict(point),
                       by=operator, reason="从回收站恢复")
        record.point_review_log.append(
            {"tp_id": item["entity_id"], "action": "restore_bin", "comment": "从回收站恢复",
             "at": now, "by": operator})
        store.save(record)
        purge(task_id, body.item_id)
        return {"task_id": task_id, "restored": item["entity_id"], "test_points": modules}

    # kind == case
    cases = list((record.result or {}).get("cases") or [])
    if any(str(c.get("uid")) == item["entity_id"] for c in cases):
        raise HTTPException(status_code=409, detail="该用例已存在，无法恢复")
    case = dict(item["payload"]["case"])
    case["uid"] = item["entity_id"]
    if any(str(c.get("case_id")) == str(case.get("case_id")) for c in cases):
        # 编号已被复用（删除后重排）：按所在模块顺延新编号
        module = str(case.get("module", ""))
        seqs = [int(m.group(2)) for c in cases
                if (m := re.match(r"^(.*?)(\d+)\s*$", str(c.get("case_id", ""))))
                and str(c.get("module", "")) == module]
        prefix = re.match(r"^(.*?)(\d+)\s*$", str(case.get("case_id", "")))
        case["case_id"] = f"{prefix.group(1) if prefix else f'TC-{module}-'}{(max(seqs) if seqs else 0) + 1:03d}"
    case["version"] = int(case.get("version", 1)) + 1
    cases.append(case)
    record.case_reviews[item["entity_id"]] = {
        "status": "pending", "comment": "", "reject_count": 0, "locked": False}
    record_version(task_id, "case", item["entity_id"], "manual", case,
                   by=operator, reason="从回收站恢复")
    record.review_log.append(
        {"case_id": case.get("case_id"), "action": "restore_bin", "comment": "从回收站恢复",
         "at": now, "by": operator})
    result = GenerationResult.model_validate({**record.result, "cases": cases})
    response = _finalize_task(store, task_id, store.output_dir / task_id, record.sources, result,
                              request.app.state.templates.get((record.context or {}).get("template_id")))
    purge(task_id, body.item_id)
    response["restored"] = case.get("case_id")
    return response


@router.get("/api/v1/recycle-bin")
async def recycle_bin_by_project(request: Request, project: str) -> dict:
    """项目回收站：聚合项目下全部任务的逻辑删除条目（恢复/永久删除仍走任务级接口）。"""
    from app.recycle import list_bin_for_tasks

    _require_project(request, project, "case.view")
    from app.reports import UNASSIGNED as _UN
    task_ids = [
        r.task_id for r in request.app.state.tasks.list(limit=100000, project=None if project == _UN else project)
        if project != _UN or not (r.context or {}).get("project")
    ]
    return {"project": project, "items": list_bin_for_tasks(task_ids)}


@router.delete("/api/v1/tasks/{task_id}/recycle-bin/{item_id}")
async def recycle_bin_purge(request: Request, task_id: str, item_id: int) -> dict:
    """管理员永久删除：从回收站抹掉快照（版本历史仍留档）。"""
    from app.recycle import purge

    user = getattr(request.state, "user", None)
    if user is not None and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可永久删除")
    _task(request, task_id, "case.view")
    if not purge(task_id, item_id):
        raise HTTPException(status_code=404, detail=f"回收站条目不存在: {item_id}")
    logger.info("任务 {} 回收站条目 {} 已被 {} 永久删除", task_id, item_id, _operator(request))
    return {"task_id": task_id, "purged": item_id}


# ---- 需求变更差异分析（需求四十~四十五）----


class RequirementDiffBody(BaseModel):
    new_requirement: str


@router.post("/api/v1/tasks/{task_id}/requirement-diff")
async def requirement_diff(request: Request, task_id: str, body: RequirementDiffBody) -> dict:
    """需求变更差异分析：识别变化类型（文案/规则/新增/删除），标记受影响测试点与用例。

    只分析不改动；删除类需求对应资产仅标记受影响，由人工决定保留/作废（需求四十五）。
    """
    from app.agents.quality import run_requirement_diff

    store = request.app.state.tasks
    record = _task(request, task_id, "point.ai")
    _ai_ctx(request, record)
    if not body.new_requirement.strip():
        raise HTTPException(status_code=400, detail="新版需求内容不能为空")
    ctx = record.context or {}
    modules = (record.analysis or {}).get("test_points", [])
    cases = (record.result or {}).get("cases", [])
    try:
        diff = await run_requirement_diff(
            request.app.state.llm, ctx.get("requirement", ""), body.new_requirement,
            modules, cases, ctx.get("model"),
        )
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    record.requirement_diff = {
        **diff,
        "new_requirement": body.new_requirement,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "applied": False,
    }
    store.save(record)
    return {"task_id": task_id, **diff}


@router.post("/api/v1/tasks/{task_id}/requirement-diff/apply")
async def apply_requirement_diff(request: Request, task_id: str) -> dict:
    """应用最小范围更新（需求四十三/四十四）：只修改受影响用例，新增需求只生成新增内容。

    受影响用例走定点修正创建新版本（原版本留痕于 Diff）；未受影响资产不动；
    删除类变更不自动删除任何资产。更新后的用例回到待审核状态。
    """
    from app.agents.quality import merge_case_fix
    from app.agents import GenerationResult
    from app.agents.graph import _chat_json

    store = request.app.state.tasks
    record = _task(request, task_id, "point.review")
    _ai_ctx(request, record)
    rdiff = record.requirement_diff
    if not rdiff:
        raise HTTPException(status_code=409, detail="请先执行需求差异分析")
    if rdiff.get("applied"):
        raise HTTPException(status_code=409, detail="该需求变更已应用，请重新执行差异分析后再应用")
    ctx = record.context or {}
    cases: list[dict] = (record.result or {}).get("cases", [])
    template = request.app.state.templates.get(ctx.get("template_id"))
    affected_ids = {
        cid for ch in rdiff.get("changes", [])
        if ch.get("type") not in ("删除", "无变化")
        for cid in ch.get("affected_cases", [])
    }
    new_req = rdiff.get("new_requirement", "")
    instructions = [
        {"变更": ch.get("description", ""), "类型": ch.get("type", ""),
         "受影响用例": ch.get("affected_cases", []), "处理建议": ch.get("action_hint", "")}
        for ch in rdiff.get("changes", []) if ch.get("type") not in ("删除", "无变化")
    ]
    diff_out: list[dict] = []
    if affected_ids or rdiff.get("new_requirements"):
        import json as _json

        affected = [c for c in cases if str(c.get("case_id")) in affected_ids]
        payload = {
            "新版需求": new_req,
            "变更清单": instructions,
            "新增需求": rdiff.get("new_requirements", []),
            "受影响用例": [{k: v for k, v in c.items() if k != "uid"} for c in affected],
        }
        system = prompt_text("case_fix").format(template_spec=(template.prompt_spec() if template else ""))
        try:
            data, _ = await _chat_json(request.app.state.llm, [
                {"role": "system", "content": system},
                {"role": "user", "content": (
                    "需求发生变更，请按新版需求**只更新下列受影响用例**（创建新版本），"
                    "并为「新增需求」生成新用例；其余用例系统已锁定不可改动。\n\n"
                    + _json.dumps(payload, ensure_ascii=False, indent=1)
                )},
            ], ctx.get("model"))
        except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
            raise HTTPException(status_code=502, detail=str(e))
        outcome = merge_case_fix(cases, data, affected_ids, record.case_reviews)
        cases = outcome["cases"]
        diff_out = outcome["diff"]
    # 删除类变更：仅标记受影响，人工决定（需求四十五）
    removed_marks = [
        {"type": "删除", "description": ch.get("description", ""),
         "affected_cases": ch.get("affected_cases", []), "note": "仅标记受影响，请人工决定保留/作废"}
        for ch in rdiff.get("changes", []) if ch.get("type") == "删除"
    ]
    # 需求基线更新为新版，后续修订/定点修改以新版为准
    ctx["requirement"] = new_req or ctx.get("requirement", "")
    record.context = ctx
    rdiff["applied"] = True
    rdiff["applied_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record.fix_log.append({"kind": "requirement_change", "at": rdiff["applied_at"], "diff": diff_out})
    result = GenerationResult.model_validate({**record.result, "cases": cases})
    task_dir = store.output_dir / task_id
    response = _finalize_task(store, task_id, task_dir, record.sources, result, template)
    response["diff"] = diff_out
    response["removed_marks"] = removed_marks
    logger.info("任务 {} 需求变更最小范围更新：改动 {} 条 / 删除标记 {} 组", task_id, len(diff_out), len(removed_marks))
    return response


# ---- 用例执行（执行轮次 + 执行记录留痕）----

EXEC_STATUSES = ("pass", "fail", "blocked", "skipped")


def _exec_task(request: Request, task_id: str):
    record = _task(request, task_id, "exec.run")
    if record.exec_migrated_to:
        raise HTTPException(
            status_code=409,
            detail=f"该任务的执行已迁移至测试计划（{record.exec_migrated_to}），请在测试计划中执行",
        )
    if record.status != "completed" or not (record.result or {}).get("cases"):
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，无可执行的用例")
    return record


def _exec_run(record, run_id: str) -> dict:
    run = next((r for r in record.executions if r["run_id"] == run_id), None)
    if run is None:
        raise HTTPException(status_code=404, detail=f"执行轮次不存在: {run_id}")
    return run


def _run_summary(record, run: dict) -> dict:
    total = len((record.result or {}).get("cases", []))
    counts = {s: 0 for s in EXEC_STATUSES}
    for r in run["results"].values():
        if r["status"] in counts:
            counts[r["status"]] += 1
    executed = sum(counts.values())
    return {
        **counts, "executed": executed, "total": total,
        "pass_rate": round(counts["pass"] / executed, 3) if executed else None,
    }


class ExecRunBody(BaseModel):
    name: str | None = None


@router.post("/api/v1/tasks/{task_id}/executions")
async def create_execution_run(request: Request, task_id: str, body: ExecRunBody | None = None) -> dict:
    """新建执行轮次：一次完整的用例执行（冒烟/回归各开一轮，记录互不覆盖）。"""
    import uuid

    store = request.app.state.tasks
    record = _exec_task(request, task_id)
    if any(not r.get("finished_at") for r in record.executions):
        raise HTTPException(status_code=409, detail="存在未结束的执行轮次，请先结束后再新建")
    run = {
        "run_id": uuid.uuid4().hex[:8],
        "name": ((body.name if body else None) or f"第 {len(record.executions) + 1} 轮执行").strip(),
        "by": _operator(request),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "finished_at": None,
        "results": {},  # case_uid -> {case_id, title, status, note, by, at}
    }
    record.executions.append(run)
    store.save(record)
    logger.info("任务 {} 新建执行轮次 {}（{}）", task_id, run["run_id"], run["name"])
    return {**run, "summary": _run_summary(record, run)}


class ExecResultItem(BaseModel):
    case_id: str
    status: str  # pass / fail / blocked / skipped
    note: str = ""  # 失败原因 / 缺陷号 / 阻塞说明


class ExecResultsBody(BaseModel):
    items: list[ExecResultItem]


@router.post("/api/v1/tasks/{task_id}/executions/{run_id}/results")
async def record_execution_results(
    request: Request, task_id: str, run_id: str, body: ExecResultsBody
) -> dict:
    """记录执行结果（支持批量）：同轮次内重复执行覆盖并保留历史（history）。"""
    store = request.app.state.tasks
    record = _exec_task(request, task_id)
    run = _exec_run(record, run_id)
    if run.get("finished_at"):
        raise HTTPException(status_code=409, detail="该执行轮次已结束，如需继续执行请新建轮次")
    by_id = {str(c.get("case_id")): c for c in record.result["cases"]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for item in body.items:
        case = by_id.get(item.case_id)
        if case is None:
            raise HTTPException(status_code=400, detail=f"用例不存在: {item.case_id}")
        if item.status not in EXEC_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"未知执行状态: {item.status}（可用 {'/'.join(EXEC_STATUSES)}）",
            )
        if item.status in ("fail", "blocked") and not item.note.strip():
            raise HTTPException(status_code=400, detail=f"{item.case_id} 标记{'失败' if item.status=='fail' else '阻塞'}须填写原因/缺陷号")
        uid = str(case.get("uid") or case.get("case_id"))
        prev = run["results"].get(uid)
        entry = {
            "case_id": item.case_id, "title": case.get("title", ""),
            "status": item.status, "note": item.note.strip(),
            "by": _operator(request), "at": now,
            "history": (prev.get("history", []) + [
                {k: prev[k] for k in ("status", "note", "by", "at")}
            ]) if prev else [],
        }
        run["results"][uid] = entry
    store.save(record)
    summary = _run_summary(record, run)
    logger.info("任务 {} 轮次 {} 记录执行 {} 条（{}）", task_id, run_id, len(body.items), summary)
    return {"run_id": run_id, "summary": summary, "results": run["results"]}


@router.post("/api/v1/tasks/{task_id}/executions/{run_id}/finish")
async def finish_execution_run(request: Request, task_id: str, run_id: str) -> dict:
    """结束执行轮次：定格记录；未执行用例保持未执行状态留痕。"""
    store = request.app.state.tasks
    record = _exec_task(request, task_id)
    run = _exec_run(record, run_id)
    if run.get("finished_at"):
        raise HTTPException(status_code=409, detail="该执行轮次已结束")
    run["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.save(record)
    summary = _run_summary(record, run)
    logger.info("任务 {} 轮次 {} 已结束：{}", task_id, run_id, summary)
    return {"run_id": run_id, "finished_at": run["finished_at"], "summary": summary}


# ---- 测试计划（完整需求 12/13 章 · M4）：计划实体 + 用例快照 + 分配 + 计划执行 ----


def _approved_cases(record) -> list[dict]:
    """任务中「已通过」的用例（12.2：计划只能加入评审通过的正式用例）。"""
    return [
        c for c in (record.result or {}).get("cases", [])
        if (record.case_reviews.get(str(c.get("uid") or "")) or {}).get("status") == "approved"
    ]


def _plan_item_drift(app, item: dict, cache: dict) -> dict | None:
    """计划里的用例是加入时的快照。源用例之后又改过时返回 {state, version, reason}：
    newer = 改过且已重新通过，可同步；pending = 改过但还没重新通过；gone = 源用例已删除。没变返回 None。"""
    tid = item.get("task_id") or ""
    if tid not in cache:
        rec = app.state.tasks.get(tid)
        cache[tid] = (rec, {str(c.get("uid") or ""): c for c in ((rec.result or {}).get("cases") or [])} if rec else {})
    rec, by_uid = cache[tid]
    if rec is None:
        return None   # 任务已不在（迁移 / 删除）：无从比较，不提示
    live = by_uid.get(item.get("uid") or "")
    if live is None:
        return {"state": "gone", "reason": "源用例已删除"}
    snap = item.get("snapshot") or {}
    same = all(live.get(k) == snap.get(k) for k in ("module", "title", "priority", "precondition", "steps", "keywords", "remark", "extras", "hours"))
    if same:
        return None
    ok = (rec.case_reviews.get(item.get("uid") or "") or {}).get("status") == "approved"
    return {"state": "newer" if ok else "pending", "version": live.get("version") or 1,
            "reason": "源用例已更新" if ok else "源用例已修改，还没重新通过审核"}


_SLIM_SNAPSHOT_KEYS = ("keywords", "hours")   # 列表里要用到的：搜索关键词、工时合计


def _plan_view(plan: dict, request: Request | None = None, slim: bool = False) -> dict:
    """slim=True：每条用例的快照只留列表用得到的字段（步骤、前置等大头不带），并标 snapshot_slim；
    完整的一条用 GET /plans/{id}/items/{item_id} 取。上千条用例的计划，完整详情有几 MB。"""
    from app.plans import PLAN_STATUSES, people_summary, plan_summary, run_summary

    items = plan["items"]
    if request is not None:
        cache: dict = {}
        items = [({**i, "drift": d} if (d := _plan_item_drift(request.app, i, cache)) else i) for i in items]
    if slim:
        items = [{**i, "snapshot": {k: v for k in _SLIM_SNAPSHOT_KEYS if (v := (i.get("snapshot") or {}).get(k))},
                  "snapshot_slim": True} for i in items]
    return {
        **plan,
        "items": items,
        "outdated": sum(1 for i in items if (i.get("drift") or {}).get("state") == "newer"),
        "status_label": PLAN_STATUSES.get(plan["status"], plan["status"]),
        "summary": plan_summary(plan),
        "people": people_summary(plan),
        "runs": [{**r, "summary": run_summary(plan, r)} for r in plan["runs"]],
    }


@router.get("/api/v1/plans/my-items")
async def my_plan_items(request: Request, include_done: bool = False) -> dict:
    """我的执行任务（13 章）：跨计划列出分配给我的用例快照及其在当前轮次的结果，可就地执行。

    默认只列未归档计划中"待执行"的条目（当前轮次无结果、或轮次已结束等待新轮次）；
    include_done=true 一并返回本轮已执行的条目。
    """
    me = _operator(request)
    out = []
    for plan in request.app.state.plans.list():
        if plan["status"] == "archived" or not _record_visible(request, plan.get("project")):
            continue
        run = plan["runs"][-1] if plan["runs"] else None
        active = bool(run and not run.get("finished_at"))
        results = (run or {}).get("results") or {}
        for it in plan["items"]:
            if it.get("assignee") != me:
                continue
            res = results.get(it["item_id"])
            if res and not include_done:
                continue
            out.append({
                "plan_id": plan["plan_id"], "plan_name": plan["name"], "project": plan["project"],
                "plan_status": plan["status"], "run_id": run["run_id"] if run else None,
                "run_name": run["name"] if run else None, "run_active": active,
                "item_id": it["item_id"], "case_id": it["case_id"], "title": it["title"],
                "module": it.get("module", ""), "priority": it.get("priority", ""),
                "version_no": it.get("version_no"),   # 快照不带：这一页只列条目，步骤在执行面板里看
                "result": res,
            })
    out.sort(key=lambda x: (not x["run_active"], x["plan_name"], x["module"], x["case_id"]))
    return {"items": out, "pending": sum(1 for x in out if not x["result"]),
            "executed": sum(1 for x in out if x["result"])}


@router.get("/api/v1/plans")
async def list_plans(
    request: Request, project: str | None = None, mine: bool = False,
    task_id: str | None = None, keyword: str | None = None, status: str | None = None,
    owner: str | None = None, page: int = 0, page_size: int = 20, business_line: str = "",
    run_state: str = "",
) -> dict:
    """计划列表（可按项目过滤）；mine=true 只看分配给我的；task_id 只看引用该任务快照的计划。

    查询条件：keyword（名称 / 项目 / 负责人 / 创建人 / 轮次名模糊）、status（计划状态）、owner（负责人精确）、
    run_state（最近执行：none 未执行 / running 执行中 / finished 已结束）。
    分页：page ≥ 1 时返回该页并附 total / pages，page=0（默认）返回全部（任务概览、项目概览等内部调用）。
    status_counts 按筛选前范围（项目 / 产品线 / mine）统计供下拉。
    """
    from app.plans import PLAN_STATUSES, plan_summary

    me = _operator(request)
    if project:
        _require_project(request, project, "plan.view")
    if status and status not in PLAN_STATUSES:
        raise HTTPException(status_code=400, detail=f"未知计划状态: {status}")
    if run_state and run_state not in ("none", "running", "finished"):
        raise HTTPException(status_code=400, detail="run_state 仅支持 none / running / finished")
    kw = (keyword or "").strip().lower()
    out = []
    owners: set[str] = set()
    status_counts: dict[str, int] = {}
    line_projects = _line_projects(request, business_line)
    for plan in request.app.state.plans.list(project=project):
        if line_projects is not None and plan.get("project") not in line_projects:
            continue
        if not _record_visible(request, plan.get("project")):
            continue
        task_items = [i for i in plan["items"] if i["task_id"] == task_id] if task_id else []
        if task_id and not task_items:
            continue
        my_items = [i for i in plan["items"] if i.get("assignee") == me]
        if mine and (not my_items or plan["status"] == "archived"):
            continue
        if plan.get("owner"):
            owners.add(plan["owner"])
        status_counts[plan["status"]] = status_counts.get(plan["status"], 0) + 1
        if status and plan["status"] != status:
            continue
        if owner and plan.get("owner", "") != owner:
            continue
        latest = plan["runs"][-1] if plan["runs"] else None
        state = "none" if latest is None else ("finished" if latest.get("finished_at") else "running")
        if run_state and state != run_state:
            continue
        if kw:
            hay = " ".join(str(x) for x in [plan["name"], plan.get("project", ""), plan.get("owner", ""),
                                             plan.get("created_by", ""), *(r.get("name", "") for r in plan["runs"])] if x).lower()
            if kw not in hay:
                continue
        out.append({
            "task_cases": len(task_items),
            **{k: plan[k] for k in ("plan_id", "name", "project", "owner",
                                    "start_date", "end_date", "status",
                                    "created_by", "created_at")},
            "status_label": PLAN_STATUSES.get(plan["status"], plan["status"]),
            "summary": plan_summary(plan),
            "my_pending": sum(
                1 for i in my_items
                if not latest or latest.get("finished_at")
                or i["item_id"] not in latest["results"]
            ) if my_items else 0,
            "my_items": len(my_items),
        })
    total = len(out)
    if page <= 0:
        return {"plans": out, "total": total, "owners": sorted(owners), "status_counts": status_counts,
                "statuses": PLAN_STATUSES}
    page_size = min(max(1, page_size), 200)
    pages = max(1, -(-total // page_size))
    page = min(max(1, page), pages)
    start = (page - 1) * page_size
    return {
        "plans": out[start:start + page_size], "total": total, "page": page,
        "page_size": page_size, "pages": pages, "owners": sorted(owners),
        "statuses": PLAN_STATUSES, "status_counts": status_counts,
    }


class PlanBody(BaseModel):
    name: str
    project: str
    owner: str = ""
    start_date: str = ""
    end_date: str = ""


@router.post("/api/v1/plans")
async def create_plan(request: Request, body: PlanBody) -> dict:
    from app.plans import PlanError

    if _is_admin(request):
        request.app.state.projects.ensure([body.project], created_by=_operator(request))
    _require_project(request, body.project, "plan.manage")
    try:
        plan = request.app.state.plans.create(
            body.name, body.project, owner=body.owner,
            start_date=body.start_date, end_date=body.end_date,
            created_by=_operator(request),
        )
    except PlanError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.app.state.projects.ensure([plan["project"]], created_by=_operator(request))
    logger.info("测试计划已创建：{}（{} / {}）", plan["plan_id"], plan["name"], plan["project"])
    return _plan_view(plan, request)


@router.get("/api/v1/plans/{plan_id}")
async def get_plan(request: Request, plan_id: str, slim: bool = False) -> dict:
    return _plan_view(_plan(request, plan_id, "plan.view"), request, slim=slim)


@router.get("/api/v1/plans/{plan_id}/items/{item_id}")
async def get_plan_item(request: Request, plan_id: str, item_id: str) -> dict:
    """计划里的一条用例（含完整快照）：计划详情用 slim=true 取时，点开某条再取它。"""
    plan = _plan(request, plan_id, "plan.view")
    item = next((i for i in plan["items"] if i["item_id"] == item_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail=f"计划里没有这条用例: {item_id}")
    drift = _plan_item_drift(request.app, item, {})
    return {**item, "drift": drift} if drift else item


class PlanUpdateBody(BaseModel):
    name: str | None = None
    owner: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    status: str | None = None


@router.put("/api/v1/plans/{plan_id}")
async def update_plan(request: Request, plan_id: str, body: PlanUpdateBody) -> dict:
    from app.plans import PlanError

    _plan(request, plan_id, "plan.manage")
    try:
        plan = request.app.state.plans.update(plan_id, body.model_dump(exclude_none=True))
    except PlanError as e:
        code = 404 if "不存在" in str(e) else 400
        raise HTTPException(status_code=code, detail=str(e))
    return _plan_view(plan, request)


@router.delete("/api/v1/plans/{plan_id}")
async def delete_plan(request: Request, plan_id: str, force: bool = False) -> dict:
    """删除计划（角色须有「删除项目内数据」）。已有执行记录的默认拒绝；force=true 连同执行轮次、结果、附件与报告一并删除，不可恢复。"""
    import shutil

    from app.plans import PlanError

    plan = _plan(request, plan_id, "plan.view")
    _require_perm(request, "data.delete")
    runs = len(plan["runs"])
    results = sum(len(r.get("results") or {}) for r in plan["runs"])
    if any(not r.get("finished_at") for r in plan["runs"]) and force:
        raise HTTPException(status_code=409, detail="计划还有进行中的执行轮次，请先结束本轮再删除")
    try:
        request.app.state.plans.delete(plan_id, force=force)
    except PlanError as e:
        raise HTTPException(status_code=409, detail=f"{e}；确认要连同 {runs} 个执行轮次、{results} 条执行结果一起删除时可强制删除")
    if runs:
        shutil.rmtree(get_settings().outputs_dir / "attachments" / plan_id, ignore_errors=True)
    request.state.audit_detail = f"{plan['name']}（{len(plan['items'])} 条用例" + (f"，连同 {runs} 个执行轮次 {results} 条结果）" if runs else "）")
    logger.info("测试计划已删除：{}（{}，执行轮次 {}）", plan_id, plan["name"], runs)
    return {"deleted": plan_id, "runs": runs, "results": results}


@router.get("/api/v1/plans/{plan_id}/candidates")
async def plan_candidates(
    request: Request, plan_id: str, task_id: str | None = None,
    module: str = "", priority: str = "", keyword: str = "",
) -> dict:
    """可加入计划的用例池：不带 task_id 列出本项目下有已通过用例的任务；带则列用例（含筛选）。"""
    from app.plans import match_case

    plan = _plan(request, plan_id, "plan.view")
    store = request.app.state.tasks
    if not task_id:
        tasks = []
        from app.reports import UNASSIGNED as _UN
        scoped = store.list(limit=100000, project=None if plan["project"] == _UN else plan["project"])
        for r in scoped:
            if plan["project"] == _UN and (r.context or {}).get("project"):
                continue
            approved = _approved_cases(r)
            if approved:
                tasks.append({
                    "task_id": r.task_id,
                    "source": r.sources[0] if r.sources else r.task_id,
                    "created_at": r.created_at, "approved": len(approved),
                })
        return {"tasks": tasks}
    record = _task(request, task_id, "case.view")
    if ((record.context or {}).get("project") or None) != (plan.get("project") or None):
        raise HTTPException(status_code=409, detail="只能选择本项目任务的用例")
    added = {(i["task_id"], i["uid"]) for i in plan["items"]}
    cases = []
    for c in _approved_cases(record):
        if not match_case(c, module=module, priority=priority, keyword=keyword):
            continue
        cases.append({
            "uid": str(c.get("uid") or ""), "case_id": c.get("case_id", ""),
            "version": int(c.get("version", 1) or 1),
            "title": c.get("title", ""), "module": c.get("module", ""),
            "priority": c.get("priority", ""), "keywords": c.get("keywords", ""),
            "added": (task_id, str(c.get("uid") or "")) in added,
        })
    modules = sorted({c.get("module", "") for c in _approved_cases(record)})
    return {"cases": cases, "modules": modules}


class PlanCasesBody(BaseModel):
    task_id: str
    uids: list[str] = []   # 指定加入；为空时按筛选条件全量加入
    module: str = ""
    priority: str = ""
    keyword: str = ""


@router.post("/api/v1/plans/{plan_id}/cases")
async def add_plan_cases(request: Request, plan_id: str, body: PlanCasesBody) -> dict:
    """加入计划即快照（M3 冻结约定「快照引用方式」）：正式用例后续修改不影响计划。"""
    from app.plans import match_case, snapshot_item
    from app.versions import case_entities, ensure_versions, latest_version_no

    plan = _plan(request, plan_id, "plan.manage")
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再加入用例")
    record = _task(request, body.task_id, "case.view")
    if ((record.context or {}).get("project") or None) != (plan.get("project") or None):
        raise HTTPException(status_code=409, detail="只能加入本项目任务的用例")
    approved = {str(c.get("uid") or ""): c for c in _approved_cases(record)}
    if body.uids:
        pool = []
        for uid in body.uids:
            case = approved.get(uid)
            if case is None:
                raise HTTPException(
                    status_code=409,
                    detail=f"用例 {uid} 不是「已通过」状态，只有评审通过的用例才能加入计划",
                )
            pool.append(case)
    else:
        pool = [
            c for c in approved.values()
            if match_case(c, module=body.module, priority=body.priority, keyword=body.keyword)
        ]
    operator = _operator(request)
    # 存量任务打底：无版本记录的用例先补记首版，保证快照有版本可引用
    ensure_versions(record.task_id, "case", case_entities(list(approved.values())),
                    by=record.created_by)
    added_keys = {(i["task_id"], i["uid"]) for i in plan["items"]}
    added = []
    for case in pool:
        uid = str(case.get("uid") or "")
        if (record.task_id, uid) in added_keys:
            continue
        item = snapshot_item(
            record.task_id, case, latest_version_no(record.task_id, "case", uid), by=operator
        )
        plan["items"].append(item)
        added.append(item)
    request.app.state.plans.save(plan)
    logger.info("计划 {} 加入用例 {} 条（任务 {}）", plan_id, len(added), body.task_id)
    return {"added": len(added), "skipped": len(pool) - len(added), "plan": _plan_view(plan, request)}


class PlanSelectBody(BaseModel):
    goal: str = "冒烟"                 # 冒烟 / 全量回归 / 变更影响回归 / 模块专项
    budget: int = 0                    # 条数上限，0 不限
    change_summary: str = ""           # 变更影响回归的依据；空则自动带本项目任务里最近一次需求变更分析的摘要与受影响用例
    focus_modules: list[str] = []      # 模块专项的重点模块
    task_ids: list[str] = []           # 只从这些任务挑；空 = 本项目全部有正式用例的任务
    model: str | None = None


@router.post("/api/v1/plans/{plan_id}/select")
async def select_plan_cases(request: Request, plan_id: str, body: PlanSelectBody) -> dict:
    """AI 挑选计划用例（Prompt plan_case_select）：候选 = 本项目任务里已通过、还没在计划内的正式用例（精简视图，不带步骤），
    带最近执行失败标记；按目标 / 预算 / 变更摘要 / 重点模块挑出草稿，人勾选后用 POST .../cases 加入。草稿存 plan.selection_draft。"""
    from app.agents.quality import PLAN_GOALS, run_plan_case_select
    from app.reports import UNASSIGNED as _UN
    from app.reports import plan_exec_index

    plan = _plan(request, plan_id, "plan.manage")
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再加入用例")
    if body.goal not in PLAN_GOALS:
        raise HTTPException(status_code=400, detail=f"目标类型只能是 {' / '.join(PLAN_GOALS)}")
    _ai_ctx(request, project=plan.get("project"), purpose="计划用例挑选")
    store = request.app.state.tasks
    scoped = store.list(limit=100000, project=None if plan["project"] == _UN else plan["project"])
    if plan["project"] == _UN:
        scoped = [r for r in scoped if not (r.context or {}).get("project")]
    if body.task_ids:
        scoped = [r for r in scoped if r.task_id in body.task_ids]
    in_plan = {(i["task_id"], i["uid"]) for i in plan["items"]}
    exec_idx = plan_exec_index(request.app.state.plans.list(project=None if plan["project"] == _UN else plan["project"]))
    cases: list[dict] = []
    diffs: list[str] = []
    for r in scoped:
        for c in _approved_cases(r):
            uid = str(c.get("uid") or "")
            if (r.task_id, uid) in in_plan:
                continue
            latest = (exec_idx.get((r.task_id, uid)) or {}).get("latest") or {}
            cases.append({"key": f"{r.task_id}:{uid}", "task_id": r.task_id, "uid": uid, "case_id": str(c.get("case_id") or ""),
                          "module": c.get("module", ""), "title": c.get("title", ""), "priority": c.get("priority", ""),
                          "keywords": c.get("keywords", ""), "point_ids": c.get("point_ids") or [],
                          "failed_recent": latest.get("status") == "fail"})
        d = r.requirement_diff or {}
        if d.get("summary") or d.get("changes"):
            lines = [f"任务 {r.task_id}（{(r.sources or [r.task_id])[0]}）：{d.get('summary', '')}"]
            lines += [f"- {ch.get('type', '')}：{ch.get('description', '')}" + (f"（受影响用例 {'、'.join(ch['affected_cases'])}）" if ch.get("affected_cases") else "")
                      for ch in (d.get("changes") or []) if isinstance(ch, dict)]
            diffs.append("\n".join(lines))
    if not cases:
        raise HTTPException(status_code=409, detail="本项目没有可挑选的正式用例（已全部在计划内，或还没有评审通过的用例）")
    summary = body.change_summary.strip() or ("\n\n".join(diffs) if body.goal == "变更影响回归" else "")
    try:
        out = await run_plan_case_select(request.app.state.llm, cases, body.goal, max(0, body.budget), summary,
                                         body.focus_modules, body.model)
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    draft = {"goal": body.goal, "budget": body.budget, "focus_modules": body.focus_modules, "change_summary": summary,
             "candidates": len(cases), "selected": out["selected"], "excluded_summary": out["excluded_summary"],
             "coverage_note": out["coverage_note"], "batches": out["batches"], "failed": out["failed"], "truncated": out["truncated"],
             "by": _operator(request), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    plan["selection_draft"] = draft
    request.app.state.plans.save(plan)
    request.state.audit_detail = f"{body.goal} 候选 {len(cases)} 选 {len(out['selected'])}"
    return {"plan_id": plan_id, **draft}


@router.delete("/api/v1/plans/{plan_id}/cases/{item_id}")
async def remove_plan_case(request: Request, plan_id: str, item_id: str) -> dict:
    plan = _plan(request, plan_id, "plan.manage")
    _require_delete(request)
    item = next((i for i in plan["items"] if i["item_id"] == item_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail=f"用例不在计划中: {item_id}")
    if any(item_id in r["results"] for r in plan["runs"]):
        raise HTTPException(status_code=409, detail="该用例已有执行记录，不可从计划移除")
    plan["items"].remove(item)
    request.app.state.plans.save(plan)
    return {"removed": item_id, "plan": _plan_view(plan, request)}


class PlanSyncBody(BaseModel):
    item_ids: list[str] = []   # 空 = 计划里所有「源用例已更新」的用例


@router.post("/api/v1/plans/{plan_id}/cases/sync")
async def sync_plan_cases(request: Request, plan_id: str, body: PlanSyncBody) -> dict:
    """把计划里的用例快照更新到源用例的最新内容（人工触发；不点就保持加入时的快照）。
    只同步改过且已重新通过审核的；本轮已打过结果的也会更新内容，结果保留并标「内容已更新，建议复测」。"""
    from app.versions import latest_version_no

    plan = _plan(request, plan_id, "plan.manage")
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再同步用例")
    want = set(body.item_ids)
    operator, now, cache = _operator(request), datetime.now(timezone.utc).isoformat(timespec="seconds"), {}
    active = next((r for r in plan["runs"] if not r.get("finished_at")), None)
    synced, skipped, retest = [], [], 0
    for item in plan["items"]:
        if want and item["item_id"] not in want:
            continue
        drift = _plan_item_drift(request.app, item, cache)
        if drift is None:
            continue
        if drift["state"] != "newer":
            skipped.append({"item_id": item["item_id"], "case_id": item["case_id"], "reason": drift["reason"]})
            continue
        live = cache[item["task_id"]][1][item["uid"]]
        item.setdefault("sync_log", []).append({"from_version": item.get("version_no"), "by": operator, "at": now, "title": item.get("title")})
        item.update(case_id=str(live.get("case_id") or item["case_id"]), title=live.get("title", ""), module=live.get("module", ""),
                    priority=live.get("priority", ""), snapshot=copy.deepcopy(live),
                    version_no=latest_version_no(item["task_id"], "case", item["uid"]))
        res = (active or {}).get("results", {}).get(item["item_id"])
        if res:
            res["stale"] = True   # 结果是按旧内容打的
            retest += 1
        synced.append(item["item_id"])
    if synced:
        request.app.state.plans.save(plan)
    request.state.audit_detail = f"同步 {len(synced)} 条，跳过 {len(skipped)} 条" + (f"，{retest} 条本轮已执行建议复测" if retest else "")
    return {"synced": len(synced), "skipped": skipped, "retest": retest, "plan": _plan_view(plan, request)}


class PlanClaimBody(BaseModel):
    item_ids: list[str]


@router.post("/api/v1/plans/{plan_id}/claim")
async def claim_plan_cases(request: Request, plan_id: str, body: PlanClaimBody) -> dict:
    """认领：把还没分配执行人的用例分配给自己（有执行权限即可，不需要分配权限）。已分配给别人的不动，作为 conflicts 返回。"""
    from app.plans import PlanError, assign_items

    plan = _plan(request, plan_id, "exec.run")
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再认领")
    me = _operator(request)
    if not me:
        raise HTTPException(status_code=400, detail="未登录，不能认领")
    ids = list(dict.fromkeys(body.item_ids))
    try:
        changed, conflicts = assign_items(plan, ids, me, by=me, expected={i: None for i in ids})
    except PlanError as e:
        raise HTTPException(status_code=400, detail=str(e))
    conflicts = [c for c in conflicts if c["assignee"] != me]
    for item in changed:
        item["assign_log"][-1]["note"] = "认领"
    if changed:
        request.app.state.plans.save(plan)
    request.state.audit_detail = f"认领 {len(changed)} 条" + (f"，{len(conflicts)} 条已被别人领走" if conflicts else "")
    return {"claimed": len(changed), "conflicts": conflicts, "plan": _plan_view(plan, request)}


class PlanAssignBody(BaseModel):
    assignee: str
    item_ids: list[str] = []  # 按用例分配
    module: str = ""          # 按模块分配（item_ids 为空时生效）
    expected: dict[str, str | None] | None = None  # 页面快照 item_id -> 当时执行人：多人同时分配的冲突拦截依据


def _plan_assignees(request: Request, plan: dict) -> list[dict]:
    """可被分配的执行人：能看到计划所属项目、角色有「执行并记录结果」权限的正常状态用户（附姓名与角色）。"""
    auth, roles = request.app.state.auth, request.app.state.roles
    project = request.app.state.projects.get(plan.get("project") or "")
    members = set((project or {}).get("members", {}))
    line = (project or {}).get("business_line") or ""
    if line:
        members |= set((request.app.state.business_lines.get(line) or {}).get("members") or {})
    open_mode = _access_mode(request) == "open"
    out = []
    for u in auth.list_users():
        if u.get("status", "active") != "active" or "exec.run" not in roles.permissions(u["role"]):
            continue
        if not (open_mode or u["username"] in members or roles.level_of(u["role"]) == "platform"):
            continue
        out.append({"username": u["username"], "name": u.get("name", ""),
                    "role": u["role"], "role_label": roles.name_of(u["role"])})
    return out


@router.get("/api/v1/plans/{plan_id}/assignees")
async def list_plan_assignees(request: Request, plan_id: str) -> dict:
    """分配弹窗数据：候选执行人（项目成员）与计划内模块及其用例数。"""
    plan = _plan(request, plan_id, "plan.view")
    modules: dict[str, int] = {}
    for it in plan["items"]:
        modules[it.get("module") or ""] = modules.get(it.get("module") or "", 0) + 1
    return {"assignees": _plan_assignees(request, plan),
            "modules": [{"module": m, "count": c} for m, c in sorted(modules.items())]}


@router.post("/api/v1/plans/{plan_id}/assign")
async def assign_plan_cases(request: Request, plan_id: str, body: PlanAssignBody) -> dict:
    """任务分配（13 章）：按用例 / 按模块，重新分配留痕原执行人、新执行人与操作人。

    多人同时分配：不同用例的并发分配互不影响；同一用例被他人先行分配时不覆盖，
    以 conflicts 返回由操作人确认后再改派（重新提交时不带 expected 即为明确改派）。
    执行人限定为计划所属项目的成员（系统管理员亦可）——M1 项目成员落地后收紧。
    """
    from app.plans import PlanError, assign_items

    plan = _plan(request, plan_id, "plan.assign")
    request.state.audit_detail = f"分配给 {body.assignee}（{len(body.item_ids) or '按模块 ' + body.module} 条）"
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再分配")
    assignee = body.assignee.strip()
    if assignee not in {a["username"] for a in _plan_assignees(request, plan)}:
        raise HTTPException(status_code=400, detail=f"执行人不存在或不是项目成员: {assignee}")
    item_ids = body.item_ids or [
        i["item_id"] for i in plan["items"] if not body.module or i["module"] == body.module
    ]
    if not item_ids:
        raise HTTPException(status_code=400, detail="没有可分配的用例（检查模块名或选中项）")
    try:
        changed, conflicts = assign_items(
            plan, item_ids, assignee, by=_operator(request), expected=body.expected
        )
    except PlanError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if changed:
        request.app.state.plans.save(plan)
    logger.info("计划 {} 分配 {} 条用例给 {}（操作人 {}，冲突跳过 {} 条）",
                plan_id, len(changed), assignee, _operator(request), len(conflicts))
    return {"assigned": len(changed), "conflicts": conflicts, "plan": _plan_view(plan, request)}


# ---- 计划执行（执行轮次挂计划）与执行附件 ----

# 附件类型白名单（13.4：图片/视频/日志/压缩包）
_ATTACHMENT_SUFFIXES = {
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".svg", ".ico", ".heic", ".heif", ".avif", ".psd"},
    "video": {".mp4", ".mov", ".avi", ".mkv", ".webm", ".wmv", ".flv", ".m4v"},
    "log": {".log", ".txt", ".json", ".xml", ".har", ".yaml", ".yml"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz"},
    "doc": {".pdf", ".doc", ".docx", ".docm", ".rtf", ".odt", ".wps", ".xls", ".xlsx", ".xlsm", ".csv", ".ods", ".et",
            ".ppt", ".pptx", ".pptm", ".odp", ".dps", ".md", ".html", ".htm", ".eml", ".msg"},
}


class PlanRunBody(BaseModel):
    name: str = ""
    executor: str | None = None   # 本轮执行人：传则把计划内未分配的用例分配给他（默认页面填当前登录人）；不传保持原行为
    reassign_all: bool = False    # 连同已分配给他人的用例一并改派给该执行人（留痕原执行人）


@router.post("/api/v1/plans/{plan_id}/runs")
async def create_plan_run(request: Request, plan_id: str, body: PlanRunBody | None = None) -> dict:
    from app.plans import PlanError, new_run, run_summary

    from app.plans import assign_items

    plan = _plan(request, plan_id, "exec.run")
    if plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="计划已归档，不可再执行")
    me = _operator(request)
    executor = (body.executor or "").strip() if body else ""
    if executor and executor != me and executor not in {a["username"] for a in _plan_assignees(request, plan)}:
        raise HTTPException(status_code=400, detail=f"执行人不存在或不是项目成员: {executor}")
    if executor and executor != me:
        _require_project(request, plan.get("project"), "plan.assign")  # 指定他人执行等同分配，需分配权限
    try:
        run = new_run(plan, (body.name if body else ""), by=me, executor=executor or None)
        assigned = 0
        if executor:
            ids = [i["item_id"] for i in plan["items"]
                   if (body and body.reassign_all) or not i.get("assignee")]
            if ids:
                changed, _ = assign_items(plan, ids, executor, by=me)
                assigned = len(changed)
    except PlanError as e:
        raise HTTPException(status_code=409, detail=str(e))
    request.app.state.plans.save(plan)
    request.state.audit_detail = f"轮次 {run['name']}" + (f"，执行人 {executor}（分配 {assigned} 条）" if executor else "")
    logger.info("计划 {} 新建执行轮次 {}（{}），执行人 {}，分配 {} 条", plan_id, run["run_id"], run["name"], executor or "-", assigned)
    return {**run, "summary": run_summary(plan, run), "assigned": assigned}


def _plan_run(plan: dict, run_id: str) -> dict:
    from app.plans import get_run

    run = get_run(plan, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"执行轮次不存在: {run_id}")
    return run


class PlanExecItem(BaseModel):
    item_id: str
    status: str  # pass / fail / blocked / skipped；todo = 撤掉结果、还原为待执行
    note: str = ""
    reason: str = ""  # 失败分类（status=fail 必选）：用例问题类失败进入提示词优化学习语料


class PlanExecBody(BaseModel):
    items: list[PlanExecItem]


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/results")
async def record_plan_results(
    request: Request, plan_id: str, run_id: str, body: PlanExecBody
) -> dict:
    from app.plans import EXEC_STATUSES as PLAN_EXEC_STATUSES
    from app.plans import FAIL_REASONS, people_summary, run_summary

    plan = _plan(request, plan_id, "exec.run")
    request.state.audit_detail = f"批量 {len(body.items)} 条"
    run = _plan_run(plan, run_id)
    if run.get("finished_at"):
        raise HTTPException(status_code=409, detail="该执行轮次已结束，如需继续执行请新建轮次")
    by_id = {i["item_id"]: i for i in plan["items"]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    operator = _operator(request)
    can_proxy = _can(request, plan.get("project"), "plan.assign")
    proxied: dict[str, str] = {}
    import copy
    # 回滚用的备份只留这次要动的条目（原来每打一条结果都把整个计划的全部用例快照深拷贝一遍）
    touched = {e.item_id for e in body.items}
    rollback = copy.deepcopy(({k: by_id[k] for k in touched if k in by_id},
                              {k: run["results"][k] for k in touched if k in run["results"]},
                              run.get("cleared")))
    try:
      for entry in body.items:
          item = by_id.get(entry.item_id)
          if item is None:
              raise HTTPException(status_code=400, detail=f"用例不在计划中: {entry.item_id}")
          assignee = item.get("assignee")
          if assignee and assignee != operator:
              if not can_proxy:
                  raise HTTPException(
                      status_code=403,
                      detail=f"{item['case_id']} 已分配给 {assignee}，只能由本人执行（负责人可代执行）",
                  )
              proxied[entry.item_id] = assignee
          elif not assignee and entry.status != "todo":
              # 未分配的用例：执行即认领，分配留痕记为执行人自己
              item.setdefault("assign_log", []).append(
                  {"prev": None, "assignee": operator, "by": operator, "at": now, "note": "执行时认领"}
              )
              item["assignee"] = operator
          if entry.status == "todo":
              # 还原为待执行（点错了、跳过后又要测）：结果撤掉，原来那次记进 cleared，下次再打结果时接到复测历史里
              prev = run["results"].pop(entry.item_id, None)
              if prev:
                  run.setdefault("cleared", {})[entry.item_id] = prev.get("history", []) + [
                      {**{k: prev.get(k, "") for k in ("status", "note", "reason", "by", "at", "on_behalf_of")},
                       "cleared_by": operator, "cleared_at": now}
                  ]
              continue
          if entry.status not in PLAN_EXEC_STATUSES:
              raise HTTPException(
                  status_code=400,
                  detail=f"未知执行状态: {entry.status}（可用 {'/'.join(PLAN_EXEC_STATUSES)}，todo 还原为待执行）",
              )
          if entry.status in ("fail", "blocked") and not entry.note.strip():
              raise HTTPException(
                  status_code=400,
                  detail=f"{item['case_id']} 标记{'失败' if entry.status == 'fail' else '阻塞'}须填写原因/缺陷号",
              )
          if entry.status == "fail" and entry.reason not in FAIL_REASONS:
              raise HTTPException(
                  status_code=400,
                  detail=f"{item['case_id']} 标记失败须选择失败分类（可用 {'/'.join(FAIL_REASONS)}）",
              )
          prev = run["results"].get(entry.item_id)
          run["results"][entry.item_id] = {
              "case_id": item["case_id"], "title": item["title"],
              "status": entry.status, "note": entry.note.strip(),
              "reason": entry.reason if entry.status == "fail" else "",
              "by": operator, "at": now,
              "on_behalf_of": proxied.get(entry.item_id),  # 代执行：记录被代的执行人
              "history": (prev.get("history", []) + [
                  {k: prev.get(k, "") for k in ("status", "note", "reason", "by", "at", "on_behalf_of")}
              ]) if prev else run.get("cleared", {}).pop(entry.item_id, []),
          }
    except HTTPException:
        for k, snap in rollback[0].items():
            by_id[k].clear()
            by_id[k].update(snap)
        if rollback[2] is None:
            run.pop("cleared", None)
        else:
            run["cleared"] = rollback[2]
        for k in touched:
            if k in rollback[1]:
                run["results"][k] = rollback[1][k]
            else:
                run["results"].pop(k, None)
        raise
    request.app.state.plans.save(plan)
    summary = run_summary(plan, run)
    logger.info("计划 {} 轮次 {} 记录执行 {} 条（{}，代执行 {}）", plan_id, run_id, len(body.items), summary, len(proxied))
    return {"run_id": run_id, "summary": summary, "results": run["results"],
            "people": people_summary(plan, run)}


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/finish")
async def finish_plan_run(request: Request, plan_id: str, run_id: str) -> dict:
    from app.plans import run_summary

    plan = _plan(request, plan_id, "exec.run")
    run = _plan_run(plan, run_id)
    if run.get("finished_at"):
        raise HTTPException(status_code=409, detail="该执行轮次已结束")
    run["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary = run_summary(plan, run)
    # 本轮把计划内用例全部执行过（无论结果）→ 计划完成；还有没执行的保持进行中；再开一轮会退回进行中
    if plan["items"] and summary.get("executed", 0) >= len(plan["items"]) and plan["status"] in ("not_started", "in_progress"):
        plan["status"] = "done"
    request.app.state.plans.save(plan)
    logger.info("计划 {} 轮次 {} 已结束：{}，计划状态 {}", plan_id, run_id, summary, plan["status"])
    return {"run_id": run_id, "finished_at": run["finished_at"], "summary": summary, "plan_status": plan["status"]}


class TriageBody(BaseModel):
    item_ids: list[str] | None = None   # 只归因这些用例；空 = 本轮全部失败的用例
    model: str | None = None


def _triage_context(app, item: dict) -> tuple[str, list[dict]]:
    """归因要对照的需求原文（用例所在模块的章节，定位不到用整篇前 8000 字）与用例来源测试点（tp_id / point / ref）。"""
    record = app.state.tasks.get(item.get("task_id") or "")
    if record is None:
        return "", []
    from app.agents.quality import _module_texts

    requirement = (record.context or {}).get("requirement", "") or ""
    modules = (record.analysis or {}).get("test_points") or []
    snap = item.get("snapshot") or {}
    wanted = set(snap.get("point_ids") or [])
    points = [{"tp_id": p["tp_id"], "point": p.get("point", ""), **({"ref": p["ref"]} if p.get("ref") else {})}
              for m in modules for p in m.get("points", []) if isinstance(p, dict) and p.get("tp_id") in wanted]
    text = ""
    try:
        text = _module_texts(requirement, modules).get(str(snap.get("module") or item.get("module") or ""), "") if modules else ""
    except Exception as e:   # 定位失败不影响归因
        logger.warning("归因定位需求章节失败，用整篇：{}", e)
    return (text or requirement[:8000]), points


async def _triage_screenshots(app, run: dict, item_id: str, limit: int = 3) -> list[str]:
    """该用例关联的失败截图（最多 limit 张）走图片理解，单张失败跳过。"""
    import mimetypes

    from app.agents.prompts import EXEC_SHOT_PROMPT
    from app.parsers.image import understand_image_bytes

    out: list[str] = []
    for att in [a for a in run.get("attachments", []) if a.get("item_id") == item_id and a.get("kind") == "image"][:limit]:
        path = Path(att.get("stored") or "")
        if not path.exists():
            continue
        mime = att.get("content_type") or mimetypes.guess_type(path.name)[0] or "image/png"
        try:
            text = await understand_image_bytes(path.read_bytes(), mime, app.state.llm, prompt=EXEC_SHOT_PROMPT)
            if text and text.strip():
                out.append(f"文件 {att.get('filename', '')}：\n{text.strip()}")
        except Exception as e:
            logger.warning("失败截图 {} 理解失败，跳过：{}", att.get("filename"), e)
    return out


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/triage")
async def triage_plan_failures(request: Request, plan_id: str, run_id: str, body: TriageBody | None = None) -> dict:
    """执行失败 AI 归因与缺陷单（Prompt exec_triage）：本轮失败的用例（或指定的几条）逐条送模型——用例 + 执行说明 + 关联截图的理解结果 +
    用例所在模块的需求原文 → 五类归因（用例问题 / 系统缺陷 / 环境问题 / 数据问题 / 需求变更）+ 置信度 + 依据，系统缺陷时起草缺陷单。
    结果写在执行记录 `triage` 上，失败分类 `reason` 不动，人「采纳」才改；单条故障只丢该条。"""
    from app.agents.quality import run_exec_triage

    plan = _plan(request, plan_id, "exec.run")
    run = _plan_run(plan, run_id)
    body = body or TriageBody()
    _ai_ctx(request, project=plan.get("project"), purpose="执行失败归因")
    by_item = {i["item_id"]: i for i in plan["items"]}
    targets = [iid for iid, r in run["results"].items() if r.get("status") == "fail" and iid in by_item
               and (not body.item_ids or iid in body.item_ids)]
    if not targets:
        raise HTTPException(status_code=409, detail="没有失败的执行记录可归因")

    async def _one(iid: str) -> dict:
        item = by_item[iid]
        requirement, points = _triage_context(request.app, item)
        shots = await _triage_screenshots(request.app, run, iid)
        out = await run_exec_triage(request.app.state.llm, item.get("snapshot") or {}, run["results"][iid].get("note", ""),
                                    requirement, shots, body.model, points)
        return {**out["triage"], "bug": out["bug"], "screenshots": len(shots), "model": out["model_name"],
                "by": _operator(request), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    import asyncio
    outcomes = await asyncio.gather(*[_one(i) for i in targets], return_exceptions=True)
    triaged: list[str] = []
    failed: list[dict] = []
    for iid, o in zip(targets, outcomes):
        if isinstance(o, BaseException):
            failed.append({"item_id": iid, "case_id": by_item[iid].get("case_id"), "error": str(o)})
            logger.warning("用例 {} 归因失败：{}", by_item[iid].get("case_id"), o)
        else:
            run["results"][iid]["triage"] = o
            triaged.append(iid)
    if not triaged:
        raise HTTPException(status_code=502, detail=f"归因失败：{failed[0]['error']}")
    request.app.state.plans.save(plan)
    request.state.audit_detail = f"归因 {len(triaged)} 条" + (f"，失败 {len(failed)} 条" if failed else "")
    return {"run_id": run_id, "triaged": triaged, "failed": failed, "results": run["results"]}


class TriageAdoptBody(BaseModel):
    reason: str | None = None   # 不传 = 采纳 AI 建议的分类


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/results/{item_id}/triage/adopt")
async def adopt_plan_triage(request: Request, plan_id: str, run_id: str, item_id: str, body: TriageAdoptBody | None = None) -> dict:
    """采纳 AI 归因：把执行记录的失败分类改成建议值（或人指定的分类），记采纳人与时间；用例问题类随之进入学习语料。"""
    from app.plans import FAIL_REASONS

    plan = _plan(request, plan_id, "exec.run")
    run = _plan_run(plan, run_id)
    r = run["results"].get(item_id)
    if r is None:
        raise HTTPException(status_code=404, detail="没有该用例的执行记录")
    if run.get("finished_at"):
        raise HTTPException(status_code=409, detail="该执行轮次已结束，分类不可再改")
    if r.get("status") != "fail" or not r.get("triage"):
        raise HTTPException(status_code=409, detail="该记录不是失败记录或还没有 AI 归因")
    reason = ((body.reason if body else None) or r["triage"].get("suggested_reason") or "").strip()
    if reason not in FAIL_REASONS:
        raise HTTPException(status_code=400, detail=f"失败分类须为 {'/'.join(FAIL_REASONS)}")
    r["reason"] = reason
    r["triage"]["adopted"] = {"reason": reason, "by": _operator(request), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    request.app.state.plans.save(plan)
    request.state.audit_detail = f"{r.get('case_id')} 采纳归因 {reason}"
    return {"item_id": item_id, "result": r}


class ReportBody(BaseModel):
    model: str | None = None


def _report_inputs(app, plan: dict, run: dict) -> tuple[dict, dict, list[dict], list[dict]]:
    """测试报告的输入：范围（计划 / 周期 / 需求标题 / 模块）、程序统计的执行数据（总体 / 按模块 / 按优先级，含未执行）、
    失败与阻塞清单（带 AI 归因与缺陷单摘要）、计划内用例所属需求上未关闭的待确认事项（编号 Q1…）。"""
    from app.plans import run_summary

    results = run.get("results") or {}

    def _bucket() -> dict:
        return {"total": 0, **{k: 0 for k in EXEC_STATUSES}, "not_executed": 0}

    def _count(b: dict, item: dict) -> None:
        b["total"] += 1
        st = (results.get(item["item_id"]) or {}).get("status")
        b[st if st in EXEC_STATUSES else "not_executed"] += 1

    overall = _bucket()
    by_mod: dict[str, dict] = {}
    by_prio: dict[str, dict] = {}
    for it in plan["items"]:
        _count(overall, it)
        _count(by_mod.setdefault(it.get("module") or "", _bucket()), it)
        _count(by_prio.setdefault(it.get("priority") or "", _bucket()), it)
    stats = {**overall, "executed": overall["total"] - overall["not_executed"], "pass_rate": run_summary(plan, run).get("pass_rate"),
             "by_module": [{"module": m, **b} for m, b in sorted(by_mod.items())],
             "by_priority": [{"priority": p, **b} for p, b in sorted(by_prio.items())]}
    failures: list[dict] = []
    for it in plan["items"]:
        r = results.get(it["item_id"]) or {}
        if r.get("status") not in ("fail", "blocked"):
            continue
        t = r.get("triage") or {}
        failures.append({"ref": it.get("case_id", ""), "title": it.get("title", ""), "module": it.get("module", ""), "priority": it.get("priority", ""),
                         "status": r["status"], "reason": r.get("reason", ""), "note": r.get("note", ""), "retests": len(r.get("history") or []),
                         "triage": {"category": t.get("category", ""), "sub": t.get("sub", ""), "confidence": t.get("confidence", ""),
                                    "suggested_reason": t.get("suggested_reason", ""), "adopted": bool(t.get("adopted"))} if t else None,
                         "bug": {"title": t["bug"].get("title", ""), "severity": t["bug"].get("severity", "")} if t.get("bug") else None})
    req_ids: list[str] = []
    sources: list[str] = []
    for tid in dict.fromkeys(i["task_id"] for i in plan["items"]):
        rec = app.state.tasks.get(tid)
        if rec is None:
            continue
        sources += [s for s in (rec.sources or []) if s]
        ctx = rec.context or {}
        req_ids += [x for x in (ctx.get("requirement_ids") or [ctx.get("requirement_id")]) if x]
    requirements: list[dict] = []
    questions: list[dict] = []
    for req_id in dict.fromkeys(req_ids):
        item = app.state.requirements.get(req_id)
        if not item:
            continue
        requirements.append({"title": item.get("title", ""), "status": item.get("status", "")})
        for q in app.state.requirements.open_questions(item):
            questions.append({"ref": f"Q{len(questions) + 1}", "q_id": q.get("q_id"), "level": "必须确认" if (q.get("level") or "must") == "must" else "建议确认",
                              "module": q.get("module", ""), "question": q.get("question", ""), "requirement": item.get("title", ""),
                              **({"assumption": q["assumption"]} if q.get("assumption") else {})})
    scope = {"plan": plan.get("name", ""), "project": plan.get("project", ""), "owner": plan.get("owner", ""),
             "period": f"{plan.get('start_date') or '—'} ～ {plan.get('end_date') or '—'}", "run_name": run.get("name", ""),
             "round": next((i for i, r in enumerate(plan["runs"], 1) if r["run_id"] == run["run_id"]), len(plan["runs"])),
             "started_at": run.get("started_at"), "finished": bool(run.get("finished_at")),
             "requirements": requirements, "sources": list(dict.fromkeys(sources))[:10], "modules": [m for m in sorted(by_mod) if m]}
    # 跳过的用例与跳过原因（执行时填的说明）：报告写风险时引用原因，没填的才写「未提供」
    skips = [{"ref": it.get("case_id", ""), "title": it.get("title", ""), "module": it.get("module", ""), "priority": it.get("priority", ""),
              "note": (results.get(it["item_id"]) or {}).get("note", "")}
             for it in plan["items"] if (results.get(it["item_id"]) or {}).get("status") == "skipped"]
    if skips:
        scope["skipped"] = skips[:80]
    return scope, stats, failures, questions


def _failure_breakdown(failures: list[dict]) -> dict:
    """失败与阻塞清单的分布（报告页图表用，随报告存快照）：按失败分类、按缺陷严重程度、按 AI 归因类别，各项拆失败 / 阻塞两个数。"""
    def tally(key) -> list[dict]:
        acc: dict[str, dict] = {}
        for f in failures:
            name = key(f)
            if name is None:
                continue
            b = acc.setdefault(name, {"name": name, "fail": 0, "blocked": 0})
            b["fail" if f.get("status") == "fail" else "blocked"] += 1
        return sorted(acc.values(), key=lambda b: -(b["fail"] + b["blocked"]))

    return {
        "by_reason": tally(lambda f: f.get("reason") or "未填分类"),
        "by_severity": tally(lambda f: (f.get("bug") or {}).get("severity") or None),
        "by_category": tally(lambda f: (f.get("triage") or {}).get("category") or None),
    }


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/report")
async def plan_run_report(request: Request, plan_id: str, run_id: str, body: ReportBody | None = None) -> dict:
    """测试报告总结（Prompt test_report）：范围 + 程序统计的执行数据 + 失败与阻塞清单（带归因 / 缺陷单）+ 未关闭待确认事项 → 结论
    （可发布 / 有条件发布 / 不可发布）、摘要、风险、遗留、建议与整份 markdown；结论与数据对不上由程序校正（adjusted）。轮次没结束也能出阶段性报告。
    结果存 run.report（重新生成覆盖），`GET .../report.md` 下载。"""
    from app.agents.quality import run_test_report

    plan = _plan(request, plan_id, "exec.run")
    run = _plan_run(plan, run_id)
    if not any(r.get("status") in EXEC_STATUSES for r in (run.get("results") or {}).values()):
        raise HTTPException(status_code=409, detail="本轮还没有执行记录，无从总结")
    _ai_ctx(request, project=plan.get("project"), purpose="测试报告")
    scope, stats, failures, questions = _report_inputs(request.app, plan, run)
    try:
        out = await run_test_report(request.app.state.llm, scope, stats, failures, questions, body.model if body else None)
    except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    report = {**out, "model": out.pop("model_name", None), "stats": stats, "failures": len(failures), "open_questions": len(questions),
              "failure_breakdown": _failure_breakdown(failures),
              "interim": not run.get("finished_at"), "by": _operator(request), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    run["report"] = report
    request.app.state.plans.save(plan)
    request.state.audit_detail = f"{run['name']}：{report['conclusion']}" + ("（程序校正）" if report["adjusted"] else "")
    return {"plan_id": plan_id, "run_id": run_id, **report}


@router.get("/api/v1/plans/{plan_id}/runs/{run_id}/report.md")
async def plan_run_report_md(request: Request, plan_id: str, run_id: str):
    """下载本轮测试报告 markdown。"""
    from urllib.parse import quote

    from fastapi.responses import Response

    plan = _plan(request, plan_id, "exec.view")
    run = _plan_run(plan, run_id)
    rep = run.get("report")
    if not rep:
        raise HTTPException(status_code=404, detail="本轮还没有生成测试报告")
    name = f"测试报告_{plan.get('name', '')}_{run.get('name', '')}.md"
    return Response(content=rep.get("markdown", ""), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@router.get("/api/v1/plans/{plan_id}/runs/{run_id}/report.pdf")
async def plan_run_report_pdf(request: Request, plan_id: str, run_id: str):
    """下载本轮测试报告 PDF（带图表）：结论 / 指标 / 执行结果构成 / 按优先级与模块分布 / 失败与阻塞分类 / 各轮次通过率 /
    风险 · 遗留 · 建议 / 失败与阻塞用例清单。结论与统计取报告快照（run.report），用例清单取导出时的当前结果。"""
    import asyncio
    from urllib.parse import quote

    from fastapi.responses import Response

    from app.plans import run_summary
    from app.report_pdf import build_report_pdf

    plan = _plan(request, plan_id, "exec.view")
    run = _plan_run(plan, run_id)
    rep = run.get("report")
    if not rep:
        raise HTTPException(status_code=404, detail="本轮还没有生成测试报告")
    scope, _stats, failures, _questions = _report_inputs(request.app, plan, run)
    rounds = [{"name": r.get("name", ""), "current": r["run_id"] == run["run_id"], **run_summary(plan, r)} for r in plan["runs"]]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    # 画图是纯 CPU 活，上千条用例的计划也只要几十毫秒到几百毫秒，放线程里不占事件循环
    data = await asyncio.to_thread(build_report_pdf, scope, rep, rounds, failures, now)
    name = f"测试报告_{plan.get('name', '')}_{run.get('name', '')}.pdf"
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@router.post("/api/v1/plans/{plan_id}/runs/{run_id}/attachments")
async def upload_plan_attachment(
    request: Request, plan_id: str, run_id: str,
    files: list[UploadFile] = File(default=[]), file: UploadFile | None = File(default=None),
    item_id: str = Form(""),
) -> dict:
    """执行附件（13.4）：图片/视频/日志/压缩包，记录上传人、时间与关联执行记录。

    支持一次选多个文件（`files`），兼容旧的单文件字段 `file`；返回本次上传的全部附件。
    """
    import uuid as _uuid

    plan = _plan(request, plan_id, "exec.attach")
    run = _plan_run(plan, run_id)
    uploads = _upload_list(files, file, "附件")
    if item_id and not any(i["item_id"] == item_id for i in plan["items"]):
        raise HTTPException(status_code=400, detail=f"用例不在计划中: {item_id}")
    if run.get("finished_at") or plan["status"] == "archived":
        raise HTTPException(status_code=409, detail="该执行轮次已结束或计划已归档，不可再上传附件")
    dest_dir = get_settings().outputs_dir / "attachments" / plan_id / run_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = get_settings().max_attachment_size_mb * 1024 * 1024
    added: list[dict] = []
    for upload in uploads:
        suffix = Path(upload.filename or "").suffix.lower()
        # 附件不限类型：已知类型用于图标 / 分类展示，其余归 other
        kind = next((k for k, s in _ATTACHMENT_SUFFIXES.items() if suffix in s), "other")
        att_id = _uuid.uuid4().hex[:12]
        dest = dest_dir / f"{att_id}{suffix}"
        size = 0
        with dest.open("wb") as fh:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413,
                        detail=f"附件 {upload.filename} 超过大小上限 {get_settings().max_attachment_size_mb}MB",
                    )
                fh.write(chunk)
        att = {
            "att_id": att_id, "item_id": item_id or None, "kind": kind,
            "filename": _safe_filename(upload.filename), "stored": str(dest),
            "content_type": upload.content_type, "size": size,
            "by": _operator(request),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        run["attachments"].append(att)
        added.append(att)
        logger.info("计划 {} 轮次 {} 上传附件 {}（{}，{} 字节）",
                    plan_id, run_id, upload.filename, kind, size)
    request.app.state.plans.save(plan)
    return {**added[0], "attachments": added, "count": len(added)}


@router.get("/api/v1/plans/{plan_id}/attachments/{att_id}")
async def download_plan_attachment(request: Request, plan_id: str, att_id: str, inline: bool = False) -> FileResponse:
    plan = _plan(request, plan_id, "exec.view")
    for run in plan["runs"]:
        for att in run.get("attachments", []):
            if att["att_id"] == att_id:
                path = Path(att["stored"])
                if not path.exists():   # 部署目录换过 / 以相对路径启动过：按「输出目录/attachments/计划/轮次/文件名」再找一次
                    path = get_settings().outputs_dir / "attachments" / plan_id / run["run_id"] / Path(att["stored"]).name
                if not path.exists():
                    raise HTTPException(status_code=404, detail="附件文件已不存在（服务器上找不到这个文件，可能是换过部署目录或被清理）")
                return FileResponse(path, media_type=att.get("content_type") or None, filename=att.get("filename"),
                                    content_disposition_type="inline" if inline else "attachment")
    raise HTTPException(status_code=404, detail=f"附件不存在: {att_id}")


# ---- 需求中心（完整需求 5 章 / 21 章）----


def _req(request: Request, req_id: str, action: str) -> dict:
    item = request.app.state.requirements.get(req_id)
    if item is None or item.get("deleted_at"):
        raise HTTPException(status_code=404, detail=f"需求不存在: {req_id}")
    _require_project(request, item["project"], action)
    return item


def vision_warning(vision: dict | None) -> str | None:
    """内嵌图片有识图失败的附件告警：图里的文字没进原文（线上一次 401 让 45 张图全失败，原文少了 4.5 万字，整理稿照样提了出来，
    底稿里只多了 45 句「解析失败」说明）。有失败就提示重新解析，并与「疑似非需求文本」一样拦自动提取 / 分析 / 设计（可勾忽略）。"""
    if not vision or not vision.get("failed"):
        return None
    err = f"（{vision['error']}）" if vision.get("error") else ""
    return f"{vision['failed']}/{vision.get('total', 0)} 张图片识图失败{err}：图里的文字没进原文，请「重新解析」"


def _attachment_warning(doc) -> str | None:
    warns = [w for w in (content_warning(doc.full_text), vision_warning(doc.vision)) if w]
    return "；".join(warns) or None


def _attachment_record(saved: Path, doc=None, error: str | None = None) -> dict:
    display = saved.name.split("_", 1)[1] if re.match(r"^[0-9a-f]{8}_", saved.name) else saved.name
    return {
        "att_id": uuid.uuid4().hex[:8], "filename": display, "stored": str(saved),
        "size": saved.stat().st_size if saved.exists() else 0,
        "parsed": doc is not None, "error": error,
        "text": doc.full_text if doc is not None else "",
        "chars": len(doc.full_text) if doc is not None else 0,
        "warning": _attachment_warning(doc) if doc is not None else None,
        "vision": doc.vision if doc is not None else None,                   # 内嵌图片理解统计：failed>0 标部分解析
        "controls": (doc.controls or None) if doc is not None else None,   # Axure：控件索引（类型 / 坐标 / 隐藏态），底稿核对按编号查
        "check": doc.check if doc is not None else None,                   # Axure：整页字符多重集自校验（缺字即报）
        "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


async def _save_attachments(files: list[UploadFile], save_dir: Path) -> list[dict]:
    """附件落盘（请求内，快）：返回附件记录，状态「解析中」；超限 / 不安全文件逐条记失败（5.4 禁止部分失败无提示）。"""
    settings = get_settings()
    out = []
    for upload in files:
        try:
            saved = await _read_upload(upload, save_dir, settings.max_upload_size_mb * 1024 * 1024)
        except HTTPException as e:
            out.append({"att_id": uuid.uuid4().hex[:8], "filename": upload.filename or "文件", "stored": "",
                        "size": 0, "parsed": False, "parsing": False, "error": str(e.detail), "text": "", "chars": 0,
                        "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            continue
        rec = _attachment_record(saved, None)
        rec.update(parsing=True, error=None)
        out.append(rec)
    return out


MAX_REQUIREMENT_LINKS = 10


def _link_records(urls: list[str]) -> list[dict]:
    """链接附件占位记录：先入库为「解析中」，下载与解析都在后台完成后回写。"""
    out = []
    for url in urls:
        out.append({"att_id": uuid.uuid4().hex[:8], "filename": url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or url,
                    "source_url": url, "stored": "", "size": 0, "parsed": False, "parsing": True, "error": None,
                    "text": "", "chars": 0, "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    return out


def _collect_links(*texts: str) -> list[str]:
    urls: list[str] = []
    for t in texts:
        for u in extract_urls(t or ""):
            if u not in urls:
                urls.append(u)
    if len(urls) > MAX_REQUIREMENT_LINKS:
        raise HTTPException(status_code=400, detail=f"一次最多抓取 {MAX_REQUIREMENT_LINKS} 个链接")
    return urls


def _schedule_link_fetch(request: Request, req_id: str, atts: list[dict]) -> None:
    """后台下载链接内容再解析：网页抽正文、图片走 Vision、PDF/Word 走对应解析器；失败原因逐条落到附件。"""
    import asyncio

    app = request.app
    todo = [(a["att_id"], a["source_url"]) for a in atts if a.get("parsing") and a.get("source_url")]
    if not todo:
        return
    save_dir = _req_dir(req_id)
    max_bytes = get_settings().max_upload_size_mb * 1024 * 1024

    async def _run() -> None:
        from app.requirements import RequirementError

        for att_id, url in todo:
            try:
                saved = await fetch_link(url, save_dir, max_bytes)
            except LinkFetchError as e:
                logger.warning("需求 {} 链接抓取失败 {}：{}", req_id, url, e)
                parsed = {"parsed": False, "error": str(e), "text": "", "chars": 0,
                          "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            except Exception as e:  # 抓取内部异常同样必须显式落到附件上
                logger.exception("需求 {} 链接抓取异常 {}", req_id, url)
                parsed = {"parsed": False, "error": f"抓取异常：{e}", "text": "", "chars": 0,
                          "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            else:
                parsed = await _parse_saved_attachment(saved, app.state.llm)
                logger.info("需求 {} 链接 {} 解析{}：{}", req_id, url, "完成" if parsed["parsed"] else "失败",
                            f"{parsed['chars']} 字" if parsed["parsed"] else parsed.get("error"))
            parsed.update(att_id=att_id, parsing=False, source_url=url)
            try:
                app.state.requirements.replace_attachment(req_id, att_id, parsed)
            except RequirementError:
                return  # 需求已被删除
        _schedule_requirement_ingest(app, req_id)
        await _auto_extract(app, req_id)

    jobs = getattr(app.state, "bg_jobs", None)
    if jobs is None:
        jobs = app.state.bg_jobs = set()
    task = asyncio.create_task(_run())
    jobs.add(task)
    task.add_done_callback(jobs.discard)


def _require_known_models(app, *names: str | None) -> None:
    """后台任务开始前先验模型名：写错当场 400，不等后台跑起来才落到错误里。"""
    registry = getattr(app.state.llm, "registry", None)
    for name in names:
        if name and registry is not None:
            try:
                registry.get(name)
            except UnknownModelError as e:
                raise HTTPException(status_code=400, detail=str(e))


def _spawn_bg(app, coro) -> None:
    """起一个后台协程并持有引用（不持有会被垃圾回收掐断）；调用方的 AI 调用上下文（contextvars）随任务复制过去。"""
    import asyncio

    jobs = getattr(app.state, "bg_jobs", None)
    if jobs is None:
        jobs = app.state.bg_jobs = set()
    task = asyncio.create_task(coro)
    jobs.add(task)
    task.add_done_callback(jobs.discard)


def _schedule_requirement_ingest(app, req_id: str, by: str | None = None) -> None:
    """知识沉淀：需求原文与已解析附件 / 链接进项目需求文档库（按来源替换，可重复调用）。"""
    acc = _accumulator(app)

    async def _job() -> None:
        item = app.state.requirements.get(req_id)
        if item is not None:
            await acc.ingest_requirement_entity(item, by)

    acc.schedule(f"requirement:{req_id}", _job)


def _schedule_attachment_parse(request: Request, req_id: str, atts: list[dict]) -> None:
    """后台解析附件（PDF 提取 / 图片 Vision 理解可能数分钟）：上传立即返回，逐个解析完成即回写，页面轮询可见。"""
    import asyncio

    app = request.app
    todo = [(a["att_id"], Path(a["stored"])) for a in atts if a.get("parsing") and a.get("stored")]
    if not todo:
        return

    async def _run() -> None:
        from app.requirements import RequirementError

        for att_id, path in todo:
            parsed = await _parse_saved_attachment(path, app.state.llm)
            parsed.update(att_id=att_id, parsing=False)
            try:
                app.state.requirements.replace_attachment(req_id, att_id, parsed)
            except RequirementError:
                return  # 需求已被删除
            logger.info("需求 {} 附件 {} 解析{}：{}", req_id, path.name, "完成" if parsed["parsed"] else "失败",
                        f"{parsed['chars']} 字" if parsed["parsed"] else parsed.get("error"))
        _schedule_requirement_ingest(app, req_id)
        await _auto_extract(app, req_id)

    jobs = getattr(app.state, "bg_jobs", None)
    if jobs is None:
        jobs = app.state.bg_jobs = set()
    task = asyncio.create_task(_run())
    jobs.add(task)
    task.add_done_callback(jobs.discard)


def _require_attachments_ready(item: dict) -> None:
    parsing = [a["filename"] for a in item.get("attachments") or [] if a.get("parsing")]
    if parsing:
        raise HTTPException(status_code=409, detail=f"附件仍在解析中（{'、'.join(parsing[:3])}），解析完成后再操作")


async def _parse_saved_attachment(saved: Path, llm) -> dict:
    try:
        if saved.suffix.lower() in IMAGE_SUFFIXES:
            doc = await parse_image(saved, llm)
        else:
            import asyncio
            doc = await enrich_images(await asyncio.to_thread(parse_file, saved), llm)
        return _attachment_record(saved, doc)
    except (UnsupportedFormatError, ScannedPDFError, NoVisionModelError, MissingAPIKeyError,
            AllModelsFailedError, UnsafeFileError, ValueError, UnicodeDecodeError) as e:
        logger.warning("需求附件解析失败 {}：{}", saved.name, e)
        return _attachment_record(saved, None, error=str(e))
    except Exception as e:  # 解析器内部异常也必须显式落到附件上
        logger.exception("需求附件解析异常 {}", saved.name)
        return _attachment_record(saved, None, error=f"解析异常：{e}")


def _req_dir(req_id: str) -> Path:
    d = get_settings().outputs_dir / "requirements" / req_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _content_warnings(item: dict) -> list[dict]:
    """解析结果疑似非需求文本的附件（分析 / 发起设计前拦截确认）。"""
    return [{"att_id": a["att_id"], "filename": a.get("filename"), "warning": a["warning"]}
            for a in item.get("attachments", []) if a.get("parsed") and a.get("warning")]


def _analysis_inputs(item: dict) -> list[str]:
    """分析输入指纹：已解析附件的 id@解析时间（追加 / 重新解析 / 删除附件都会变）+ 当前生效的整理稿版本
    （重新提取 / 人工修改整理稿 / 删除整理稿都会变）。"""
    from app.requirements import attachment_fingerprint, extraction_current

    inputs = attachment_fingerprint(item)
    if extraction_current(item):
        ex = item["extraction"]
        meta = ex.get("meta") or {}
        inputs.append(f"extraction@{meta.get('id')}@{meta.get('rev', 0)}@{(ex.get('edited') or {}).get('at') or ''}")
    return inputs


async def _run_extraction(app, req_id: str, model: str | None, by: str | None, auto: bool = False) -> dict:
    """需求提取：从全部原始材料逐字摘录需求内容归整成整理稿并落库。失败时记 extraction_error 供页面提示。"""
    from app.agents import run_requirement_extraction
    from app.requirements import RequirementError, attachment_fingerprint, source_materials

    rstore = app.state.requirements
    item = rstore.set_extracting(req_id, True)
    materials = source_materials(item)
    if not materials.strip():
        rstore.set_extracting(req_id, False, error="需求原文与附件都没有可用文本")
        raise ValueError("需求原文与附件都没有可用文本")
    inputs = attachment_fingerprint(item)
    model = model or get_settings().requirement_extract_model or None
    try:
        data = await run_requirement_extraction(materials, app.state.llm, model=model)
    except Exception as e:
        try:
            rstore.set_extracting(req_id, False, error=str(e)[:300])
        except RequirementError:
            pass
        raise
    if (rstore.get(req_id) or {}).get("deleted_at") or rstore.get(req_id) is None:
        raise ValueError("提取进行中需求已被删除，结果未保存")   # 模型已经跑完，但没地方落：明确告诉用户，而不是报「需求不存在」
    if get_settings().requirement_extract_terminals and data.get("modules"):
        # 从文档里识别这份需求有哪些端并把顶层章节归进去（端清单里的端，或按文档叫法新建的端）：按端汇总与按端拆解据此；
        # 故障只按关键词兜底，提取页可人工改 / 重新识别
        from app.agents.quality import run_terminal_classify

        try:
            tc = await run_terminal_classify(app.state.llm, data["modules"], model, _project_terminal_options(app, item.get("project")))
            data["terminals"] = tc["terminals"]
            data["terminal_reasons"] = tc["reasons"]
            data["terminal_notes"] = tc.get("notes") or {}
        except Exception as e:
            logger.warning("整理稿识别端故障，按章节名关键词兜底：{}", e)
    meta = {"id": uuid.uuid4().hex[:8], "model": data.get("model_name"), "chunks": data.get("chunks"), "inputs": inputs,
            "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "auto": auto,
            "source_chars": data.get("source_chars"), "chars": len(data["text"]), "modules": len(data.get("modules") or []),
            "checked": data.get("checked"), "verified": data.get("verified"), "unverified": data.get("unverified"),
            "dropped": data.get("dropped") or [], "gap": data.get("gap"), "crosscheck": data.get("crosscheck"),
            "ledger": (data.get("ledger") or {}).get("stats")}
    saved = rstore.set_extraction(req_id, data, meta)
    _sync_project_terminals(app, saved, by)
    return saved


async def _auto_extract(app, req_id: str) -> None:
    """附件解析完成后的自动提取：开关开、有已解析附件、整理稿不是基于当前材料、没有内容告警、没有附件还在解析。"""
    from app.requirements import extraction_current, extraction_wanted

    if not get_settings().requirement_extract:
        return
    item = app.state.requirements.get(req_id)
    if item is None or item.get("deleted_at") or item.get("extracting"):
        return
    if any(a.get("parsing") for a in item.get("attachments") or []):
        return  # 还有附件在解析：等最后一条解析完的那次再提
    if not extraction_wanted(item) or extraction_current(item):
        return
    if _content_warnings(item):
        logger.info("需求 {} 附件有告警（疑似非需求文本 / 图片识图失败），跳过自动提取（重新解析或在需求页确认后手动提取）", req_id)
        return
    from app.llm.calllog import ai_scope

    try:
        with ai_scope(project=item.get("project"), requirement_id=req_id, task_id=None, by=None):
            await _run_extraction(app, req_id, None, None, auto=True)
    except Exception as e:
        logger.warning("需求 {} 自动提取失败：{}", req_id, e)


async def _ensure_extraction(request: Request, item: dict, model: str | None) -> dict:
    """AI 分析 / 发起设计前：需要整理稿而当前没有（或已过期）时先提取；提取失败直接报错，不悄悄退回原始材料。"""
    from app.requirements import extraction_current, extraction_wanted

    if not get_settings().requirement_extract or not extraction_wanted(item) or extraction_current(item):
        return item
    if item.get("extracting"):
        raise HTTPException(status_code=409, detail="需求提取正在进行中，完成后再操作")
    try:
        return await _run_extraction(request.app, item["req_id"], model, _operator(request))
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"需求提取失败：{e}")


def _analysis_outdated(item: dict) -> bool:
    """分析之后附件有变化（追加 / 重新解析 / 删除）：分析结果基于旧输入，页面提示重新分析。旧记录没有指纹时退化为比较时间。"""
    meta = item.get("analysis_meta") or {}
    if not meta or not item.get("analysis"):
        return False
    if meta.get("inputs") is not None:
        return meta["inputs"] != _analysis_inputs(item)
    at = meta.get("at") or ""
    return any(a.get("parsed") and (a.get("parsed_at") or "") > at for a in item.get("attachments", []))


def _require_content_ok(item: dict, ignore: bool) -> None:
    warns = _content_warnings(item)
    if warns and not ignore:
        raise HTTPException(status_code=409, detail="附件解析有告警（疑似非需求文本 / 图片识图失败）：" + "；".join(
            f"「{w['filename']}」{w['warning']}" for w in warns) + "。识图失败的先「重新解析」；确认要按这些内容继续请重试并勾选忽略告警")


def _review_pending(analysis: dict | None) -> int:
    """独立复核标出、尚未人工处理（采纳 / 修改 / 忽略）的条目数。"""
    from app.agents.analysis import review_pending_count

    return review_pending_count(analysis)


def _eval_sample_of(app, req_id: str) -> dict | None:
    store = getattr(app.state, "analysis_eval", None)
    sample = store.get_sample(f"req-{req_id}") if store is not None else None
    return {"sample_id": sample["sample_id"], "updated_at": sample["updated_at"], "edits": sample.get("edits", 0)} if sample else None


async def _analysis_knowledge(app, text: str, project: str | None, req_id: str | None) -> tuple[str | None, int]:
    """需求分析阶段的知识注入：本项目（含同产品线 / 公共层）的需求文档库与业务规则库，只用于理解术语与背景；
    排除该需求自己沉淀的文档（否则上一版分析会"自证"）。任何故障降级为无知识注入。"""
    try:
        service = _knowledge_service(app)
        if not service.store.list_docs():
            return None, 0
        from app.knowledge.steward import KnowledgeSteward

        steward = KnowledgeSteward(service, budget_chars=get_settings().knowledge_budget_chars)
        bundle = await steward.for_generation(_knowledge_query(text), space=_knowledge_spaces(app, project))
        if req_id:
            # 排除该需求自己沉淀的（原文 / 附件 / 已确认分析）以及由它发起的任务沉淀的（测试点 / 用例 / 终稿）：都是上一轮理解的产物
            item = app.state.requirements.get(req_id) or {}
            refs = {req_id, *(item.get("tasks") or [])}
            own = {d.doc_id for d in service.store.list_docs() if d.origin != "manual" and d.origin_ref in refs}
            bundle.hits = {c: [h for h in hs if h.doc_id not in own] for c, hs in bundle.hits.items()}
        if bundle.empty:
            return None, 0
        n = sum(len(v) for v in bundle.hits.values())
        logger.info("需求分析知识注入：{} 个切片（项目={}）", n, project or "-")
        return bundle.render(), n
    except Exception as e:
        logger.warning("需求分析知识检索故障，降级为无知识注入：{}", e)
        return None, 0


async def _eval_knowledge(app, text: str, project: str | None, req_id: str | None) -> str | None:
    return (await _analysis_knowledge(app, text, project, req_id))[0]


def _req_view(request: Request, item: dict, with_trace: bool = False) -> dict:
    from app.agents.prompts import REQUIREMENT_ANALYSIS_LABELS
    from app.requirements import REQ_STATUSES, SOURCE_TYPES, extraction_status, extraction_wanted

    rstore = request.app.state.requirements
    view = {
        **{k: v for k, v in item.items() if k not in ("attachments", "extraction_history", "extraction")},
        "extraction": _extraction_view(item),
        "attachments": [{k: v for k, v in a.items() if k != "text"} for a in item["attachments"]],
        "status_label": REQ_STATUSES.get(item["status"], item["status"]),
        "source_label": SOURCE_TYPES.get(item["source_type"], item["source_type"]),
        "open_questions": len(rstore.open_questions(item)),
        "blocking_questions": len(rstore.blocking_questions(item)),
        "task_count": len(item["tasks"]),
        "analysis_labels": REQUIREMENT_ANALYSIS_LABELS,
        "analysis_confirmed_stale": rstore.analysis_confirmed_stale(item),
        "review_pending": _review_pending(item.get("analysis")),
        "analysis_edit_count": len(item.get("analysis_edits") or []),
        "eval_sample": _eval_sample_of(request.app, item["req_id"]),
        "parse_failed": sum(1 for a in item["attachments"] if not a.get("parsed") and not a.get("parsing")),
        "parsing": sum(1 for a in item["attachments"] if a.get("parsing")),
        "content_warnings": _content_warnings(item),
        "analysis_outdated": _analysis_outdated(item),
        "extraction_status": extraction_status(item),
        "analysis_status": "running" if item.get("analyzing") else "failed" if item.get("analysis_error") else "done" if item.get("analysis") else "none",
        "extraction_wanted": extraction_wanted(item),
        "extraction_history_count": len(item.get("extraction_history") or []),
    }
    mstore = request.app.state.modules
    if item.get("module_id"):
        view["module_path"] = mstore.path(item["module_id"]) if mstore.get(item["module_id"]) else None
    if item.get("version_id"):
        v = request.app.state.versions.get(item["version_id"])
        view["version_name"] = v["name"] if v else None
    if with_trace:
        view["trace"] = _req_trace(request, item)
    return view


def _req_trace(request: Request, item: dict) -> dict:
    """需求 → 测试点 → 用例 → 计划 → 执行 的正向追溯与覆盖识别（21 章）。"""
    from app.reports import plan_exec_index
    from app.tasks.points import iter_point_dicts as iter_points

    tstore = request.app.state.tasks
    plans = request.app.state.plans.list(project=item["project"])
    exec_idx = plan_exec_index(plans)
    in_plan: set[tuple[str, str]] = set()
    for plan in plans:
        for it in plan["items"]:
            in_plan.add((it["task_id"], it["uid"]))
    tasks, totals = [], {"points": 0, "points_approved": 0, "cases": 0, "cases_approved": 0,
                         "in_plan": 0, "executed": 0, "exec_pass": 0}
    for task_id in item["tasks"]:
        r = tstore.get(task_id)
        if r is None:
            continue
        points = list(iter_points((r.analysis or {}).get("test_points")
                                  or (r.result or {}).get("test_points") or []))
        cases = (r.result or {}).get("cases", [])
        t = {"task_id": task_id, "status": r.status, "created_at": r.created_at, "created_by": r.created_by,
             "points": len(points), "points_approved": sum(1 for _, p in points if p.get("status") == "approved"),
             "cases": len(cases),
             "cases_approved": sum(1 for c in cases if (r.case_reviews.get(str(c.get("uid") or "")) or {}).get("status") == "approved"),
             "in_plan": sum(1 for c in cases if (task_id, str(c.get("uid") or "")) in in_plan),
             "executed": 0, "exec_pass": 0}
        for c in cases:
            planned = exec_idx.get((task_id, str(c.get("uid") or "")))
            if planned and planned.get("latest"):
                t["executed"] += 1
                if planned["latest"].get("status") == "pass":
                    t["exec_pass"] += 1
        tasks.append(t)
        for k in totals:
            totals[k] += t[k]
    coverage = {
        "has_points": totals["points"] > 0,
        "has_cases": totals["cases"] > 0,
        "in_plan": totals["in_plan"] > 0,
        "executed": totals["executed"] > 0,
    }
    return {"tasks": tasks, "totals": totals, "coverage": coverage}


@router.get("/api/v1/requirements")
async def list_requirements(
    request: Request, project: str | None = None, status: str = "", keyword: str = "",
    module_id: str = "", version_id: str = "", include_deleted: bool = False, business_line: str = "",
    source_type: str = "", created_by: str = "", page: int = 1, page_size: int = 0, terminal: str = "",
) -> dict:
    """需求列表：筛选（状态 / 模块 / 端 / 版本 / 来源类型 / 创建人 / 关键词）与分页。

    module_id 按所属项目模块筛选，含其下级模块，none = 没挂模块的；terminal 按端筛选：需求挂的模块在这个端下面，
    或整理稿按端汇总里有这个端。返回 module_id_counts（其余筛选条件下各模块直接挂着的需求数，空串键 = 没挂模块），供左侧模块树计数。

    关键词匹配标题、原文、人工补充、附件文件名与解析文本、待确认事项、模块路径；
    page_size=0（默认）不分页返回全部（对话框等内部调用），列表页传 20 / 50 / 100 / 200；
    status_counts / creators / source_types 按筛选前范围（项目 / 产品线 / 是否含已删除）统计供下拉。"""
    from app.requirements import REQ_STATUSES, SOURCE_TYPES

    if page_size and page_size not in CASE_PAGE_SIZES:
        raise HTTPException(status_code=400, detail=f"page_size 仅支持 {'/'.join(map(str, CASE_PAGE_SIZES))} 或 0（不分页）")
    if project:
        _require_project(request, project, "requirement.view")
    kw = keyword.strip().lower()
    line_projects = _line_projects(request, business_line)
    mstore = request.app.state.modules
    scope = [item for item in request.app.state.requirements.list(project or None, include_deleted=include_deleted)
             if _record_visible(request, item["project"]) and (line_projects is None or item["project"] in line_projects)]
    status_counts: dict[str, int] = {}
    for item in scope:
        status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
    creators = sorted({item["created_by"] for item in scope if item.get("created_by")})

    def _haystack(item: dict) -> str:
        parts = [item["title"], item["raw_text"], item.get("description", "")]
        parts.extend(a.get("filename", "") for a in item.get("attachments", []))
        parts.extend(a.get("text", "") or "" for a in item.get("attachments", []))
        parts.extend(q.get("question", "") for q in item.get("questions", []))
        if item.get("module_id") and mstore.get(item["module_id"]):
            parts.append(mstore.path(item["module_id"]) or "")
        return " ".join(str(x) for x in parts if x).lower()

    wanted_modules = {module_id, *mstore.descendants(module_id)} if module_id and module_id != "none" else None
    terminal = terminal.strip()

    def _module_terminal(mid: str | None) -> str:
        """模块所在的端（一路往上找到 kind=terminal 的节点），不在任何端下面返回空串。"""
        seen: set[str] = set()
        cur = mstore.get(mid) if mid else None
        while cur and cur["module_id"] not in seen:
            if cur.get("kind") == "terminal":
                return cur.get("terminal_key") or cur["name"]
            seen.add(cur["module_id"])
            cur = mstore.get(cur.get("parent_id")) if cur.get("parent_id") else None
        return ""

    out = []
    module_id_counts: dict[str, int] = {}
    for item in scope:
        if status and item["status"] != status:
            continue
        if version_id and item.get("version_id") != version_id:
            continue
        if source_type and item.get("source_type") != source_type:
            continue
        if created_by and item.get("created_by") != created_by:
            continue
        if kw and kw not in _haystack(item):
            continue
        v = _req_view(request, item)
        mod = mstore.get(item["module_id"]) if item.get("module_id") else None
        own_module = item["module_id"] if mod and not mod.get("deleted_at") else ""
        if terminal and _module_terminal(own_module) != terminal and not any(
                t.get("key") == terminal for t in ((v.get("extraction") or {}).get("terminal_summary") or {}).get("terminals") or []):
            continue
        module_id_counts[own_module] = module_id_counts.get(own_module, 0) + 1
        if module_id == "none" and own_module:
            continue
        if wanted_modules is not None and own_module not in wanted_modules:
            continue
        v.pop("raw_text", None)
        v.pop("analysis", None)
        v.pop("analysis_history", None)
        v.pop("analysis_edits", None)
        v["questions"] = len(item["questions"])
        out.append(v)
    total = len(out)
    if page_size:
        pages = max(1, -(-total // page_size))
        page = min(max(1, page), pages)
        out = out[(page - 1) * page_size: page * page_size]
    else:
        pages, page = 1, 1
    return {"requirements": out, "statuses": REQ_STATUSES, "source_types": SOURCE_TYPES,
            "total": total, "page": page, "page_size": page_size or total, "pages": pages,
            "status_counts": status_counts, "creators": creators, "module_id_counts": module_id_counts}


@router.post("/api/v1/requirements")
async def create_requirement(
    request: Request,
    project: str = Form(...),
    title: str = Form(...),
    text: str = Form(default=""),
    description: str = Form(default=""),
    version_id: str = Form(default=""),
    module_id: str = Form(default=""),
    urls: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
) -> dict:
    """新建需求：手工文本 / 粘贴原文 / 上传文件 / 链接（网页、图片、PDF、Word 直链；原文里的链接也会抓取）。

    文件与链接都逐条解析并记录失败原因，解析在后台进行。
    """
    from app.requirements import RequirementError

    links = _collect_links(urls, text)
    _require_project(request, project, "requirement.edit")
    if request.app.state.projects.get(project) is None:
        if _is_admin(request):
            request.app.state.projects.ensure([project], created_by=_operator(request))
        else:
            raise HTTPException(status_code=403, detail="无权访问该项目")
    rstore = request.app.state.requirements
    if module_id and ((request.app.state.modules.get(module_id) or {}).get("project") != project
                      or (request.app.state.modules.get(module_id) or {}).get("deleted_at")):
        raise HTTPException(status_code=400, detail="模块不属于该项目或已删除")
    if version_id and (request.app.state.versions.get(version_id) or {}).get("project") != project:
        raise HTTPException(status_code=400, detail="版本不属于该项目")
    try:
        # 原文只是一串链接时视为链接来源，不算手工文本
        rest = text
        for u in links:
            rest = rest.replace(u, "")
        has_text = bool(rest.strip())
        if has_text and (files or links):
            source_type = "mixed"
        elif files:
            source_type = "file"
        elif links:
            source_type = "link"
        else:
            source_type = "manual"
        item = rstore.create(project, title, text, created_by=_operator(request), description=description,
                             source_type=source_type, version_id=version_id or None, module_id=module_id or None,
                             has_files=bool(files) or bool(links))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if files:
        atts = await _save_attachments(files, _req_dir(item["req_id"]))
        rstore.add_attachments(item["req_id"], atts, operator=_operator(request))
        _schedule_attachment_parse(request, item["req_id"], atts)
    if links:
        latts = _link_records(links)
        rstore.add_attachments(item["req_id"], latts, operator=_operator(request))
        _schedule_link_fetch(request, item["req_id"], latts)
    logger.info("需求已创建：{}「{}」（{}，附件 {}，链接 {}，后台解析）", item["req_id"], item["title"], project,
                len(files), len(links))
    _schedule_requirement_ingest(request.app, item["req_id"], _operator(request))
    return _req_view(request, rstore.get(item["req_id"]))


@router.get("/api/v1/requirements/writing-guide")
async def requirement_writing_guide() -> dict:
    """需求文档编写规范与模板（给产品方）：规则逐条编号、数值明确、状态流转成表，AI 分析才有可核验的依据。"""
    from app.config import BASE_DIR

    path = BASE_DIR / "app" / "web" / "requirement-guide.md"
    return {"markdown": path.read_text(encoding="utf-8") if path.exists() else "（规范文件缺失）", "filename": "需求文档编写规范.md"}


@router.get("/api/v1/requirements/same-files")
async def requirements_with_same_files(request: Request, project: str, filename: list[str] = Query(default=[])) -> dict:
    """新建需求前查重：同项目里已有哪些需求带同名附件（同一份文档再上传多半是新版本或重复导入）。
    返回按创建时间倒序的匹配需求与对上的文件名，前端据此问「替换到已有需求的附件」还是「仍新建」。"""
    from app.requirements import REQ_STATUSES

    _require_project(request, project, "requirement.view")
    wanted = {f.strip() for f in filename if f and f.strip()}
    if not wanted:
        return {"matches": []}
    out = []
    for r in request.app.state.requirements.list(project):
        hit = sorted({a.get("filename") for a in r.get("attachments") or [] if a.get("filename") in wanted})
        if hit:
            out.append({"req_id": r["req_id"], "title": r["title"], "status": r["status"],
                        "status_label": REQ_STATUSES.get(r["status"], r["status"]), "created_at": r["created_at"],
                        "created_by": r.get("created_by"), "task_count": len(r.get("tasks") or []), "filenames": hit,
                        "question_count": len(r.get("questions") or []), "has_extraction": bool(r.get("extraction"))})
    return {"matches": out}


@router.get("/api/v1/requirements/{req_id}")
async def get_requirement(request: Request, req_id: str) -> dict:
    item = _req(request, req_id, "requirement.view")
    view = _req_view(request, item, with_trace=True)
    view["attachments"] = [{**{k: v for k, v in a.items() if k != "text"}, "preview": (a.get("text") or "")[:3000]}
                           for a in item["attachments"]]
    return view


class RequirementUpdateBody(BaseModel):
    title: str | None = None
    description: str | None = None   # 人工补充（独立于原文）
    version_id: str | None = None
    module_id: str | None = None
    status: str | None = None        # 仅允许 done / archived / designing 之间人工流转


@router.put("/api/v1/requirements/{req_id}")
async def update_requirement(request: Request, req_id: str, body: RequirementUpdateBody) -> dict:
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.edit")
    if body.status and body.status not in ("done", "archived", "designing"):
        raise HTTPException(status_code=400, detail="状态只能人工流转为 设计中 / 已完成 / 已归档")
    if body.module_id and ((request.app.state.modules.get(body.module_id) or {}).get("project") != item["project"]
                           or (request.app.state.modules.get(body.module_id) or {}).get("deleted_at")):
        raise HTTPException(status_code=400, detail="模块不属于该项目或已删除")
    if body.version_id and (request.app.state.versions.get(body.version_id) or {}).get("project") != item["project"]:
        raise HTTPException(status_code=400, detail="版本不属于该项目")
    fields = body.model_dump(exclude_none=True)
    for k in ("module_id", "version_id"):  # 传空串表示清除
        if k in fields and fields[k] == "":
            item[k] = None
            fields.pop(k)
    try:
        item = request.app.state.requirements.update(req_id, operator=_operator(request), **fields)
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if "title" in fields or "module_id" in fields:  # 来源名 / 模块层随之变化：清掉旧沉淀后重新沉淀
        _accumulator(request.app).forget(req_id)
        _schedule_requirement_ingest(request.app, req_id, _operator(request))
    return _req_view(request, item)


@router.delete("/api/v1/requirements/{req_id}")
async def delete_requirement(request: Request, req_id: str, force: bool = False) -> dict:
    """逻辑删除（核心规则 20）：进回收站可恢复。

    已发起测试设计（关联任务）的需求默认拦截，force=true 才删：任务与用例保留，任务上标记来源需求已删除；
    依赖关系图中指向该需求的边一并清理。
    """
    item = _req(request, req_id, "requirement.edit")
    _require_delete(request)
    linked = [t for t in item.get("tasks") or [] if request.app.state.tasks.get(t) is not None]
    if linked and not force:
        raise HTTPException(status_code=409, detail=f"该需求已发起 {len(linked)} 个测试设计任务；确认删除后任务与用例保留，仅失去来源追溯")
    rstore = request.app.state.requirements
    rstore.delete(req_id, operator=_operator(request))
    _accumulator(request.app).forget(req_id)  # 自动沉淀的知识随需求删除
    tstore = request.app.state.tasks
    for tid in linked:
        rec = tstore.get(tid)
        if rec is not None and rec.context is not None:
            gone = [x for x in rec.context.get("deleted_requirement_ids") or [] if x != req_id] + [req_id]
            rec.context["deleted_requirement_ids"] = gone
            # 多需求合并的任务：全部来源需求都删除了才算失去来源
            all_ids = rec.context.get("requirement_ids") or [rec.context.get("requirement_id")]
            rec.context["requirement_deleted"] = all(x in gone for x in all_ids if x)
            tstore.save(rec)
    alive = {r["req_id"] for r in rstore.list(item["project"])}
    request.app.state.dependencies.prune(item["project"], "requirement", alive)
    logger.info("需求已删除：{}「{}」（关联任务 {} 个）", req_id, item["title"], len(linked))
    return {"deleted": req_id, "linked_tasks": len(linked)}


class MergeBody(BaseModel):
    into: str


@router.post("/api/v1/requirements/{req_id}/merge")
async def merge_requirement(request: Request, req_id: str, body: MergeBody) -> dict:
    """合并需求（同一份文档重复导入的治理）：本需求的任务 / 附件 / 待确认事项并入目标需求，本需求进回收站并标记合并去向；
    依赖关系图中的边一并改指向目标。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    _req(request, body.into, "requirement.edit")
    try:
        into = request.app.state.requirements.merge(req_id, body.into, operator=_operator(request), tasks=request.app.state.tasks)
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.app.state.dependencies.remap(into["project"], "requirement", req_id, body.into)
    logger.info("需求 {} 已合并到 {}（{}）", req_id, body.into, into["project"])
    return _req_view(request, into)


@router.post("/api/v1/requirements/{req_id}/restore")
async def restore_requirement(request: Request, req_id: str) -> dict:
    from app.requirements import RequirementError

    item = request.app.state.requirements.get(req_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"需求不存在: {req_id}")
    _require_project(request, item["project"], "requirement.edit")
    try:
        item = request.app.state.requirements.restore(req_id)
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    tstore = request.app.state.tasks
    for tid in item.get("tasks") or []:  # 恢复后关联任务重新获得来源追溯
        rec = tstore.get(tid)
        if rec is not None and rec.context and req_id in (rec.context.get("deleted_requirement_ids") or []):
            rec.context["deleted_requirement_ids"] = [x for x in rec.context["deleted_requirement_ids"] if x != req_id]
            rec.context["requirement_deleted"] = False
            tstore.save(rec)
    _schedule_requirement_ingest(request.app, req_id, _operator(request))
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/attachments")
async def add_requirement_attachments(
    request: Request, req_id: str, files: list[UploadFile] = File(default=[]), urls: str = Form(default="")
) -> dict:
    """追加附件：文件或链接（每行一个）。"""
    item = _req(request, req_id, "requirement.edit")
    links = _collect_links(urls)
    if not files and not links:
        raise HTTPException(status_code=400, detail="请选择文件或填写链接")
    if files:
        atts = await _save_attachments(files, _req_dir(req_id))
        item = request.app.state.requirements.add_attachments(req_id, atts, operator=_operator(request))
        _schedule_attachment_parse(request, req_id, atts)
    if links:
        latts = _link_records(links)
        item = request.app.state.requirements.add_attachments(req_id, latts, operator=_operator(request))
        _schedule_link_fetch(request, req_id, latts)
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/attachments/{att_id}/reparse")
async def reparse_requirement_attachment(request: Request, req_id: str, att_id: str) -> dict:
    """重新解析失败附件（5.4）。"""
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.edit")
    att = next((a for a in item["attachments"] if a["att_id"] == att_id), None)
    if att is None:
        raise HTTPException(status_code=404, detail=f"附件不存在: {att_id}")
    if att.get("parsing"):
        raise HTTPException(status_code=409, detail="该附件正在解析中")
    if att.get("source_url") and (not att.get("stored") or not Path(att["stored"]).exists()):
        # 链接附件下载失败过：重新抓取
        item = request.app.state.requirements.replace_attachment(req_id, att_id, {"parsing": True, "error": None})
        _schedule_link_fetch(request, req_id, [att])
        return _req_view(request, item)
    if not att.get("stored") or not Path(att["stored"]).exists():
        raise HTTPException(status_code=409, detail="原文件已不存在，请重新上传")
    try:
        item = request.app.state.requirements.replace_attachment(
            req_id, att_id, {"parsing": True, "parsed": False, "error": None})
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _schedule_attachment_parse(request, req_id, [{"att_id": att_id, "stored": att["stored"], "parsing": True}])
    return _req_view(request, item)


@router.delete("/api/v1/requirements/{req_id}/attachments/{att_id}")
async def delete_requirement_attachment(request: Request, req_id: str, att_id: str) -> dict:
    """删除附件（换新版本文档时先删同名旧附件再追加）：解析中 / 提取中不允许；文件一并删掉。
    删了之后整理稿与分析的输入指纹变化，页面按「已过期」提示重新提取 / 分析；底稿人工决定在重提时按原句沿用。"""
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.edit")
    att = next((a for a in item["attachments"] if a["att_id"] == att_id), None)
    if att is None:
        raise HTTPException(status_code=404, detail=f"附件不存在: {att_id}")
    if att.get("parsing"):
        raise HTTPException(status_code=409, detail="该附件正在解析中，解析完成后再删")
    if item.get("extracting"):
        raise HTTPException(status_code=409, detail="需求提取进行中，完成后再删附件")
    try:
        item = request.app.state.requirements.remove_attachment(req_id, att_id, operator=_operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if att.get("stored"):
        try:
            Path(att["stored"]).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("附件文件删除失败 {}：{}", att["stored"], e)
    return _req_view(request, item)


@router.get("/api/v1/requirements/{req_id}/attachments/{att_id}/text")
async def requirement_attachment_text(request: Request, req_id: str, att_id: str) -> dict:
    """附件解析全文（页面文字按控件带编号、表格行、流程块、独立区域标记、图片理解块）：页面按文档格式渲染查看。"""
    item = _req(request, req_id, "requirement.view")
    for a in item.get("attachments") or []:
        if a.get("att_id") == att_id:
            return {"att_id": att_id, "filename": a.get("filename"), "parsed": bool(a.get("parsed")), "text": a.get("text") or ""}
    raise HTTPException(status_code=404, detail=f"附件不存在: {att_id}")


@router.get("/api/v1/requirements/{req_id}/attachments/{att_id}")
async def download_requirement_attachment(request: Request, req_id: str, att_id: str) -> FileResponse:
    item = _req(request, req_id, "requirement.view")
    att = next((a for a in item["attachments"] if a["att_id"] == att_id), None)
    if att is None or not att.get("stored") or not Path(att["stored"]).exists():
        raise HTTPException(status_code=404, detail="附件不存在")
    return FileResponse(att["stored"], filename=att["filename"])


class ExtractBody(BaseModel):
    model: str | None = None
    ignore_warnings: bool = False
    background: bool = False   # 立即返回、后台提取，页面轮询 extraction_status（提取要几分钟，同步等会被网关 / 负载均衡的空闲超时掐断）


class ExtractionTextBody(BaseModel):
    text: str


@router.post("/api/v1/requirements/{req_id}/extract")
async def extract_requirement(request: Request, req_id: str, body: ExtractBody | None = None) -> dict:
    """需求提取（分析前置）：从原文与全部附件逐字摘录需求内容，按模块归整为整理稿；AI 分析与测试设计以整理稿为准。
    附件解析完成后会自动提取一次；这里是手动（重新）提取，可指定模型。"""
    item = _req(request, req_id, "requirement.ai")
    _require_attachments_ready(item)
    body = body or ExtractBody()
    _require_content_ok(item, body.ignore_warnings)
    if item.get("extracting"):
        raise HTTPException(status_code=409, detail="需求提取正在进行中")
    _ai_ctx(request, project=item["project"], requirement_id=req_id)
    if body.background:
        app, by = request.app, _operator(request)
        _require_known_models(app, body.model)
        item = app.state.requirements.set_extracting(req_id, True)

        async def _job() -> None:
            try:
                await _run_extraction(app, req_id, body.model, by)
            except Exception as e:   # 失败原因已由 _run_extraction 落到 extraction_error，页面轮询可见
                logger.warning("需求 {} 后台提取失败：{}", req_id, e)

        _spawn_bg(app, _job())
        request.state.audit_detail = "后台提取已开始"
        return _req_view(request, item)
    try:
        item = await _run_extraction(request.app, req_id, body.model, _operator(request))
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"需求提取失败：{e}")
    m = item["extraction"]["meta"]
    request.state.audit_detail = f"整理稿 {m.get('chars')} 字 / {m.get('modules')} 模块 {m.get('checked')} 条，未逐字找到 {m.get('unverified')}"
    return _req_view(request, item)


@router.put("/api/v1/requirements/{req_id}/extraction")
async def edit_requirement_extraction(request: Request, req_id: str, body: ExtractionTextBody) -> dict:
    """人工修改整理稿（AI 版本留档）；改后已有分析结果标过期。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.edit_extraction(req_id, body.text, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


class ExtractionItemBody(BaseModel):
    item_id: str
    action: str            # ok 核对通过 / edit 修改 / delete 删除
    text: str | None = None


@router.post("/api/v1/requirements/{req_id}/extraction/items")
async def review_requirement_extraction_item(request: Request, req_id: str, body: ExtractionItemBody) -> dict:
    """整理稿逐条审核：核对通过 / 修改（改后重新对照材料核验）/ 删除。改动后正文按结构重生成，已有分析标过期。"""
    from app.agents.analysis import normalize
    from app.agents.extraction import strict_normalize, verify_text
    from app.requirements import RequirementError, source_materials

    item = _req(request, req_id, "requirement.edit")
    verified = None
    if body.action == "edit" and (body.text or "").strip():
        materials = source_materials(item)
        verified = verify_text(body.text.strip(), normalize(materials), strict_normalize(materials))
    try:
        item = request.app.state.requirements.review_extraction_item(req_id, body.item_id, body.action, body.text, verified, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = f"{body.action} {body.item_id}"
    return _req_view(request, item)


class ExtractionTerminalBody(BaseModel):
    section: str      # 顶层章节键（文件夹名或页面名，与三端汇总里一致）
    terminal: str     # 端：h5 / game_admin / merchant_admin / common / other，或文档自有的端的名称（没有就新建，≤ 16 字）


@router.post("/api/v1/requirements/{req_id}/extraction/terminals")
async def set_requirement_extraction_terminal(request: Request, req_id: str, body: ExtractionTerminalBody) -> dict:
    """按端汇总里把某个章节改到别的端（模型判错或没判的）；端可以是这份文档已有的端，也可以写一个新名称新建。
    之后发起的测试设计按改后的端归测试点；已发起的任务不回改。"""
    from app.terminals import CUSTOM_NAME_MAX, resolve_key

    item = _req(request, req_id, "requirement.edit")
    ex = item.get("extraction") or {}
    if not ex.get("modules"):
        raise HTTPException(status_code=409, detail="整理稿没有逐条结构，不能按章节归端")
    term = resolve_key(body.terminal)
    if term is None or term == "e2e":
        raise HTTPException(status_code=400, detail=f"端无效：{body.terminal}（填端清单里的端，或不超过 {CUSTOM_NAME_MAX} 个字的端名称；章节不能归「端到端」）")
    section = body.section.strip()
    view = _extraction_view(item) or {}
    if section not in (view.get("section_terminals") or {}):
        raise HTTPException(status_code=404, detail=f"整理稿里没有章节「{section}」")
    rstore = request.app.state.requirements
    item = rstore.set_extraction_terminal(req_id, section, term, by=_operator(request))
    _sync_project_terminals(request.app, item, _operator(request))
    request.state.audit_detail = f"章节「{section}」→ {term}"
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/extraction/terminals/detect")
async def detect_requirement_extraction_terminals(request: Request, req_id: str, body: ExtractBody | None = None) -> dict:
    """重新识别端：让模型从现有整理稿里重新识别这份需求有哪些端并归类（一次调用，不重新提取）。人工改过的章节保持不动。
    用于升级前提取的整理稿（当时只能在固定的端里选），或端识别得不对想换个模型再判。"""
    from app.agents.quality import run_terminal_classify
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.ai")
    ex = item.get("extraction") or {}
    if not ex.get("modules"):
        raise HTTPException(status_code=409, detail="整理稿没有逐条结构，不能按章节归端")
    if item.get("extracting"):
        raise HTTPException(status_code=409, detail="需求提取正在进行中")
    _ai_ctx(request, project=item["project"], requirement_id=req_id)
    model = (body.model if body else None) or get_settings().requirement_extract_model or None
    try:
        tc = await run_terminal_classify(request.app.state.llm, ex["modules"], model, _project_terminal_options(request.app, item.get("project")))
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"识别端失败：{e}")
    try:
        item = request.app.state.requirements.redetect_extraction_terminals(
            req_id, tc["terminals"], tc["reasons"], tc.get("notes") or {}, by=_operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=409, detail=str(e))
    _sync_project_terminals(request.app, item, _operator(request))
    view = _extraction_view(item) or {}
    ends = [t["label"] for t in (view.get("terminal_summary") or {}).get("terminals") or []]
    request.state.audit_detail = f"重新识别端：{' / '.join(ends) or '无'}（{len(tc['terminals'])} 个章节由模型判定）"
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/extraction/review-done")
async def finish_requirement_extraction_review(request: Request, req_id: str) -> dict:
    """标记整理稿已审核（⚠ 条目都处理过才允许）。之后逐条改动会取消该标记。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.finish_extraction_review(req_id, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


def _extraction_view(item: dict) -> dict | None:
    """需求详情里的整理稿：底稿只带统计，逐单元明细走 GET .../extraction/ledger（上千行，不随详情每次返回）。
    有逐条结构的正文按当前成稿规则现算（页面顺序、表格 / 流程块、文头随代码升级即时生效，不用重新提取）。"""
    ex = item.get("extraction")
    if not ex:
        return ex
    import copy

    from app.agents.extraction import extraction_markdown, outline_view
    from app.requirements import extraction_head, tidy_modules

    led = ex.get("ledger") or {}
    out = {**ex, "ledger": {"stats": led.get("stats"), "image": led.get("image"), "inherited": led.get("inherited")}, "outline": None}
    if ex.get("modules"):
        from app.terminals import section_terminals, terminal_options, terminal_summary

        view = copy.deepcopy(item)   # 在副本上按当前规则收口（草稿只认独立区域、流程框不重复），不改库里的数据
        tidy_modules(view)
        mods = view["extraction"]["modules"]
        out["modules"], out["outline"] = mods, outline_view(mods)   # 页面 › 区块 › 条目层级，页面按这个渲染
        out["text"] = extraction_markdown(mods, ex.get("dropped"), head=extraction_head(view))
        # 按端汇总：端由模型从文档里识别（端清单里的端，或按文档叫法新建的），顶层章节归端（模型判定 / 人工改 / 关键词兜底），
        # 每个端有哪些页面、多少区块与条目；可选的端 = 端清单 + 这份文档自有的端
        out["section_terminals"] = section_terminals(out["outline"], ex.get("terminals") or {})
        out["terminal_summary"] = terminal_summary(out["outline"], ex.get("terminals") or {})
        out["terminal_options"] = terminal_options(out["section_terminals"].values(), with_e2e=False)
    return out


@router.get("/api/v1/requirements/{req_id}/extraction/ledger")
async def get_requirement_extraction_ledger(request: Request, req_id: str) -> dict:
    """底稿核对：材料每一行（Axure 行带控件编号）的去向——收录 / 排除（原因、判定方）/ 待处理，按页面分组。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.view")
    try:
        return request.app.state.requirements.ledger_view(req_id)
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))


class LedgerUnitBody(BaseModel):
    uid: str
    action: str            # include 按原句收进整理稿 / exclude 人工排除 / confirm 需复核的已看过
    reason: str | None = None


@router.post("/api/v1/requirements/{req_id}/extraction/ledger")
async def review_requirement_extraction_ledger(request: Request, req_id: str, body: LedgerUnitBody) -> dict:
    """底稿核对：把排除 / 待处理的单元按原句收进整理稿，或把兜底 / 待处理的单元记为人工排除，或确认需复核句已看过。
    收录 / 排除后已有分析标过期；确认不改整理稿。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.review_ledger_unit(req_id, body.uid, body.action, body.reason, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = f"{body.action} {body.uid}"
    return _req_view(request, item)


def _extraction_version_brief(ex: dict, index: int | None) -> dict:
    m = ex.get("meta") or {}
    return {"index": index, "id": m.get("id"), "at": m.get("at"), "by": m.get("by"), "auto": m.get("auto"), "model": m.get("model"),
            "ledger": (ex.get("ledger") or {}).get("stats"),
            "rev": m.get("rev", 0), "chars": len(ex.get("text") or ""), "modules": m.get("modules"), "checked": m.get("checked"),
            "unverified": m.get("unverified"), "edited": ex.get("edited"), "reviewed": ex.get("reviewed"),
            "restored_from": m.get("restored_from"), "has_items": bool(ex.get("modules"))}


@router.get("/api/v1/requirements/{req_id}/extraction/history")
async def list_requirement_extraction_history(request: Request, req_id: str) -> dict:
    """整理稿版本：当前版 + 历史版（最新在前），各版元数据；正文与差异用 /history/{index} 取。"""
    item = _req(request, req_id, "requirement.view")
    hist = item.get("extraction_history") or []
    return {"current": _extraction_version_brief(item["extraction"], None) if item.get("extraction") else None,
            "history": [_extraction_version_brief(ex, i) for i, ex in reversed(list(enumerate(hist)))]}


@router.get("/api/v1/requirements/{req_id}/extraction/history/{index}")
async def get_requirement_extraction_version(request: Request, req_id: str, index: int) -> dict:
    """某个历史版本的正文，以及与当前版的逐行差异（added：当前有、历史没有；removed：历史有、当前没有）。"""
    import difflib

    item = _req(request, req_id, "requirement.view")
    hist = item.get("extraction_history") or []
    if index < 0 or index >= len(hist):
        raise HTTPException(status_code=404, detail="历史版本不存在")
    old = hist[index]
    cur_lines = ((item.get("extraction") or {}).get("text") or "").split("\n")
    old_lines = (old.get("text") or "").split("\n")
    added, removed = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, cur_lines, autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            removed.extend(l for l in old_lines[i1:i2] if l.strip())
        if tag in ("replace", "insert"):
            added.extend(l for l in cur_lines[j1:j2] if l.strip())
    return {**_extraction_version_brief(old, index), "text": old.get("text") or "", "diff": {"added": added, "removed": removed}}


class ExtractionRestoreBody(BaseModel):
    index: int


@router.post("/api/v1/requirements/{req_id}/extraction/restore")
async def restore_requirement_extraction(request: Request, req_id: str, body: ExtractionRestoreBody) -> dict:
    """恢复某个历史版本为当前整理稿（当前版进历史）；已有分析标过期。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.restore_extraction(req_id, body.index, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


@router.delete("/api/v1/requirements/{req_id}/extraction")
async def delete_requirement_extraction(request: Request, req_id: str) -> dict:
    """删除整理稿：分析与设计退回使用原始材料（下次分析若开着自动提取会再提一次）。"""
    _req(request, req_id, "requirement.edit")
    item = request.app.state.requirements.clear_extraction(req_id, _operator(request))
    return _req_view(request, item)


class AnalyzeBody(BaseModel):
    model: str | None = None
    reviewer_model: str | None = None   # 独立复核用的模型；空则与分析模型相同
    review: bool | None = None          # 空则按系统设置（TIANGONG_ANALYSIS_REVIEW）
    ignore_warnings: bool = False       # 附件内容疑似非需求文本时，人工确认后仍继续
    background: bool = False            # 立即返回、后台分析，页面轮询 analysis_status（分析要几分钟，同步等会被网关 / 负载均衡的空闲超时掐断）


@router.post("/api/v1/requirements/{req_id}/analyze")
async def analyze_requirement_ai(request: Request, req_id: str, body: AnalyzeBody | None = None) -> dict:
    """AI 需求分析（5.5）：11 项结构化输出，独立于原文保存；待确认事项进入确认流。
    `background` 为真时立即返回（analysis_status = running），后台跑完落库，失败原因记 analysis_error，页面轮询需求详情即可。"""
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.ai")
    _require_attachments_ready(item)
    body = body or AnalyzeBody()
    _require_content_ok(item, body.ignore_warnings)
    if item.get("analyzing"):
        raise HTTPException(status_code=409, detail="AI 分析正在进行中，完成后再操作")
    app, rstore = request.app, request.app.state.requirements
    _ai_ctx(request, project=item["project"], requirement_id=req_id)
    if not body.background:
        rstore.set_analyzing(req_id, True, by=_operator(request))
        try:
            item = await _run_analysis(request, item, body)
        except BaseException as e:   # 含请求被取消：标记必须清掉，否则这份需求再也点不了分析
            try:
                rstore.set_analyzing(req_id, False, error=None if isinstance(e, HTTPException) and e.status_code < 500 else _analysis_error(e))
            except RequirementError:
                pass
            raise
        return _req_view(request, item)
    from app.requirements import extraction_current, extraction_wanted

    if get_settings().requirement_extract and extraction_wanted(item) and not extraction_current(item) and item.get("extracting"):
        raise HTTPException(status_code=409, detail="需求提取正在进行中，完成后再操作")
    _require_known_models(app, body.model, body.reviewer_model)
    item = rstore.set_analyzing(req_id, True, by=_operator(request))

    async def _job() -> None:
        try:
            await _run_analysis(request, rstore.get(req_id) or item, body)
        except BaseException as e:
            logger.warning("需求 {} 后台 AI 分析失败：{}", req_id, _analysis_error(e))
            try:
                rstore.set_analyzing(req_id, False, error=_analysis_error(e))
            except RequirementError:
                pass   # 需求已被删除
            if not isinstance(e, Exception):
                raise

    _spawn_bg(app, _job())
    request.state.audit_detail = "后台分析已开始"
    return _req_view(request, item)


def _analysis_error(e: BaseException) -> str:
    return (str(e.detail) if isinstance(e, HTTPException) else str(e) or type(e).__name__)[:300]


async def _run_analysis(request: Request, item: dict, body: AnalyzeBody) -> dict:
    """AI 分析本体：需要时先提取整理稿 → 分析 → 落库 → 推荐答案。同步与后台两种调用共用；失败抛 HTTPException。"""
    from app.agents import run_requirement_analysis
    from app.requirements import design_brief

    req_id = item["req_id"]
    item = await _ensure_extraction(request, item, body.model)
    text = design_brief({**item, "analysis": None, "questions": []})
    if not text.strip():
        raise HTTPException(status_code=400, detail="需求原文为空（文件解析失败时请先重新解析）")
    refs, knowledge_n = await _analysis_knowledge(request.app, text, item["project"], req_id)
    try:
        analysis = await run_requirement_analysis(text, request.app.state.llm, model=body.model, knowledge_refs=refs,
                                                  review=body.review, reviewer_model=body.reviewer_model)
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    meta = {"id": uuid.uuid4().hex[:8], "model": analysis.get("model_name"), "chunks": analysis.get("chunks"),
            "inputs": _analysis_inputs(item),
            "by": _operator(request), "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "knowledge": knowledge_n, "verification": analysis.get("verification"), "review": analysis.get("review")}
    item = request.app.state.requirements.set_analysis(req_id, analysis, meta)
    v, r = meta.get("verification") or {}, meta.get("review") or {}
    logger.info("需求 {} AI 分析完成：待确认 {} 项，核验降级 {}，复核质疑 {}，复核补充 {}（{}）", req_id,
                len(analysis.get("open_questions") or []), v.get("demoted", 0), (r.get("wrong", 0) + r.get("unsupported", 0)),
                r.get("added", 0), meta["model"])
    if get_settings().question_suggest and request.app.state.requirements.open_questions(item):
        try:   # 推荐答案：故障只记日志，不影响分析结果
            item, _ = await _suggest_question_answers(request, item, body.model)
        except Exception as e:
            logger.warning("需求 {} 待确认事项推荐答案故障，跳过：{}", req_id, e)
    return item


async def _suggest_question_answers(request: Request, item: dict, model: str | None) -> tuple[dict, int]:
    """给未确认的待确认事项拟推荐答案（Prompt question_suggest）：原文 = 整理稿 + 人工补充 + 已确认结论（不含 AI 分析要点），
    历史结论 = 同项目其他需求已确认的问题；写到 `suggested_answer`，页面预填、人确认才算。返回 (需求, 写上几条)。"""
    from app.agents.quality import run_question_suggest
    from app.requirements import design_brief

    rstore = request.app.state.requirements
    questions = rstore.open_questions(item)
    if not questions:
        return item, 0
    text = design_brief({**item, "analysis": None})
    out = await run_question_suggest(request.app.state.llm, text, questions, rstore.confirmed_question_pool(item), model)
    return rstore.set_question_suggestions(item["req_id"], out["suggestions"], model=model, by=_operator(request))


class SuggestBody(BaseModel):
    model: str | None = None


@router.post("/api/v1/requirements/{req_id}/questions/suggest")
async def suggest_requirement_questions(request: Request, req_id: str, body: SuggestBody | None = None) -> dict:
    """待确认事项推荐答案：对全部未确认事项按原文 › 历史结论 › 行业惯例各拟一个确定答案 + 依据 + 风险 + 置信度，
    写到事项的 `suggested_answer`（页面预填、人点确认才算）。AI 分析完成后默认已自动跑过（配置 question_suggest）。"""
    item = _req(request, req_id, "requirement.ai")
    _ai_ctx(request, project=item["project"], requirement_id=req_id)
    if not request.app.state.requirements.open_questions(item):
        raise HTTPException(status_code=409, detail="没有未确认的待确认事项")
    try:
        item, n = await _suggest_question_answers(request, item, (body or SuggestBody()).model)
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    request.state.audit_detail = f"推荐答案 {n} 条"
    return {"suggested": n, "requirement": _req_view(request, item)}


class ReassessBody(BaseModel):
    model: str | None = None
    background: bool = True


def _source_backed(q: dict) -> bool:
    """推荐答案在材料里有逐字依据（依据 = 原文且引文核验通过）：补充了规则后重新评估，这类事项可以直接确认。"""
    s = q.get("suggested_answer") or {}
    return q.get("status") == "open" and bool(s.get("answer")) and s.get("basis") == "原文" and not s.get("unverified")


@router.post("/api/v1/requirements/{req_id}/questions/reassess")
async def reassess_requirement_questions(request: Request, req_id: str, body: ReassessBody | None = None) -> dict:
    """待确认事项重新评估：补充了规则（人工补充 / 改整理稿 / 确认了别的事项）之后，按最新材料把全部未确认事项重新过一遍，
    每条重新拟答案 + 依据；材料里已有逐字依据的（依据 = 原文且引文核验通过）单独统计，页面可一键确认（POST …/confirm-suggested）。
    默认后台执行：立即返回，状态在需求的 `questions_assess`（running / done / failed），页面轮询需求详情。"""
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.ai")
    body = body or ReassessBody()
    app, rstore, by = request.app, request.app.state.requirements, _operator(request)
    if (item.get("questions_assess") or {}).get("status") == "running":
        raise HTTPException(status_code=409, detail="重新评估正在进行中，完成后再操作")
    if item.get("analyzing"):
        raise HTTPException(status_code=409, detail="AI 分析正在进行中，完成后再操作")
    asked = len(rstore.open_questions(item))
    if not asked:
        raise HTTPException(status_code=409, detail="没有未确认的待确认事项")
    _require_known_models(app, body.model)
    _ai_ctx(request, project=item["project"], requirement_id=req_id, purpose="待确认事项重新评估")
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    item = rstore.set_questions_assess(req_id, {"status": "running", "by": by, "at": started, "asked": asked})

    async def _job() -> dict:
        try:
            cur, n = await _suggest_question_answers(request, rstore.get(req_id) or item, body.model)
            backed = [q["q_id"] for q in rstore.open_questions(cur) if _source_backed(q)]
            done = rstore.set_questions_assess(req_id, {
                "status": "done", "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": body.model,
                "asked": asked, "suggested": n, "source_backed": len(backed)})
            logger.info("需求 {} 待确认事项重新评估：{} 项未确认，{} 项有推荐，其中 {} 项材料里有逐字依据", req_id, asked, n, len(backed))
            return done
        except BaseException as e:
            logger.warning("需求 {} 待确认事项重新评估失败：{}", req_id, _analysis_error(e))
            try:
                rstore.set_questions_assess(req_id, {"status": "failed", "by": by, "at": started, "asked": asked, "error": _analysis_error(e)})
            except RequirementError:
                pass   # 需求已被删除
            raise

    if body.background:
        async def _bg() -> None:
            try:
                await _job()
            except Exception:
                pass   # 原因已落到 questions_assess.error

        _spawn_bg(app, _bg())
        request.state.audit_detail = f"重新评估 {asked} 项（后台）"
        return _req_view(request, item)
    try:
        item = await _job()
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    request.state.audit_detail = f"重新评估 {asked} 项，{item['questions_assess']['source_backed']} 项材料里有依据"
    return _req_view(request, item)


class ConfirmSuggestedBody(BaseModel):
    q_ids: list[str] = Field(min_length=1, max_length=500)


@router.post("/api/v1/requirements/{req_id}/questions/confirm-suggested")
async def confirm_suggested_questions(request: Request, req_id: str, body: ConfirmSuggestedBody) -> dict:
    """批量采纳：选中的未确认事项按各自的 AI 推荐答案记为已确认（一次落库，逐条留痕）。"""
    _req(request, req_id, "requirement.edit")
    item, n = request.app.state.requirements.confirm_suggested(req_id, body.q_ids, operator=_operator(request))
    request.state.audit_detail = f"批量采纳 AI 推荐并确认 {n} 项"
    return {"confirmed": n, "requirement": _req_view(request, item)}


class AnalysisBatchConfirmBody(BaseModel):
    project: str | None = None


def _batch_confirm_scope(request: Request, project: str | None) -> list[dict]:
    """批量确认范围：指定项目须有需求编辑权限；不指定则系统管理员对全部项目。"""
    if project:
        _require_project(request, project, "requirement.edit")
        return request.app.state.requirements.list(project=project)
    _require_admin(request)
    return request.app.state.requirements.list()


def _batch_confirm_classify(request: Request, items: list[dict]) -> dict:
    rstore = request.app.state.requirements
    out = {"pending": [], "confirmed": [], "no_analysis": [], "review_pending": []}
    for item in items:
        if not item.get("analysis"):
            out["no_analysis"].append(item)
        elif item.get("analysis_confirmed") and not rstore.analysis_confirmed_stale(item):
            out["confirmed"].append(item)
        elif _review_pending(item.get("analysis")):
            out["review_pending"].append(item)   # 与单条确认同一规则：复核质疑没处理完的不能确认、不能沉淀
        else:
            out["pending"].append(item)
    return out


@router.get("/api/v1/requirements/analysis/batch-confirm")
async def preview_batch_confirm_analysis(request: Request, project: str | None = None) -> dict:
    """批量确认前预览：待确认（含已确认旧版本）/ 已确认 / 未分析 / 复核质疑未处理 的需求数。"""
    groups = _batch_confirm_classify(request, _batch_confirm_scope(request, project))
    return {"project": project, **{k: len(v) for k, v in groups.items()},
            "pending_titles": [x.get("title") or x["req_id"] for x in groups["pending"][:20]]}


@router.post("/api/v1/requirements/analysis/batch-confirm")
async def batch_confirm_requirement_analysis(request: Request, body: AnalysisBatchConfirmBody | None = None) -> dict:
    """存量需求的分析结果批量确认并沉淀到知识库：已分析且未确认（或确认的是旧版本）的全部确认，
    未分析 / 已确认当前版本的跳过；沉淀后台串行执行。"""
    project = body.project if body else None
    groups = _batch_confirm_classify(request, _batch_confirm_scope(request, project))
    rstore = request.app.state.requirements
    by = _operator(request)
    confirmed = []
    for item in groups["pending"]:
        rstore.confirm_analysis(item["req_id"], by)
        confirmed.append({"req_id": item["req_id"], "title": item.get("title") or item["req_id"], "project": item["project"]})
    skipped = ([{"req_id": x["req_id"], "title": x.get("title") or x["req_id"], "reason": "未分析"} for x in groups["no_analysis"]]
               + [{"req_id": x["req_id"], "title": x.get("title") or x["req_id"], "reason": "已确认"} for x in groups["confirmed"]]
               + [{"req_id": x["req_id"], "title": x.get("title") or x["req_id"], "reason": "复核质疑未处理"} for x in groups["review_pending"]])
    if confirmed:
        acc = _accumulator(request.app)
        ids = [x["req_id"] for x in confirmed]

        async def _job() -> None:
            for rid in ids:  # 串行：Embedding 走外部接口，避免并发打爆配额
                item = rstore.get(rid)
                if item is not None:
                    try:
                        await acc.ingest_requirement_entity(item, by)
                    except Exception as e:
                        logger.warning("知识沉淀失败（需求 {}）：{}", rid, e)

        acc.schedule("batch-confirm:" + (project or "*"), _job)
    request.state.audit_detail = f"确认 {len(confirmed)} 条，跳过 {len(skipped)} 条" + (f"（项目 {project}）" if project else "（全部项目）")
    logger.info("需求分析结果批量确认：{}，确认 {} 条 / 跳过 {} 条", project or "全部项目", len(confirmed), len(skipped))
    return {"confirmed": confirmed, "skipped": skipped}


@router.post("/api/v1/requirements/{req_id}/analysis/confirm")
async def confirm_requirement_analysis(request: Request, req_id: str) -> dict:
    """人工确认当前 AI 分析结果：快照留存并沉淀到项目知识库（规则 / 边界 / 状态 / 权限 → 业务规则库，
    功能 / 流程 / 前置 / 依赖 / 风险 → 需求文档库）；重新分析后需再次确认才会更新知识库。"""
    from app.requirements import RequirementError

    item = _req(request, req_id, "requirement.edit")
    pending = _review_pending(item.get("analysis"))
    if pending:
        raise HTTPException(status_code=409, detail=f"还有 {pending} 条独立复核质疑的条目未处理（采纳改正 / 修改 / 删除 / 忽略后再确认）")
    try:
        item = request.app.state.requirements.confirm_analysis(req_id, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=409, detail=str(e))
    _schedule_requirement_ingest(request.app, req_id, _operator(request))
    _auto_eval_sample(request, item)
    return _req_view(request, item)


def _auto_eval_sample(request: Request, item: dict) -> None:
    """人工改过的分析结果经确认即是一份标准答案：自动加入 / 更新评测集（可关 TIANGONG_ANALYSIS_EVAL_AUTO_SAMPLE）。"""
    if not get_settings().analysis_eval_auto_sample or not item.get("analysis_edits"):
        return
    from app.requirements import design_brief

    try:
        text = design_brief({**item, "analysis": None, "questions": []})
        request.app.state.analysis_eval.upsert_from_requirement(item, text, _operator(request), origin="confirm")
        logger.info("需求 {} 的人工修正分析结果已加入评测集（修改 {} 处）", item["req_id"], len(item["analysis_edits"]))
    except Exception as e:
        logger.warning("自动加入评测集失败（{}）：{}", item["req_id"], e)


class AnalysisItemBody(BaseModel):
    key: str
    action: str                 # edit / delete / add / accept_fix / dismiss_review
    index: int | None = None
    text: str | None = None


@router.post("/api/v1/requirements/{req_id}/analysis/items")
async def edit_requirement_analysis_item(request: Request, req_id: str, body: AnalysisItemBody) -> dict:
    """人工修改分析条目（改文本 / 删除 / 新增 / 采纳复核改正 / 忽略复核意见）：留痕进评测集与学习规则；
    修改后已确认的版本变为旧版本，需重新确认才更新知识库。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.edit_analysis_item(
            req_id, body.key, body.action, index=body.index, text=body.text, operator=_operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = f"{body.key} {body.action}" + (f" #{body.index + 1}" if body.index is not None else "")
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/questions/{q_id}/adopt")
async def adopt_requirement_question(request: Request, req_id: str, q_id: str) -> dict:
    """核验降级 / 复核补充的待确认事项确认成立：采纳回对应分析项，并记为已确认。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.adopt_question(req_id, q_id, operator=_operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/analysis/eval-sample")
async def add_requirement_eval_sample(request: Request, req_id: str) -> dict:
    """把当前（人工过目 / 修改后的）分析结果作为标准答案加入需求分析评测集；同一需求重复加入即更新。"""
    from app.requirements import RequirementError, design_brief

    item = _req(request, req_id, "requirement.edit")
    pending = _review_pending(item.get("analysis"))
    if pending:
        raise HTTPException(status_code=409, detail=f"还有 {pending} 条复核质疑未处理，处理后再作为标准答案")
    try:
        text = design_brief({**item, "analysis": None, "questions": []})
        sample = request.app.state.analysis_eval.upsert_from_requirement(item, text, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"sample": _eval_sample_view(sample), "requirement": _req_view(request, item)}


@router.delete("/api/v1/requirements/{req_id}/analysis/confirm")
async def unconfirm_requirement_analysis(request: Request, req_id: str) -> dict:
    """取消确认：知识库中由该分析沉淀的文档一并移除。"""
    _req(request, req_id, "requirement.edit")
    item = request.app.state.requirements.unconfirm_analysis(req_id)
    _schedule_requirement_ingest(request.app, req_id, _operator(request))
    return _req_view(request, item)


class QuestionBody(BaseModel):
    question: str
    level: str = "must"        # must：必须确认后才能生成；suggest：可带假设继续
    assumption: str = ""
    module: str = ""           # 所属页面 / 模块（可选）


class QuestionLevelBody(BaseModel):
    level: str
    assumption: str | None = None


@router.put("/api/v1/requirements/{req_id}/questions/{q_id}/level")
async def set_requirement_question_level(request: Request, req_id: str, q_id: str, body: QuestionLevelBody) -> dict:
    """调整待确认事项等级（必须确认 / 建议确认）；降为建议级时可补充不确认时采用的假设。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.set_question_level(req_id, q_id, body.level, body.assumption, _operator(request))
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


@router.post("/api/v1/requirements/{req_id}/questions")
async def add_requirement_question(request: Request, req_id: str, body: QuestionBody) -> dict:
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.add_question(req_id, body.question, operator=_operator(request),
                                                           level=body.level, assumption=body.assumption,
                                                           module=body.module)
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


class AnswerBody(BaseModel):
    answer: str = ""
    reopen: bool = False


@router.post("/api/v1/requirements/{req_id}/questions/{q_id}")
async def answer_requirement_question(request: Request, req_id: str, q_id: str, body: AnswerBody) -> dict:
    """确认待确认事项（核心规则 4：确认后才能继续测试设计）。"""
    from app.requirements import RequirementError

    _req(request, req_id, "requirement.edit")
    try:
        item = request.app.state.requirements.answer_question(
            req_id, q_id, body.answer, operator=_operator(request), reopen=body.reopen
        )
    except RequirementError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _req_view(request, item)


# ---- 需求分析评测（管理员）：评测集维护 + 回归评测 ----


def _eval_sample_view(s: dict) -> dict:
    return {**{k: v for k, v in s.items() if k != "text"}, "chars": len(s.get("text") or ""),
            "golden_count": sum(len(v) for v in (s.get("golden") or {}).values())}


@router.get("/api/v1/analysis-eval/samples")
async def list_eval_samples(request: Request, project: str | None = None) -> dict:
    from app.agents.prompts import REQUIREMENT_ANALYSIS_LABELS
    from app.analysis_eval import METRIC_LABELS

    _require_perm(request, "sys.eval")
    store = request.app.state.analysis_eval
    samples = [_eval_sample_view(s) for s in store.list_samples(project)]
    running = store.running()
    return {"samples": samples, "labels": REQUIREMENT_ANALYSIS_LABELS, "metric_labels": METRIC_LABELS,
            "running": {"run_id": running["run_id"], "done": running["done"], "total": running["total"]} if running else None,
            "auto_sample": get_settings().analysis_eval_auto_sample}


@router.get("/api/v1/analysis-eval/samples/{sample_id}")
async def get_eval_sample(request: Request, sample_id: str) -> dict:
    from app.agents.prompts import REQUIREMENT_ANALYSIS_LABELS

    _require_perm(request, "sys.eval")
    sample = request.app.state.analysis_eval.get_sample(sample_id)
    if sample is None:
        raise HTTPException(status_code=404, detail="样本不存在")
    return {**sample, "labels": REQUIREMENT_ANALYSIS_LABELS}


class EvalSampleBody(BaseModel):
    golden: dict[str, list[str]] | None = None
    title: str | None = None
    notes: str | None = None


@router.put("/api/v1/analysis-eval/samples/{sample_id}")
async def update_eval_sample(request: Request, sample_id: str, body: EvalSampleBody) -> dict:
    """修订标准答案（逐项文本）/ 标题 / 备注。"""
    _require_perm(request, "sys.eval")
    try:
        sample = request.app.state.analysis_eval.update_sample(sample_id, body.golden, body.title, body.notes, _operator(request))
    except KeyError:
        raise HTTPException(status_code=404, detail="样本不存在")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _eval_sample_view(sample)


@router.delete("/api/v1/analysis-eval/samples/{sample_id}")
async def delete_eval_sample(request: Request, sample_id: str) -> dict:
    _require_perm(request, "sys.eval")
    if not request.app.state.analysis_eval.delete_sample(sample_id):
        raise HTTPException(status_code=404, detail="样本不存在")
    return {"deleted": sample_id}


class EvalRunBody(BaseModel):
    project: str | None = None
    sample_ids: list[str] | None = None
    model: str | None = None
    reviewer_model: str | None = None
    review: bool | None = None


@router.post("/api/v1/analysis-eval/runs")
async def start_eval_run(request: Request, body: EvalRunBody | None = None) -> dict:
    """启动一次回归评测（后台串行）：对所选样本重跑分析流水线，裁判对齐标准答案计分。同一时间只允许一次。"""
    import asyncio

    from app.analysis_eval import run_eval

    _require_perm(request, "sys.eval")
    body = body or EvalRunBody()
    store = request.app.state.analysis_eval
    if store.running():
        raise HTTPException(status_code=409, detail="已有评测在运行，请等它结束")
    samples = store.list_samples(body.project)
    if body.sample_ids:
        wanted = set(body.sample_ids)
        samples = [s for s in samples if s["sample_id"] in wanted]
    if not samples:
        raise HTTPException(status_code=400, detail="评测集为空：先在需求分析页把人工确认过的分析结果「加入评测集」")
    if body.model:
        try:
            request.app.state.llm.registry.get(body.model)
        except UnknownModelError as e:
            raise HTTPException(status_code=400, detail=str(e))
    review = get_settings().analysis_review if body.review is None else body.review
    pstore = request.app.state.prompts
    versions = {k: pstore.active(k)["version_no"] for k in ("requirement_analysis", "requirement_analysis_review", "analysis_judge")}
    run = store.create_run(samples, _operator(request), body.model, body.reviewer_model, review, body.project, versions)
    asyncio.get_running_loop().create_task(run_eval(request.app, run["run_id"], _eval_knowledge))
    request.state.audit_detail = f"{len(samples)} 个样本，模型 {body.model or '默认'}"
    logger.info("需求分析评测启动（{}）：{} 个样本，模型 {}，复核 {}", run["run_id"], len(samples), body.model or "默认", review)
    return {k: v for k, v in run.items() if k != "samples"}


@router.get("/api/v1/analysis-eval/runs")
async def list_eval_runs(request: Request, limit: int = 50) -> dict:
    _require_perm(request, "sys.eval")
    return {"runs": request.app.state.analysis_eval.list_runs(limit)}


@router.get("/api/v1/analysis-eval/runs/{run_id}")
async def get_eval_run(request: Request, run_id: str) -> dict:
    from app.agents.prompts import REQUIREMENT_ANALYSIS_LABELS

    _require_perm(request, "sys.eval")
    run = request.app.state.analysis_eval.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="评测记录不存在")
    return {**run, "labels": REQUIREMENT_ANALYSIS_LABELS}


class DesignBody(BaseModel):
    model: str | None = None
    reviewer_model: str | None = None
    template_id: str | None = None
    knowledge_space: str | None = None
    confirm_points: bool = True   # 默认走拆解确认（测试点评审后再生成用例）
    async_mode: bool = True
    ignore_warnings: bool = False  # 附件内容疑似非需求文本时，人工确认后仍继续
    density: str | None = None     # 颗粒度：lean 精简 / standard 标准 / detailed 详尽，没传取配置默认


class MultiDesignBody(DesignBody):
    req_ids: list[str] = []


MAX_DESIGN_REQUIREMENTS = 20


async def _design_from_requirements(request: Request, items: list[dict], body: DesignBody) -> dict:
    """从一条或多条需求发起测试设计（公共实现）。

    多条需求合并为一份需求文本（每条一段，标注序号与标题）走同一拆解 / 生成链路；任务上下文记录全部需求
    （requirement_ids / requirement_titles），requirement_id 取第一条作为主需求以兼容既有单需求逻辑；
    每条需求都回挂该任务（追溯链）。所有需求必须属于同一项目、附件解析完成、没有未确认的必须项。
    """
    from app.requirements import design_brief

    rstore = request.app.state.requirements
    projects = {it["project"] for it in items}
    if len(projects) > 1:
        raise HTTPException(status_code=400, detail="合并设计的需求必须属于同一项目：" + "、".join(sorted(projects)))
    blocked = []
    for it in items:
        _require_attachments_ready(it)
        _require_content_ok(it, body.ignore_warnings)
        n = len(rstore.blocking_questions(it))
        if n:
            blocked.append(f"「{it['title']}」{n} 项")
    items = [await _ensure_extraction(request, it, body.model) for it in items]
    if blocked:
        raise HTTPException(status_code=409, detail="仍有必须确认的事项未确认，确认后才能开始测试设计（建议级事项可带假设继续）："
                            + "；".join(blocked))
    template = request.app.state.templates.get(body.template_id)
    if template is None:
        raise HTTPException(status_code=404, detail=f"模板不存在: {body.template_id}")
    store = request.app.state.tasks
    task_id, task_dir = store.new_task_dir()
    sources: list[str] = []
    for it in items:
        for a in it["attachments"]:
            if a.get("parsed") and a["filename"] not in sources:
                sources.append(a["filename"])
    sources = sources or ["text"]
    if body.model:
        request.app.state.memory.record_usage("model", body.model)
    request.app.state.memory.record_usage("template", template.template_id)
    project = items[0]["project"]
    ids = [it["req_id"] for it in items]
    titles = [it["title"] for it in items]
    same = lambda key: items[0].get(key) if len({it.get(key) for it in items}) == 1 else None  # noqa: E731
    from app.terminals import extraction_section_terminals

    # 整理稿章节 → 端：多需求合并时模块名带「需求标题-」前缀，章节键也带上
    terms: dict[str, str] = {}
    for it in items:
        for sec, t in extraction_section_terminals(it.get("extraction")).items():
            terms[f"{it['title']}-{sec}" if len(items) > 1 else sec] = t
    extra = {"requirement_id": ids[0], "requirement_title": " + ".join(titles) if len(items) > 1 else titles[0],
             "requirement_ids": ids, "requirement_titles": titles,
             "module_id": same("module_id"), "version_id": same("version_id"), "terminals": terms,
             "density": _density_param(body.density)}
    if len(items) == 1:
        brief = design_brief(items[0])
    else:
        brief = "\n\n".join(f"【需求 {i}/{len(items)}：{it['title']}】\n{design_brief(it)}" for i, it in enumerate(items, 1))
    resp = await _launch_task(
        request, task_id, task_dir, sources, brief, template, body.model, body.reviewer_model,
        body.knowledge_space, project, body.confirm_points, body.async_mode, extra_context=extra,
    )
    for rid in ids:
        rstore.link_task(rid, task_id)  # 任务已入库/已提交后再关联，失败不会留下悬空任务
    logger.info("需求 {} 发起测试设计：任务 {}（确认拆解={} 异步={}）", "、".join(ids), task_id, body.confirm_points, body.async_mode)
    return {**resp, "requirement_id": ids[0], "requirement_ids": ids}


@router.post("/api/v1/requirements/design")
async def design_from_requirements(request: Request, body: MultiDesignBody) -> dict:
    """选择多条需求合并发起测试设计：一个任务覆盖全部所选需求，各需求均回挂该任务。"""
    ids = list(dict.fromkeys(r.strip() for r in body.req_ids if r and r.strip()))
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一条需求")
    if len(ids) > MAX_DESIGN_REQUIREMENTS:
        raise HTTPException(status_code=400, detail=f"一次最多合并 {MAX_DESIGN_REQUIREMENTS} 条需求")
    items = [_req(request, rid, "point.ai") for rid in ids]
    return await _design_from_requirements(request, items, body)


@router.post("/api/v1/requirements/{req_id}/design")
async def design_from_requirement(request: Request, req_id: str, body: DesignBody | None = None) -> dict:
    """从需求发起测试设计：创建生成任务，任务上下文回挂需求/模块/版本（追溯链源头）。"""
    item = _req(request, req_id, "point.ai")
    return await _design_from_requirements(request, [item], body or DesignBody())


# ---- 项目视角（项目管理信息架构 / 完整需求 3.2 多项目管理）----


_EMPTY_STATS = {"tasks": 0, "cases": 0, "pending": 0, "rejected": 0,
                "approved": 0, "executed": 0, "exec_pass": 0, "last_activity": ""}


def _project_view(request: Request, p: dict, stats: dict | None = None) -> dict:
    from app.projects import PROJECT_STATUSES

    me = _operator(request)
    prefs = request.app.state.user_prefs.get(me)
    recent = {r["project"]: r["at"] for r in prefs["recent"]}
    return {
        **_EMPTY_STATS, **(stats or {}),
        "project": p["name"], "code": p.get("code", ""), "description": p.get("description", ""),
        "business_line": p.get("business_line", ""),
        "owner": p.get("owner", ""), "status": p.get("status", "active"),
        "status_label": PROJECT_STATUSES.get(p.get("status", "active"), p.get("status")),
        "members": p.get("members", {}), "member_count": len(p.get("members", {})),
        "my_role": _current_user(request)["role"],
        "favorite": p["name"] in prefs["favorites"], "last_visited": recent.get(p["name"]),
        "created_by": p.get("created_by"), "created_at": p.get("created_at"),
        "updated_by": p.get("updated_by"), "updated_at": p.get("updated_at"),
        "knowledge_auto": bool(p.get("knowledge_auto", True)),
        "profile": _profile_brief(request.app, p["name"]),
    }


def _profile_brief(app, project: str) -> dict:
    from app.knowledge.profile import is_empty_profile

    item = app.state.profiles.get(project) or {}
    return {"active": not is_empty_profile(item.get("active")), "version": int(item.get("version") or 0),
            "draft": bool(item.get("draft")), "confirmed_at": item.get("confirmed_at")}


@router.get("/api/v1/projects")
async def list_projects(
    request: Request, keyword: str = "", status: str = "", include_archived: bool = True, business_line: str = "",
) -> dict:
    """项目列表：实体字段 + 汇总统计 + 我的角色/收藏/最近访问；非管理员只见所属项目。

    历史任务中出现过的项目名自动注册为项目实体（兼容项目实体化之前的数据）。
    """
    from app.reports import UNASSIGNED, project_rollup

    visible = _visible_projects(request)
    records = request.app.state.tasks.list(limit=100000, projects=visible)
    stats = {p["project"]: p for p in project_rollup(records)}
    pstore = request.app.state.projects
    if _is_admin(request):  # 管理员视角才自动注册历史项目名
        pstore.ensure([n for n in stats if n != UNASSIGNED])
    kw = keyword.strip().lower()
    merged = []
    for p in pstore.list():
        if visible is not None and p["name"] not in visible:
            continue
        if status and p["status"] != status:
            continue
        if not include_archived and p["status"] == "archived":
            continue
        if business_line and p.get("business_line", "") != business_line:
            continue
        if kw and kw not in p["name"].lower() and kw not in p.get("code", "").lower() \
                and kw not in p.get("business_line", "").lower():
            continue
        merged.append(_project_view(request, p, stats.get(p["name"])))
    if UNASSIGNED in stats and not kw and not status:
        # 未指定项目的任务聚合行（不可编辑/删除），仅管理员可见
        if _is_admin(request):
            merged.append({**_EMPTY_STATS, **stats[UNASSIGNED], "description": "", "code": "",
                           "owner": "", "status": "active", "status_label": "进行中", "members": {},
                           "member_count": 0, "my_role": "project_admin", "favorite": False,
                           "last_visited": None, "created_by": None, "builtin": True})
    # 收藏置顶，其余按最近活动倒序
    merged.sort(key=lambda x: x["last_activity"], reverse=True)
    merged.sort(key=lambda x: not x.get("favorite"))
    vlines = _visible_lines(request)
    return {"projects": merged,
            "business_lines": [n for n in pstore.business_lines() if vlines is None or n in vlines]}


class BusinessLineBody(BaseModel):
    name: str = ""
    code: str = ""
    description: str = ""
    owner: str = ""


class BusinessLineUpdateBody(BaseModel):
    new_name: str | None = None
    code: str | None = None
    description: str | None = None
    owner: str | None = None


def _line_view(request: Request, line: dict) -> dict:
    pstore = request.app.state.projects
    visible = _visible_projects(request)
    names = [p["name"] for p in pstore.list() if p.get("business_line") == line["name"]
             and (visible is None or p["name"] in visible)]
    auth, roles = request.app.state.auth, request.app.state.roles
    members = line.get("members") or {}
    member_roles = {u: roles.name_of(auth.public_user(u).get("role")) for u in members if auth.exists(u)}   # 各成员的全局角色名
    return {**line, "members": members, "member_roles": member_roles, "projects": len(names), "project_names": sorted(names)}


def _require_line_manage(request: Request, name: str | None = None) -> None:
    """产品线的增改与成员管理：角色须有「产品线维护」权限；改已有产品线还须看得到它（平台级角色 / 开放模式不限）。"""
    _require_perm(request, "line.manage")
    if name:
        vlines = _visible_lines(request)
        if vlines is not None and name not in vlines:
            raise HTTPException(status_code=403, detail="无权维护该产品线（不是该产品线的成员）")


@router.get("/api/v1/business-lines")
async def list_business_lines(request: Request) -> dict:
    """产品线清单（实体 + 项目数与项目名）：项目上出现过但未登记的产品线名自动登记。
    非开放模式下普通用户只见自己所在的产品线与可见项目所属的产品线。"""
    lstore = request.app.state.business_lines
    for p in request.app.state.projects.list():
        lstore.ensure(p.get("business_line") or "", created_by=p.get("created_by"))
    vlines = _visible_lines(request)
    return {"business_lines": [_line_view(request, l) for l in lstore.list() if vlines is None or l["name"] in vlines]}


@router.post("/api/v1/business-lines")
async def create_business_line(request: Request, body: BusinessLineBody) -> dict:
    from app.projects import ProjectError

    _require_line_manage(request)
    try:
        line = request.app.state.business_lines.create(body.name, body.description, body.owner, body.code,
                                                       created_by=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_target = line["name"]
    return _line_view(request, line)


@router.put("/api/v1/business-lines/{name}")
async def update_business_line(request: Request, name: str, body: BusinessLineUpdateBody) -> dict:
    """产品线编辑：改名会联动更新该产品线下所有项目。"""
    from app.projects import ProjectError

    _require_line_manage(request, name)
    lstore = request.app.state.business_lines
    if lstore.get(name) is None:
        # 只存在于项目字段上的历史产品线：先登记再改；完全不存在的 404
        if any(p.get("business_line") == name for p in request.app.state.projects.list()):
            lstore.ensure(name)
        else:
            raise HTTPException(status_code=404, detail=f"产品线不存在: {name}")
    try:
        line = lstore.update(name, new_name=body.new_name, description=body.description, owner=body.owner,
                             code=body.code, operator=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    moved = 0
    if body.new_name and body.new_name.strip() and body.new_name.strip() != name:
        moved = request.app.state.projects.rename_business_line(name, line["name"])
        logger.info("产品线「{}」→「{}」：{} 个项目已更新", name, line["name"], moved)
        request.state.audit_target = line["name"]
        request.state.audit_detail = f"改名「{name}」→「{line['name']}」，联动 {moved} 个项目"
    return {**_line_view(request, line), "moved_projects": moved}


class LineMemberBody(BaseModel):
    role: str = "member"   # 已不参与鉴权，保留字段兼容旧调用


@router.put("/api/v1/business-lines/{name}/members/{username}")
async def set_line_member(request: Request, name: str, username: str, body: LineMemberBody) -> dict:
    """产品线成员与角色：非开放模式下，成员可见并可操作该产品线全部项目（管理员=项目管理员，成员=测试负责人，只读=只读）。"""
    from app.projects import ProjectError

    _require_line_manage(request, name)
    request.state.audit_detail = f"添加 {username}"
    if get_settings().auth_enabled and not request.app.state.auth.exists(username):
        raise HTTPException(status_code=400, detail=f"用户不存在: {username}")
    try:
        line = request.app.state.business_lines.set_member(name, username, body.role)
    except ProjectError as e:
        raise HTTPException(status_code=400 if "不存在: " + name not in str(e) else 404, detail=str(e))
    return _line_view(request, line)


@router.delete("/api/v1/business-lines/{name}/members/{username}")
async def remove_line_member(request: Request, name: str, username: str) -> dict:
    from app.projects import ProjectError

    _require_line_manage(request, name)
    request.state.audit_detail = f"移除 {username}"
    try:
        line = request.app.state.business_lines.remove_member(name, username)
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _line_view(request, line)


@router.delete("/api/v1/business-lines/{name}")
async def delete_business_line(request: Request, name: str, detach: bool = False) -> dict:
    """删除产品线（仅系统管理员）：仍有项目归属时拒绝；detach=true 则先把项目解除归属再删。"""
    from app.projects import ProjectError

    _require_perm(request, "line.delete")
    pstore, lstore = request.app.state.projects, request.app.state.business_lines
    attached = [p["name"] for p in pstore.list() if p.get("business_line") == name]
    if attached and not detach:
        raise HTTPException(status_code=400, detail=f"产品线下仍有 {len(attached)} 个项目（{'、'.join(attached[:3])}），请先改归属或勾选「解除归属后删除」")
    if attached:
        pstore.rename_business_line(name, "")
    try:
        lstore.delete(name)
    except ProjectError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"deleted": name, "detached_projects": len(attached)}


class ProjectBody(BaseModel):
    name: str
    description: str = ""
    code: str = ""
    owner: str = ""
    business_line: str = ""


@router.post("/api/v1/projects")
async def create_project(request: Request, body: ProjectBody) -> dict:
    """创建项目：角色须有「新建项目」权限；挂到某条产品线下时还须看得到该产品线。创建人自动成为项目成员。"""
    from app.projects import ProjectError

    _require_perm(request, "project.create")
    if body.business_line:
        vlines = _visible_lines(request)
        if vlines is not None and body.business_line not in vlines:
            raise HTTPException(status_code=403, detail="不是该产品线的成员，不能在该产品线下创建项目")
    auth = request.app.state.auth
    if body.owner.strip() and not auth.exists(body.owner.strip()) and get_settings().auth_enabled:
        raise HTTPException(status_code=400, detail=f"负责人不存在: {body.owner}")
    try:
        project = request.app.state.projects.create(
            body.name, body.description, created_by=_operator(request),
            code=body.code, owner=body.owner, business_line=body.business_line,
        )
        request.app.state.business_lines.ensure(body.business_line, created_by=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _project_view(request, project)


class ProjectUpdateBody(BaseModel):
    name: str | None = None         # 改名（联动更新引用该项目的全部任务/计划/版本/模块）
    description: str | None = None
    code: str | None = None
    owner: str | None = None
    status: str | None = None       # active / paused / archived
    business_line: str | None = None
    knowledge_auto: bool | None = None  # 自动沉淀知识与项目画像草稿（默认开）


@router.put("/api/v1/projects/{name}")
async def update_project(request: Request, name: str, body: ProjectUpdateBody) -> dict:
    from app.projects import ProjectError

    # 归档项目只允许「恢复」这一种修改；其余修改需 project.edit
    if body.status is not None and body.status != "archived":
        _require_project(request, name, "project.view")
        if not _can(request, name, "project.edit"):
            raise HTTPException(status_code=403, detail="仅项目管理员可变更项目状态")
    else:
        _require_project(request, name, "project.edit")
    if body.owner and body.owner.strip() and get_settings().auth_enabled \
            and not request.app.state.auth.exists(body.owner.strip()):
        raise HTTPException(status_code=400, detail=f"负责人不存在: {body.owner}")
    store = request.app.state.tasks
    pstore = request.app.state.projects
    new_name = (body.name or "").strip()
    renaming = bool(new_name and new_name != name)
    if renaming:
        # 先校验新名可用，再逐一联动引用，最后改项目实体——任何一步失败项目名保持不变
        from app.projects import ProjectError, check_name

        try:
            check_name(new_name, "项目名")
        except ProjectError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if pstore.get(new_name) is not None:
            raise HTTPException(status_code=400, detail=f"项目已存在: {new_name}")
        renamed = 0
        for r in store.list(limit=100000, project=name):
            r.context["project"] = new_name
            store.save(r)
            renamed += 1
        plans = request.app.state.plans
        for plan in plans.list(project=name):
            plan["project"] = new_name
            plans.save(plan)
        request.app.state.versions.rename_project(name, new_name)
        request.app.state.modules.rename_project(name, new_name)
        request.app.state.user_prefs.rename_project(name, new_name)
        request.app.state.requirements.rename_project(name, new_name)
        request.app.state.memory.rename_project(name, new_name)
        request.app.state.rules.rename_project(name, new_name)
        request.app.state.profiles.rename_project(name, new_name)
        if getattr(request.app.state, "knowledge", None) is not None:
            request.app.state.knowledge.store.rename_space(name, new_name)
            request.app.state.knowledge.invalidate_cache()
        from app.audit import rename_project as _rename_audit
        from app.llm.calllog import rename_project as _rename_calls
        _rename_calls(name, new_name)
        _rename_audit(name, new_name)
        logger.info("项目改名 {} → {}：联动更新 {} 个任务及计划/版本/模块/需求/知识/记忆/规则/日志", name, new_name, renamed)
    try:
        project = pstore.update(
            name, body.name, body.description, code=body.code, owner=body.owner,
            status=body.status, operator=_operator(request), business_line=body.business_line,
            knowledge_auto=body.knowledge_auto,
        )
        if body.business_line:
            request.app.state.business_lines.ensure(body.business_line, created_by=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _project_view(request, project)


def _project_contents(request: Request, name: str) -> dict:
    """项目下的内容清单（删除前给人看、删除时据此清理）。"""
    st = request.app.state
    tasks = st.tasks.list(limit=100000, project=name)
    plans = st.plans.list(project=name)
    return {"tasks": len(tasks), "running": sum(1 for t in tasks if t.status in ("queued", "running")),
            "cases": sum(len((t.result or {}).get("cases") or []) for t in tasks),
            "plans": len(plans), "plans_with_runs": sum(1 for p in plans if p.get("runs")),
            "requirements": len(st.requirements.list(name)),
            "recycled_requirements": len(st.requirements.list(name, include_deleted=True)) - len(st.requirements.list(name)),
            "deleted_tasks": len(st.tasks.list(limit=100000, project=name, deleted=True))}


def _require_project_delete(request: Request, name: str) -> dict:
    """删除项目：角色须有「删除项目」权限（勾了「产品线维护」的自带），且项目在自己的可见范围内——
    产品线级角色只能删自己所在产品线（或自己参与的项目）里的，看不到的项目删不了。"""
    user = _require_perm(request, "project.delete")
    visible = _visible_projects(request)
    if visible is not None and name not in visible:
        raise HTTPException(status_code=403, detail="无权删除该项目（不在你所在的产品线或参与的项目内）")
    return user


@router.get("/api/v1/projects/{name}/contents")
async def project_contents(request: Request, name: str) -> dict:
    """删除项目前看一眼里面有什么。"""
    _require_project_delete(request, name)
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    c = _project_contents(request, name)
    c["empty"] = not (c["tasks"] or c["plans"] or c["requirements"])
    return {"project": name, **c}


@router.delete("/api/v1/projects/{name}")
async def delete_project(request: Request, name: str, cascade: bool = False) -> dict:
    """删除项目（系统管理员）。默认只允许空项目（回收站里的需求随之清掉）；cascade=true 连同内容一起删：
    需求全部清除（含附件目录与自动沉淀的知识）、测试计划连同执行轮次一起删、任务进回收站（用例与版本历史可追溯，
    恢复后不再归属任何项目）、依赖关系图 / 版本 / 模块 / 画像 / 收藏一并清理。有排队或进行中的任务时拒绝。"""
    from app.projects import ProjectError

    user = _require_project_delete(request, name)
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    st = request.app.state
    c = _project_contents(request, name)
    if not cascade and (c["tasks"] or c["plans"] or c["requirements"]):
        parts = [f"{c['tasks']} 个任务" if c["tasks"] else "", f"{c['plans']} 个测试计划" if c["plans"] else "", f"{c['requirements']} 条需求" if c["requirements"] else ""]
        raise HTTPException(status_code=400, detail=f"项目下仍有{'、'.join(x for x in parts if x)}，不可直接删除；确认连同内容一起删除请带 cascade=true")
    if c["running"]:
        raise HTTPException(status_code=409, detail=f"项目下有 {c['running']} 个排队 / 进行中的任务，等它们结束或取消后再删")
    if cascade:
        acc = _accumulator(request.app)
        for r in st.requirements.list(name):
            st.requirements.delete(r["req_id"], operator=user["username"])
            acc.forget(r["req_id"])
        for p in st.plans.list(project=name):
            st.plans.delete(p["plan_id"], force=True)
        for t in st.tasks.list(limit=100000, project=name):
            st.tasks.delete(t.task_id, by=user["username"])
        st.dependencies.drop_project(name)
        st.rules.delete_project(name)   # 项目级 / 模块级学习规则与候选随项目删，全局规则不动
    st.requirements.purge_project(name)  # 回收站里的需求随项目一并清理
    try:
        st.projects.delete(name)
    except ProjectError as e:
        raise HTTPException(status_code=404, detail=str(e))
    st.versions.drop_project(name)
    st.modules.drop_project(name)
    st.user_prefs.drop_project(name)
    st.profiles.drop_project(name)
    if cascade:
        request.state.audit_detail = f"连同 {c['tasks']} 个任务、{c['plans']} 个计划、{c['requirements']} 条需求一起删除"
        logger.info("项目 {} 已连同内容删除：任务 {}、计划 {}、需求 {}（操作人 {}）", name, c["tasks"], c["plans"], c["requirements"], user["username"])
    return {"deleted": name, "cascade": cascade, **{k: c[k] for k in ("tasks", "plans", "requirements")}}


@router.post("/api/v1/projects/{name}/favorite")
async def toggle_project_favorite(request: Request, name: str) -> dict:
    _require_project(request, name, "project.view")
    fav = request.app.state.user_prefs.toggle_favorite(_operator(request), name)
    return {"project": name, "favorite": fav}


# ---- 项目成员与角色（3.4）----


class MemberBody(BaseModel):
    username: str
    role: str = "member"  # 已不参与鉴权（能做什么由用户的全局角色决定），保留字段兼容旧调用


@router.get("/api/v1/projects/{name}/members")
async def list_members(request: Request, name: str) -> dict:
    p = _require_project(request, name, "project.view")
    if p is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    auth = request.app.state.auth
    members = []
    for username, role in p["members"].items():
        info = auth.public_user(username) if auth.exists(username) else {"username": username, "name": "", "status": "unknown"}
        members.append({"username": username, "role": info.get("role"), "role_label": _role_label(request, info.get("role")),
                        "name": info.get("name", ""), "status": info.get("status", "active"),
                        "system_role": info.get("role")})
    return {"project": name, "members": members, "roles": {}}


@router.put("/api/v1/projects/{name}/members")
async def set_member(request: Request, name: str, body: MemberBody) -> dict:
    """添加项目成员（角色须有「管理项目成员」权限）：成员只决定能看到这个项目，能做什么由各自的全局角色决定。"""
    from app.projects import ProjectError

    _require_project(request, name, "project.members")
    if get_settings().auth_enabled and not request.app.state.auth.exists(body.username.strip()):
        raise HTTPException(status_code=400, detail=f"用户不存在: {body.username}")
    if request.app.state.auth.exists(body.username.strip()) \
            and request.app.state.auth.public_user(body.username.strip()).get("status") == "disabled":
        raise HTTPException(status_code=400, detail=f"用户 {body.username} 已禁用，不能加入项目")
    try:
        p = request.app.state.projects.set_member(name, body.username, body.role, operator=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    request.state.audit_detail = f"添加 {body.username}"
    logger.info("项目 {} 成员变更：{} → {}（操作人 {}）", name, body.username, body.role, _operator(request))
    return {"project": name, "members": p["members"]}


@router.delete("/api/v1/projects/{name}/members/{username}")
async def remove_member(request: Request, name: str, username: str) -> dict:
    from app.projects import ProjectError

    _require_project(request, name, "project.members")
    request.state.audit_detail = f"移出 {username}"
    try:
        p = request.app.state.projects.remove_member(name, username, operator=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"project": name, "members": p["members"]}


# ---- 项目版本（4.1）----


class VersionBody(BaseModel):
    name: str
    code: str = ""
    description: str = ""
    start_date: str = ""
    planned_end: str = ""
    actual_end: str = ""
    status: str = "not_started"


class VersionUpdateBody(BaseModel):
    name: str | None = None
    code: str | None = None
    description: str | None = None
    start_date: str | None = None
    planned_end: str | None = None
    actual_end: str | None = None
    status: str | None = None


@router.get("/api/v1/projects/{name}/versions")
async def list_versions(request: Request, name: str) -> dict:
    from app.projects import VERSION_STATUSES

    _require_project(request, name, "version.view")
    return {"project": name, "versions": request.app.state.versions.list(name),
            "statuses": VERSION_STATUSES}


@router.post("/api/v1/projects/{name}/versions")
async def create_version(request: Request, name: str, body: VersionBody) -> dict:
    from app.projects import ProjectError

    _require_project(request, name, "version.manage")
    try:
        return request.app.state.versions.create(
            name, created_by=_operator(request), **body.model_dump()
        )
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _version_of(request: Request, name: str, version_id: str, action: str) -> dict:
    _require_project(request, name, action)
    v = request.app.state.versions.get(version_id)
    if v is None or v["project"] != name:
        raise HTTPException(status_code=404, detail=f"版本不存在: {version_id}")
    return v


@router.put("/api/v1/projects/{name}/versions/{version_id}")
async def update_version(request: Request, name: str, version_id: str, body: VersionUpdateBody) -> dict:
    from app.projects import ProjectError

    _version_of(request, name, version_id, "version.manage")
    try:
        return request.app.state.versions.update(version_id, **body.model_dump(exclude_none=True))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/api/v1/projects/{name}/versions/{version_id}")
async def delete_version(request: Request, name: str, version_id: str) -> dict:
    _version_of(request, name, version_id, "version.manage")
    _require_delete(request)
    used = [r["title"] for r in request.app.state.requirements.list(name, include_deleted=True) if r.get("version_id") == version_id]
    if used:
        raise HTTPException(status_code=400, detail=f"版本仍被 {len(used)} 条需求引用（如「{used[0]}」），请先解除关联")
    request.app.state.versions.delete(version_id)
    return {"deleted": version_id}


# ---- 项目模块树（4.2）----


class ModuleBody(BaseModel):
    name: str
    parent_id: str | None = None
    description: str = ""
    kind: str | None = None   # "terminal" = 新建的是端（只能在第一层）


class ModuleUpdateBody(BaseModel):
    name: str | None = None
    description: str | None = None
    parent_id: str | None = None
    move: bool = False  # True 时按 parent_id 移动（None 表示移到根）


class ModuleReorderBody(BaseModel):
    parent_id: str | None = None
    ordered_ids: list[str]


def _module_referenced(request: Request, project: str):
    """模块是否被项目内需求/用例引用（需求按 module_id，用例按模块名或路径匹配）。"""
    names: set[str] = set()
    mstore = request.app.state.modules
    for req in request.app.state.requirements.list(project, include_deleted=True):
        if req.get("module_id") and mstore.get(req["module_id"]):
            names.add(mstore.path(req["module_id"]))
            names.add(mstore.get(req["module_id"])["name"])
    for r in request.app.state.tasks.list(limit=100000, project=project):
        for c in (r.result or {}).get("cases", []):
            if c.get("module"):
                names.add(str(c["module"]))
    return lambda key: key in names


@router.get("/api/v1/projects/{name}/modules")
async def list_modules(request: Request, name: str, include_deleted: bool = False) -> dict:
    _require_project(request, name, "version.view")
    mstore = request.app.state.modules
    referenced = _module_referenced(request, name) if include_deleted else (lambda _k: False)
    deleted = [
        {**m, "path": mstore.path(m["module_id"]), "referenced": referenced(mstore.path(m["module_id"])) or referenced(m["name"])}
        for m in mstore.list(name, include_deleted=True) if m.get("deleted_at")
    ] if include_deleted else []
    return {"project": name, "tree": mstore.tree(name), "deleted": deleted,
            "max_depth": 5}


@router.post("/api/v1/projects/{name}/modules")
async def create_module(request: Request, name: str, body: ModuleBody) -> dict:
    from app.projects import ProjectError

    _require_project(request, name, "version.manage")
    try:
        m = request.app.state.modules.create(
            name, body.name, parent_id=body.parent_id, description=body.description,
            created_by=_operator(request), kind="terminal" if body.kind == "terminal" else None,
        )
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {**m, "path": request.app.state.modules.path(m["module_id"])}


class ModuleImportBody(BaseModel):
    text: str = ""                 # 每行一条路径：端/模块/子模块；也支持用缩进（2 个空格或 Tab 一级）表示层级
    from_project: str = ""         # 或者从另一个项目整棵复制（端与模块；已有的同名节点跳过）
    first_level_terminal: bool = True   # 第一层新建的节点是端
    dry_run: bool = False          # 只预览会新建哪些


def _module_import_paths(text: str) -> list[list[str]]:
    """把粘贴的文本解析成路径列表。两种写法可混用：「H5/登录/短信登录」；或按缩进表示层级。"""
    out: list[list[str]] = []
    stack: list[str] = []
    for raw in (text or "").replace("\r", "").split("\n"):
        line = raw.replace("\t", "  ").rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        indent = (len(line) - len(line.lstrip(" "))) // 2
        body = re.sub(r"^[-*·•]\s*", "", line.strip())
        parts = [x.strip() for x in re.split(r"\s*(?:/|›|>)\s*", body) if x.strip()]
        if not parts:
            continue
        stack = stack[:indent] + parts
        out.append(list(stack))
    return out


def _module_paths(mstore, project: str) -> dict[tuple, dict]:
    """项目现有节点：路径元组 -> 节点。"""
    by_id = {m["module_id"]: m for m in mstore.list(project)}
    out = {}
    for m in by_id.values():
        chain, cur = [], m
        while cur is not None:
            chain.append(cur["name"])
            cur = by_id.get(cur["parent_id"]) if cur["parent_id"] else None
        out[tuple(chain[::-1])] = m
    return out


@router.post("/api/v1/projects/{name}/modules/import")
async def import_project_modules(request: Request, name: str, body: ModuleImportBody) -> dict:
    """批量建端与模块：粘贴路径清单，或从另一个项目复制整棵树。已存在的节点跳过，只补缺的；不删不改已有节点。"""
    from app.projects import MODULE_MAX_DEPTH, ProjectError

    _require_project(request, name, "version.manage")
    mstore = request.app.state.modules
    if body.from_project.strip():
        src = body.from_project.strip()
        _require_project(request, src, "version.view")
        if src == name:
            raise HTTPException(status_code=400, detail="不能从项目自己复制")
        src_nodes = _module_paths(mstore, src)
        paths = sorted((list(k) for k in src_nodes), key=len)
        ends = {k[0] for k, m in src_nodes.items() if len(k) == 1 and m.get("kind") == "terminal"}
        is_end = lambda top: top in ends   # noqa: E731  复制时是不是端跟着源项目
    else:
        paths = _module_import_paths(body.text)
        is_end = lambda top: body.first_level_terminal   # noqa: E731
    if not paths:
        raise HTTPException(status_code=400, detail="没有可导入的内容：每行写一条路径（端/模块/子模块），或选一个要复制的项目")
    if len(paths) > 2000:
        raise HTTPException(status_code=400, detail=f"一次最多导入 2000 行，当前 {len(paths)} 行")
    existing: dict[tuple, str | None] = {k: m["module_id"] for k, m in _module_paths(mstore, name).items()}
    created, skipped, errors = [], 0, []
    operator = _operator(request)
    for path in paths:
        if len(path) > MODULE_MAX_DEPTH:
            errors.append({"path": " / ".join(path), "error": f"超过 {MODULE_MAX_DEPTH} 级"})
            continue
        new_here = False
        for depth in range(1, len(path) + 1):
            key = tuple(path[:depth])
            if key in existing:
                continue
            kind = "terminal" if depth == 1 and is_end(path[0]) else None
            if body.dry_run:
                existing[key] = None
            else:
                try:
                    node = mstore.create(name, path[depth - 1], parent_id=existing.get(key[:-1]), created_by=operator,
                                         kind=kind, source="import" if kind else None)
                except ProjectError as e:
                    errors.append({"path": " / ".join(key), "error": str(e)})
                    break
                existing[key] = node["module_id"]
            created.append({"path": " / ".join(key), "kind": kind or "module"})
            new_here = True
        if not new_here:
            skipped += 1
    request.state.audit_detail = f"新建 {len(created)} 个（端 {sum(1 for c in created if c['kind'] == 'terminal')}），已存在跳过 {skipped} 行，失败 {len(errors)} 行" + (f"，复制自 {body.from_project}" if body.from_project.strip() else "")
    return {"created": created, "created_count": len(created), "skipped": skipped, "errors": errors, "dry_run": body.dry_run,
            "tree": mstore.tree(name)}


def _project_terminal_options(app, project: str | None) -> list[dict]:
    """项目里设好的端，给「从整理稿识别端」当已有的端：[{key, label, description}]。项目没设端时为空（按系统内置的端清单识别）。"""
    if not project:
        return []
    return [{"key": t.get("terminal_key") or t["name"], "label": t["name"], "description": t.get("description", "")}
            for t in app.state.modules.terminals(project)]


def _sync_project_terminals(app, item: dict | None, by: str | None = None) -> None:
    """需求里识别到（或人工归到）的端并入所属项目的端清单：清单里没有的自动建一个端。故障只记日志，不影响需求流程。"""
    from app.terminals import extraction_section_terminals

    try:
        if not item or not item.get("project"):
            return
        keys = list(dict.fromkeys(extraction_section_terminals(item.get("extraction")).values()))
        added = app.state.modules.ensure_terminals(item["project"], keys, created_by=by, source="extracted")
        if added:
            logger.info("需求 {} 识别到的端并入项目「{}」的端清单：{}", item.get("req_id"), item["project"], [m["name"] for m in added])
    except Exception as e:
        logger.warning("识别到的端并入项目端清单失败（不影响需求）：{}", e)


def _project_terminals(request: Request, name: str) -> dict:
    """项目的端清单：端节点（各自下面的模块数）、第一层里还没归端的模块、需求里识别到但清单里没有的端。"""
    from app.terminals import COMMON, E2E, OTHER, extraction_section_terminals, label_of

    mstore = request.app.state.modules
    ends = mstore.terminals(name)
    keys = {t.get("terminal_key") for t in ends}
    seen: dict[str, dict] = {}
    for q in request.app.state.requirements.list():
        if q.get("project") != name or q.get("deleted_at"):
            continue
        for key in set(extraction_section_terminals(q.get("extraction")).values()):
            if key in (COMMON, E2E, OTHER, "pc_h5"):
                continue
            e = seen.setdefault(key, {"key": key, "label": label_of(key), "requirements": 0})
            e["requirements"] += 1
    return {
        "project": name,
        "terminals": [{"module_id": t["module_id"], "name": t["name"], "key": t.get("terminal_key") or t["name"],
                       "description": t.get("description", ""), "source": t.get("source") or "manual",
                       "modules": len(mstore.descendants(t["module_id"])) - sum(
                           1 for d in mstore.descendants(t["module_id"]) if (mstore.get(d) or {}).get("deleted_at")),
                       "requirements": (seen.get(t.get("terminal_key")) or {}).get("requirements", 0)} for t in ends],
        "unassigned": [{"module_id": m["module_id"], "name": m["name"]} for m in mstore.list(name)
                       if not m["parent_id"] and m.get("kind") != "terminal"],
        "suggestions": [e for k, e in seen.items() if k not in keys],
    }


@router.get("/api/v1/projects/{name}/terminals")
async def list_project_terminals(request: Request, name: str) -> dict:
    """项目有哪些端（产品线 › 项目 › 端 › 模块）。"""
    _require_project(request, name, "version.view")
    return _project_terminals(request, name)


class TerminalAdoptBody(BaseModel):
    module_ids: list[str] = []   # 把这些第一层模块设为端
    all_roots: bool = False      # 把第一层里还没归端的模块全部设为端
    keys: list[str] = []         # 把需求里识别到的这些端加进清单
    unset_ids: list[str] = []    # 取消这些端（变回普通的第一层模块，子模块不动）


@router.post("/api/v1/projects/{name}/terminals/adopt")
async def adopt_project_terminals(request: Request, name: str, body: TerminalAdoptBody) -> dict:
    """批量维护项目的端：第一层模块设为端 / 取消、把需求里识别到的端加进清单。新建端用 POST .../modules（kind=terminal）。"""
    from app.projects import ProjectError

    _require_project(request, name, "version.manage")
    mstore = request.app.state.modules
    operator = _operator(request)
    ids = list(dict.fromkeys(body.module_ids))
    if body.all_roots:
        ids += [m["module_id"] for m in mstore.list(name) if not m["parent_id"] and m.get("kind") != "terminal" and m["module_id"] not in ids]
    changed = 0
    try:
        for mid in ids:
            _module_of(request, name, mid, "version.manage")
            mstore.set_kind(mid, True, operator)
            changed += 1
        for mid in dict.fromkeys(body.unset_ids):
            _module_of(request, name, mid, "version.manage")
            mstore.set_kind(mid, False, operator)
            changed += 1
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    added = mstore.ensure_terminals(name, body.keys, created_by=operator, source="extracted")
    request.state.audit_detail = f"设为端 {len(ids)} 个，取消 {len(set(body.unset_ids))} 个，从需求加入 {len(added)} 个"
    return {**_project_terminals(request, name), "changed": changed + len(added), "tree": mstore.tree(name)}


def _module_of(request: Request, name: str, module_id: str, action: str, allow_deleted: bool = False) -> dict:
    _require_project(request, name, action)
    m = request.app.state.modules.get(module_id)
    if m is None or m["project"] != name or (m.get("deleted_at") and not allow_deleted):
        raise HTTPException(status_code=404, detail=f"模块不存在: {module_id}")
    return m


@router.put("/api/v1/projects/{name}/modules/{module_id}")
async def update_module(request: Request, name: str, module_id: str, body: ModuleUpdateBody) -> dict:
    from app.projects import ProjectError

    _module_of(request, name, module_id, "version.manage")
    try:
        m = request.app.state.modules.update(
            module_id, name=body.name, description=body.description,
            parent_id=body.parent_id if body.move else ..., operator=_operator(request),
        )
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {**m, "path": request.app.state.modules.path(m["module_id"])}


@router.post("/api/v1/projects/{name}/modules/reorder")
async def reorder_modules(request: Request, name: str, body: ModuleReorderBody) -> dict:
    from app.projects import ProjectError

    _require_project(request, name, "version.manage")
    try:
        request.app.state.modules.reorder(name, body.parent_id, body.ordered_ids)
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"project": name, "tree": request.app.state.modules.tree(name)}


@router.delete("/api/v1/projects/{name}/modules/{module_id}")
async def delete_module(request: Request, name: str, module_id: str, permanent: bool = False) -> dict:
    """删除模块：默认逻辑删除（含子树，可恢复）；permanent=true 物理删除，被用例引用时拒绝。"""
    from app.projects import ProjectError

    _require_project(request, name, "version.manage")
    _require_delete(request)
    mstore = request.app.state.modules
    try:
        if permanent:
            _module_of(request, name, module_id, "version.manage", allow_deleted=True)
            if not _can(request, name, "project.edit"):
                raise HTTPException(status_code=403, detail="永久删除仅限项目管理员")
            mstore.purge(module_id, _module_referenced(request, name))
            return {"deleted": module_id, "permanent": True}
        _module_of(request, name, module_id, "version.manage")
        removed = mstore.delete(module_id, operator=_operator(request))
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"deleted": module_id, "permanent": False, "removed": [m["module_id"] for m in removed]}


@router.post("/api/v1/projects/{name}/modules/{module_id}/restore")
async def restore_module(request: Request, name: str, module_id: str) -> dict:
    from app.projects import ProjectError

    _module_of(request, name, module_id, "version.manage", allow_deleted=True)
    try:
        m = request.app.state.modules.restore(module_id)
    except ProjectError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {**m, "path": request.app.state.modules.path(m["module_id"])}


@router.get("/api/v1/projects/cases")
async def list_project_cases(request: Request, project: str) -> dict:
    """项目用例库：跨任务聚合全部用例，带生命周期阶段与最新执行结果。"""
    from app.reports import project_cases

    _require_project(request, project, "case.view")
    records = request.app.state.tasks.list(limit=100000, project=project)
    return {"project": project,
            "cases": project_cases(records, project, plans=request.app.state.plans.list())}


CASE_PAGE_SIZES = (20, 50, 100, 200)



@router.get("/api/v1/projects/{name}")
async def get_project(request: Request, name: str) -> dict:
    """项目详情（记入最近访问）：实体字段、成员、版本与模块数。"""
    _require_project(request, name, "project.view")
    p = request.app.state.projects.get(name)
    if p is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    request.app.state.user_prefs.record_visit(_operator(request), name)
    view = _project_view(request, p)
    view["versions"] = len(request.app.state.versions.list(name))
    view["modules"] = len(request.app.state.modules.list(name))
    return view


# ---- 项目画像：AI 提炼 → 管理员确认 → 全链路注入 ----


class ProfileConfirmBody(BaseModel):
    profile: dict | None = None   # 管理员编辑后的画像；为空则直接采用当前草稿


class ProfileExtractBody(BaseModel):
    model: str | None = None


def _require_profile_admin(request: Request, name: str) -> None:
    """画像确认 / 手工维护 / 丢弃草稿：系统管理员或该项目的项目管理员。"""
    _require_project(request, name, "project.view")
    if not _can(request, name, "project.edit"):
        raise HTTPException(status_code=403, detail="仅管理员可确认项目画像")


def _profile_view(request: Request, name: str) -> dict:
    from app.knowledge.profile import SECTIONS, is_empty_profile, normalize_profile, should_auto_extract

    item = request.app.state.profiles.get(name) or {}
    active = normalize_profile(item.get("active")) if item.get("active") else None
    return {
        "project": name, "sections": SECTIONS,
        "active": active, "version": int(item.get("version") or 0),
        "confirmed_by": item.get("confirmed_by"), "confirmed_at": item.get("confirmed_at"),
        "draft": normalize_profile(item["draft"]) if item.get("draft") else None,
        "draft_meta": item.get("draft_meta"),
        "history": item.get("history") or [],
        "has_active": not is_empty_profile(active),
        "knowledge_auto": bool((request.app.state.projects.get(name) or {}).get("knowledge_auto", True)),
        "auto_due": should_auto_extract(request.app, name),
        "can_confirm": _can(request, name, "project.edit"),
        "rendered": request.app.state.profiles.render(
            name, get_settings().profile_budget_chars,
            description=(request.app.state.projects.get(name) or {}).get("description", "")),
    }


@router.get("/api/v1/projects/{name}/profile")
async def get_project_profile(request: Request, name: str) -> dict:
    _require_project(request, name, "project.view")
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    return _profile_view(request, name)


@router.post("/api/v1/projects/{name}/profile/extract")
async def extract_project_profile(request: Request, name: str, body: ProfileExtractBody | None = None) -> dict:
    """AI 提炼项目画像草稿：素材 = 项目描述 / 模块树 / 需求 / 已确认测试点 / 评审通过用例；增量更新生效版本。"""
    from app.agents.profile import run_profile_extract
    from app.knowledge.profile import gather_material

    _require_project(request, name, "point.ai")
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    _ai_ctx(request, project=name, purpose="项目画像提炼")
    material, stats = gather_material(request.app, name, get_settings().profile_material_chars)
    if not (stats["requirements"] or stats["tasks"]) and not (request.app.state.projects.get(name) or {}).get("description"):
        raise HTTPException(status_code=400, detail="项目还没有需求或任务等素材，无法提炼画像")
    current = (request.app.state.profiles.get(name) or {}).get("active")
    try:
        out = await run_profile_extract(request.app.state.llm, material, current, body.model if body else None)
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    request.app.state.profiles.save_draft(name, out["profile"], {"model": out["model_name"], "trigger": "manual",
                                                                 "by": _operator(request), **stats})
    request.state.audit_detail = f"素材：需求 {stats['requirements']} / 任务 {stats['tasks']} / 测试点 {stats['points']} / 用例 {stats['cases']}"
    logger.info("项目画像提炼完成：{}（{}），等待确认", name, out["model_name"])
    return _profile_view(request, name)


@router.post("/api/v1/projects/{name}/profile/confirm")
async def confirm_project_profile(request: Request, name: str, body: ProfileConfirmBody | None = None) -> dict:
    """确认生效（管理员）：采用草稿或传入编辑后的画像；生效后立即注入后续所有 AI 环节。"""
    from app.knowledge.profile import is_empty_profile

    _require_profile_admin(request, name)
    item = request.app.state.profiles.get(name) or {}
    profile = body.profile if body and body.profile is not None else None
    if profile is None and not item.get("draft"):
        raise HTTPException(status_code=409, detail="没有待确认的画像草稿")
    if is_empty_profile(profile if profile is not None else item.get("draft")):
        raise HTTPException(status_code=400, detail="画像内容为空，无法生效")
    request.app.state.profiles.confirm(name, profile, by=_operator(request),
                                       source="manual" if profile is not None else "draft")
    logger.info("项目画像已确认生效：{} v{}（{}）", name, request.app.state.profiles.get(name)["version"], _operator(request))
    return _profile_view(request, name)


@router.delete("/api/v1/projects/{name}/profile/draft")
async def discard_project_profile_draft(request: Request, name: str) -> dict:
    _require_profile_admin(request, name)
    request.app.state.profiles.discard_draft(name)
    return _profile_view(request, name)


# ---- 存量回溯：把上线前的历史任务 / 需求按自动沉淀规则补进知识库 ----


def _backfill_view(request: Request, name: str) -> dict:
    acc = _accumulator(request.app)
    p = request.app.state.projects.get(name) or {}
    return {"project": name, "knowledge_auto": bool(p.get("knowledge_auto", True)),
            "targets": acc.backfill_targets(name), "last": acc.backfill_status(name)}


def _schedule_backfill(app, projects: list[str], by: str | None) -> None:
    """多个项目串行回溯（向量化走外部 Embedding，串行避免并发打爆配额）；每个项目完成后按条件自动提炼一版画像草稿。"""
    acc = _accumulator(app)
    for name in projects:  # 先占位为 running，避免重复触发
        acc.backfills[name] = {"project": name, "status": "running", "by": by, "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "finished_at": None, "total": 0, "done": 0, "tasks": 0, "requirements": 0, "docs": 0,
                               "errors": 0, "error": None, "current": "排队中"}

    async def _job() -> None:
        for name in projects:
            await acc.backfill_project(name, by)
            _maybe_auto_profile(app, name, by)

    acc.schedule("backfill:" + ",".join(projects), _job)


@router.get("/api/v1/projects/{name}/knowledge/backfill")
async def get_project_backfill(request: Request, name: str) -> dict:
    _require_project(request, name, "project.view")
    if request.app.state.projects.get(name) is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    return _backfill_view(request, name)


@router.post("/api/v1/projects/{name}/knowledge/backfill")
async def backfill_project_knowledge(request: Request, name: str) -> dict:
    """回溯沉淀（管理员）：项目全部历史任务的需求原文 / 已确认测试点 / 评审通过用例 / 离线终稿与需求中心条目，
    后台按来源替换入库（可重复执行不堆积）；完成后按条件自动提炼一版画像草稿。"""
    _require_profile_admin(request, name)
    p = request.app.state.projects.get(name)
    if p is None:
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    if not p.get("knowledge_auto", True) or not get_settings().knowledge_auto_ingest:
        raise HTTPException(status_code=409, detail="本项目已关闭自动沉淀，请先在项目设置中开启")
    acc = _accumulator(request.app)
    if acc.backfill_running(name):
        raise HTTPException(status_code=409, detail="该项目正在回溯中，请稍候")
    targets = acc.backfill_targets(name)
    if not (targets["tasks"] or targets["requirements"]):
        raise HTTPException(status_code=400, detail="项目还没有可回溯的历史任务或需求")
    _schedule_backfill(request.app, [name], _operator(request))
    request.state.audit_detail = f"任务 {targets['tasks']} / 需求 {targets['requirements']}"
    return _backfill_view(request, name)


@router.get("/api/v1/knowledge/backfill")
async def list_knowledge_backfill(request: Request) -> dict:
    """全部项目的回溯状态（系统管理员）。"""
    _require_perm(request, "sys.knowledge")
    acc = _accumulator(request.app)
    items = []
    for p in request.app.state.projects.list(include_archived=False):
        items.append({"project": p["name"], "knowledge_auto": bool(p.get("knowledge_auto", True)),
                      "targets": acc.backfill_targets(p["name"]), "last": acc.backfill_status(p["name"])})
    return {"items": items, "running": any((x["last"] or {}).get("status") == "running" for x in items)}


@router.post("/api/v1/knowledge/backfill")
async def backfill_all_knowledge(request: Request) -> dict:
    """一键回溯全部项目（系统管理员）：跳过已关闭自动沉淀、没有历史产物、正在回溯中的项目，其余串行执行。"""
    _require_perm(request, "sys.knowledge")
    if not get_settings().knowledge_auto_ingest:
        raise HTTPException(status_code=409, detail="全局已关闭知识自动沉淀（knowledge_auto_ingest）")
    acc = _accumulator(request.app)
    picked, skipped = [], []
    for p in request.app.state.projects.list(include_archived=False):
        name = p["name"]
        t = acc.backfill_targets(name)
        if not p.get("knowledge_auto", True):
            skipped.append({"project": name, "reason": "已关闭自动沉淀"})
        elif acc.backfill_running(name):
            skipped.append({"project": name, "reason": "正在回溯中"})
        elif not (t["tasks"] or t["requirements"]):
            skipped.append({"project": name, "reason": "没有历史任务或需求"})
        else:
            picked.append(name)
    if picked:
        _schedule_backfill(request.app, picked, _operator(request))
    request.state.audit_detail = f"回溯 {len(picked)} 个项目，跳过 {len(skipped)} 个"
    return {"projects": picked, "skipped": skipped}


# 用例来源归类（用例库的来源列与筛选）：AI 编写 / 人工编写 / 导入
CASE_SOURCE_KINDS = {"ai": "ai", "ai_fix": "ai", "manual": "manual", "copy": "manual", "final": "manual", "import": "import"}


_LIBRARY_CACHE: dict[tuple, dict] = {}
_LIBRARY_CACHE_MAX = 4


def _library_rows(request: Request, project: str | None, business_line: str) -> dict:
    """用例库的底表：范围内全部正式用例，带归属的项目模块、来源大类与端，以及筛选前的各项计数。

    原来每翻一页、每改一个筛选条件都把范围内所有任务的所有用例重新聚合一遍（几万条用例时单进程要占住零点几秒到一秒）。
    现在按「任务 / 测试计划 / 模块树的版本号」缓存：三者都没变就直接用上一次的结果，翻页与筛选只在这份底表上过滤。
    返回的行是缓存里共用的，调用方只读、不得改。"""
    from app.module_links import link_terminals
    from app.reports import project_cases
    from app.terminals import case_terminals

    st = request.app.state
    visible = None if project else _visible_projects(request)
    line_projects = _line_projects(request, business_line)
    key = (project or "", None if visible is None else tuple(sorted(visible)),
           None if line_projects is None else tuple(sorted(line_projects)), st.tasks.rev, st.plans.rev, st.modules.rev)
    hit = _LIBRARY_CACHE.get(key)
    if hit is not None:
        return hit
    records = (st.tasks.list(limit=100000, project=project) if project
               else st.tasks.list(limit=100000, projects=visible))
    if line_projects is not None:
        records = [r for r in records if (r.context or {}).get("project") in line_projects]
    rows = [r for r in project_cases(records, project or None, plans=st.plans.list()) if r["review"] == "approved"]
    by_task = {r.task_id: r for r in records}
    trees: dict = {}
    links_of: dict[str, dict] = {}
    terms_of: dict[str, dict] = {}
    module_counts: dict[str, int] = {}
    module_id_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    terminal_counts: dict[str, int] = {}
    for r in rows:
        tid = r["task_id"]
        if r["module"]:
            module_counts[r["module"]] = module_counts.get(r["module"], 0) + 1
        if tid not in links_of:
            links_of[tid] = _task_module_links(request, by_task[tid], trees)
            tree = trees[(by_task[tid].context or {}).get("project") or ""]
            terms_of[tid] = case_terminals(by_task[tid], link_terminals(links_of[tid], tree))
        link = links_of[tid].get(str(r["module"] or "").strip()) or {}
        r["module_id"], r["module_path"], r["module_match"] = link.get("module_id", ""), link.get("path", ""), link.get("match", "none")
        module_id_counts[r["module_id"]] = module_id_counts.get(r["module_id"], 0) + 1
        r["source_kind"] = CASE_SOURCE_KINDS.get(r.get("source") or "ai", "manual")
        source_counts[r["source_kind"]] = source_counts.get(r["source_kind"], 0) + 1
        r["terminal"] = terms_of[tid].get(r["uid"]) or "other"
        terminal_counts[r["terminal"]] = terminal_counts.get(r["terminal"], 0) + 1
    out = {"rows": rows, "module_counts": module_counts, "module_id_counts": module_id_counts,
           "modules": sorted(module_counts), "creators": sorted({r["created_by"] for r in rows if r.get("created_by")}),
           "source_counts": source_counts, "terminal_counts": terminal_counts}
    while len(_LIBRARY_CACHE) >= _LIBRARY_CACHE_MAX:
        _LIBRARY_CACHE.pop(next(iter(_LIBRARY_CACHE)))
    _LIBRARY_CACHE[key] = out
    return out


@router.get("/api/v1/cases")
async def list_all_cases(
    request: Request, project: str | None = None, module: str = "", priority: str = "",
    review: str = "", keyword: str = "", page: int = 1, page_size: int = 20, business_line: str = "",
    exec_status: str = "", created_by: str = "", module_id: str = "",
    case_id: str = "", title: str = "", keywords: str = "", steps: str = "", source: str = "",
    terminal: str = "",
) -> dict:
    """全库用例列表（测试用例页）：只收录审核通过的正式用例——待审核 / 已驳回 / 草稿用例留在各自任务的用例审核页，
    不进入用例中心；跨项目/任务聚合，支持筛选与分页（20/50/100/200，默认 20）。

    筛选：模块 / 优先级 / 最新执行状态（exec_status=none 未执行，pass / fail / blocked / skipped）/ 创建人 /
    关键词（编号、标题、模块、关键词、前置条件、备注、来源测试点、步骤与预期）。
    分项查询（都是包含匹配、不分大小写，与上面的筛选一起按「且」组合）：case_id 编号 / title 标题 / keywords 用例关键词 /
    steps 前置条件、步骤与预期；每一项里用空格、逗号、顿号隔开的几个词要同时命中。
    source 来源：ai（AI 编写：生成与 AI 修改）/ manual（人工编写：人工新增、复制、终稿）/ import（导入）。
    terminal 端：每条带 terminal（见 app/terminals.py，跟随模块归属），按它筛选；返回 terminal_counts（筛选前各端的条数）。
    每条带归属的项目模块 module_id / module_path / module_match（见 app/module_links.py）；module_id 按项目模块筛选
    （含其下级模块，none = 未归属）。
    返回 module_counts（当前项目范围各模块正式用例数）、module_id_counts（按归属的项目模块计数，空串键 = 未归属）
    与 creators 供下拉。"""
    from app.module_links import NONE
    from app.reports import project_cases

    if page_size not in CASE_PAGE_SIZES:
        raise HTTPException(
            status_code=400,
            detail=f"page_size 仅支持 {'/'.join(map(str, CASE_PAGE_SIZES))}",
        )
    if project:
        _require_project(request, project, "case.view")
    base = _library_rows(request, project, business_line)
    rows = base["rows"]
    module_counts, module_id_counts = base["module_counts"], base["module_id_counts"]
    modules, creators, source_counts = base["modules"], base["creators"], base["source_counts"]
    terminal = terminal.strip()
    if terminal:   # 端：筛完再算各模块的数量，左侧选了端时模块树上的数字才对得上
        rows = [r for r in rows if r["terminal"] == terminal]
        module_id_counts = {}
        for r in rows:
            module_id_counts[r["module_id"]] = module_id_counts.get(r["module_id"], 0) + 1
    if source:
        if source not in ("ai", "manual", "import"):
            raise HTTPException(status_code=400, detail="source 仅支持 ai / manual / import")
        rows = [r for r in rows if r["source_kind"] == source]

    def _terms(text: str) -> list[str]:
        return [t for t in re.split(r"[\s,，、;；]+", text.strip().lower()) if t]

    def _steps_text(r: dict) -> str:
        parts = [r.get("precondition", "")]
        for st in r.get("steps") or []:
            if isinstance(st, dict):
                parts.extend([st.get("action", ""), st.get("expected", "")])
        return " ".join(str(x) for x in parts if x).lower()

    for terms, getter in ((_terms(case_id), lambda r: str(r["case_id"] or "").lower()),
                          (_terms(title), lambda r: str(r["title"] or "").lower()),
                          (_terms(keywords), lambda r: str(r["keywords"] or "").lower()),
                          (_terms(steps), _steps_text)):
        if terms:
            rows = [r for r in rows if all(t in getter(r) for t in terms)]
    if module:
        rows = [r for r in rows if r["module"] == module]
    if module_id == NONE:
        rows = [r for r in rows if not r["module_id"]]
    elif module_id:
        wanted = {module_id, *request.app.state.modules.descendants(module_id)}
        rows = [r for r in rows if r["module_id"] in wanted]
    if priority:
        rows = [r for r in rows if r["priority"] == priority]
    if review and review != "approved":  # 用例中心只有正式用例，其他阶段一律为空
        rows = []
    if exec_status:
        if exec_status == "none":
            rows = [r for r in rows if not r.get("exec")]
        else:
            rows = [r for r in rows if (r.get("exec") or {}).get("status") == exec_status]
    if created_by:
        rows = [r for r in rows if r.get("created_by") == created_by]
    if keyword:
        kw = keyword.lower()

        def _haystack(r: dict) -> str:
            parts = [r["title"], r["case_id"], r["keywords"], r["module"], r.get("precondition", ""), r.get("remark", ""),
                     *(r.get("point_ids") or [])]
            for st in r.get("steps") or []:
                if isinstance(st, dict):
                    parts.extend([st.get("action", ""), st.get("expected", "")])
            return " ".join(str(x) for x in parts if x).lower()

        rows = [r for r in rows if kw in _haystack(r)]
    total = len(rows)
    pages = max(1, -(-total // page_size))
    page = min(max(1, page), pages)
    start = (page - 1) * page_size
    return {
        "cases": rows[start:start + page_size],
        "total": total, "page": page, "page_size": page_size, "pages": pages,
        "modules": modules, "module_counts": module_counts, "module_id_counts": module_id_counts, "creators": creators,
        "source_counts": source_counts, "terminal_counts": base["terminal_counts"],
    }


# ---- 项目依赖关系（项目知识库：需求功能依赖 / 用例依赖链路，项目级隔离）----


def _dep_nodes(request: Request, project: str, kind: str, module: str = "", requirement_id: str = "") -> dict[str, dict]:
    """依赖图节点全集（本项目）：需求实体 或 正式用例；用例可按模块 / 需求缩小范围。"""
    from app.agents.analysis import item_text

    tasks_store = request.app.state.tasks
    if kind == "requirement":
        nodes = {}
        for r in request.app.state.requirements.list(project=project):
            a = r.get("analysis") or {}
            # 迁移来的需求往往只有文件名标题、没有分析：用原文摘要 + 关联任务的模块/测试点补足识别输入
            modules: list[str] = []
            points: list[str] = []
            for tid in r.get("tasks") or []:
                t = tasks_store.get(tid)
                if t is None:
                    continue
                for m in ((t.analysis or {}).get("test_points") or []):
                    if not isinstance(m, dict):
                        continue
                    if m.get("module") and m["module"] not in modules:
                        modules.append(m["module"])
                    for pt in m.get("points") or []:
                        text = pt.get("point") if isinstance(pt, dict) else pt   # 旧任务的测试点是纯字符串
                        if len(points) < 8 and text:
                            points.append(str(text))
                for c in ((t.result or {}).get("cases") or []):
                    if c.get("module") and c["module"] not in modules:
                        modules.append(c["module"])
            summary = " ".join((r.get("raw_text") or "").split())[:240]
            nodes[r["req_id"]] = {"id": r["req_id"], "title": r["title"], "status": r.get("status"),
                                  "module_id": r.get("module_id"), "tasks": len(r.get("tasks") or []),
                                  "features": [item_text(x) for x in a.get("features") or [] if item_text(x)],
                                  "dependencies": [item_text(x) for x in a.get("dependencies") or [] if item_text(x)],
                                  "summary": summary, "modules": modules[:12], "points": points}
        return nodes
    from app.reports import project_cases
    records = tasks_store.list(limit=100000, project=project)
    preconditions = {str(c.get("uid") or ""): c.get("precondition", "")
                     for r in records for c in ((r.result or {}).get("cases") or [])}
    first_steps = {str(c.get("uid") or ""): ((c.get("steps") or [{}])[0] or {}).get("action", "")
                   for r in records for c in ((r.result or {}).get("cases") or [])}
    nodes = {}
    for row in project_cases(records, project):
        if module and row["module"] != module:
            continue
        if requirement_id and requirement_id not in (row.get("requirement_ids") or [row.get("requirement_id")]):
            continue
        nodes[row["uid"]] = {"id": row["uid"], "case_id": row["case_id"], "title": row["title"], "module": row["module"],
                             "task_id": row["task_id"], "requirement_id": row.get("requirement_id"),
                             "requirement_title": row.get("requirement_title"), "review": row["review"],
                             "priority": row["priority"], "precondition": preconditions.get(row["uid"], ""),
                             "first_step": first_steps.get(row["uid"], "")}
    return nodes


def _dep_scope(kind: str, module: str = "", requirement_id: str = "") -> str:
    return f"{kind}:{module or requirement_id or '*'}"


def _dep_kind(kind: str) -> str:
    from app.dependencies import KINDS
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail=f"kind 仅支持 {'/'.join(KINDS)}")
    return kind


@router.get("/api/v1/projects/{name}/dependencies")
async def dependency_graph(request: Request, name: str, kind: str = "requirement", module: str = "",
                           requirement_id: str = "") -> dict:
    """项目依赖图：节点 + 边（含 AI 待确认草稿）+ 拓扑分层 / 最长链路 / 成环告警 + 免 AI 启发式建议。只含本项目数据。"""
    from app.dependencies import KINDS, analyze_graph, requirement_hints

    _require_project(request, name, "knowledge.view")
    kind = _dep_kind(kind)
    all_nodes = _dep_nodes(request, name, kind)
    store = request.app.state.dependencies
    edges = [e for e in store.edges(name, kind) if e["from"] in all_nodes and e["to"] in all_nodes]
    if kind == "case" and (module or requirement_id):
        scope = _dep_nodes(request, name, kind, module=module, requirement_id=requirement_id)
        edges = [e for e in edges if e["from"] in scope or e["to"] in scope]
        keep = set(scope) | {e["from"] for e in edges} | {e["to"] for e in edges}
        all_nodes = {k: v for k, v in all_nodes.items() if k in keep}
    graph = analyze_graph(all_nodes, edges)
    display = analyze_graph(all_nodes, edges, include_proposed=True)
    hints = []
    if kind == "requirement":
        hints = requirement_hints(list(request.app.state.requirements.list(project=name)), edges)
    nodes_out = {k: {kk: vv for kk, vv in v.items()
                     if kk not in ("features", "dependencies", "precondition", "summary", "points", "first_step")}
                 for k, v in all_nodes.items()}
    # 自动识别状态：需求图整体一个范围；用例图按模块 / 需求各一个范围，全部模块视图看各模块是否都跑过
    all_modules = sorted({n["module"] for n in all_nodes.values() if n.get("module")}) if kind == "case" else []
    if kind == "case" and not (module or requirement_id):
        pending_modules = [m for m in all_modules if not store.auto_done(name, _dep_scope(kind, module=m))]
        auto_done = not pending_modules
    else:
        pending_modules = []
        auto_done = store.auto_done(name, _dep_scope(kind, module, requirement_id)) is not None
    return {"project": name, "kind": kind, "relations": KINDS[kind], "nodes": nodes_out, "edges": edges,
            **graph, "display_levels": display["levels"], "hints": hints,
            "auto_done": auto_done, "pending_modules": pending_modules, "modules": all_modules,
            "can_manage": _can_do(request, name, "knowledge.manage")}


def _can_do(request: Request, project: str, action: str) -> bool:
    return _can(request, project, action)


class DependencyEdgeBody(BaseModel):
    kind: str = "requirement"
    src: str = Field(alias="from")
    dst: str = Field(alias="to")
    relation: str = "depends"
    note: str = ""

    model_config = {"populate_by_name": True}


@router.post("/api/v1/projects/{name}/dependencies/edges")
async def dependency_add(request: Request, name: str, body: DependencyEdgeBody) -> dict:
    """人工新增依赖（立即生效）。两端必须都是本项目的需求 / 用例，前置关系不能成环。"""
    from app.dependencies import DependencyError

    _require_project(request, name, "knowledge.manage")
    kind = _dep_kind(body.kind)
    nodes = _dep_nodes(request, name, kind)
    for nid in (body.src, body.dst):
        if nid not in nodes:
            raise HTTPException(status_code=400, detail=f"节点不属于项目「{name}」或不存在: {nid}")
    try:
        edge = request.app.state.dependencies.add(name, kind, body.src, body.dst, body.relation, body.note,
                                                  by=_operator(request))
    except DependencyError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"edge": edge}


@router.post("/api/v1/projects/{name}/dependencies/edges/{edge_id}/confirm")
async def dependency_confirm(request: Request, name: str, edge_id: str, kind: str = "requirement") -> dict:
    from app.dependencies import DependencyError

    _require_project(request, name, "knowledge.manage")
    try:
        edge = request.app.state.dependencies.confirm(name, _dep_kind(kind), edge_id, by=_operator(request))
    except DependencyError as e:
        raise HTTPException(status_code=400 if "循环" in str(e) else 404, detail=str(e))
    return {"edge": edge}


@router.delete("/api/v1/projects/{name}/dependencies/edges/{edge_id}")
async def dependency_delete(request: Request, name: str, edge_id: str, kind: str = "requirement") -> dict:
    from app.dependencies import DependencyError

    _require_project(request, name, "knowledge.manage")
    _require_delete(request)
    try:
        edge = request.app.state.dependencies.remove(name, _dep_kind(kind), edge_id)
    except DependencyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"removed": edge}


class DependencyInferBody(BaseModel):
    kind: str = "requirement"
    module: str = ""            # 用例图：按模块圈定范围（避免一次送入整库）
    requirement_id: str = ""    # 用例图：按需求圈定范围
    all_modules: bool = False   # 用例图：逐模块识别尚未自动跑过的模块（打开「全部模块」视图时的自动生成）
    force: bool = False         # all_modules 时忽略「已跑过」标记，全部重新识别（人工点按钮）
    model: str | None = None


async def _infer_scope(request: Request, name: str, kind: str, module: str, requirement_id: str,
                       model: str | None) -> dict:
    from app.agents.graph import _chat_json
    from app.agents.prompts import wrap_data
    from app.dependencies import KINDS, DependencyError, build_infer_input
    from app.prompts import prompt_text

    store = request.app.state.dependencies
    nodes = _dep_nodes(request, name, kind, module=module, requirement_id=requirement_id)
    scope = _dep_scope(kind, module, requirement_id)
    if len(nodes) < 2:
        store.mark_auto(name, scope)
        return {"proposed": [], "skipped": [], "model": None, "nodes": len(nodes), "scope": scope, "reason": "节点不足 2 个"}
    if len(nodes) > 200:
        raise HTTPException(status_code=400, detail=f"范围内节点 {len(nodes)} 个，超过单次识别上限 200，请缩小模块范围")
    _ai_ctx(request, project=name, requirement_id=requirement_id or None)
    label = "需求列表" if kind == "requirement" else "用例列表"
    scope_text = f"「{name}」" + (f" 模块「{module}」" if module else "")
    messages = [{"role": "system", "content": prompt_text("dependency_infer")},
                {"role": "user", "content": f"{label}（同一项目{scope_text}）：\n{wrap_data(label, build_infer_input(kind, list(nodes.values())))}"}]
    try:
        data, result = await _chat_json(request.app.state.llm, messages, model)
    except UnknownModelError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (MissingAPIKeyError, LLMOutputError, AllModelsFailedError) as e:
        raise HTTPException(status_code=502, detail=str(e))
    proposed, skipped = [], []
    for raw in data.get("edges") or []:
        src, dst, rel = str(raw.get("from") or "").strip(), str(raw.get("to") or "").strip(), str(raw.get("relation") or "").strip()
        if src not in nodes or dst not in nodes:
            skipped.append({"from": src, "to": dst, "reason": "编号不在范围内"}); continue
        if rel not in KINDS[kind]:
            skipped.append({"from": src, "to": dst, "reason": f"关系类型不合法: {rel}"}); continue
        try:
            proposed.append(store.add(name, kind, src, dst, rel, by=_operator(request), source="ai",
                                      reason=str(raw.get("reason") or "")))
        except DependencyError as e:
            skipped.append({"from": src, "to": dst, "reason": str(e)})
    store.mark_auto(name, scope)
    logger.info("项目 {} {} 依赖识别（{}）：提案 {} 条，跳过 {} 条（{}）", name, kind, scope, len(proposed), len(skipped), result.model_name)
    return {"proposed": proposed, "skipped": skipped, "model": result.model_name, "nodes": len(nodes), "scope": scope}


@router.post("/api/v1/projects/{name}/dependencies/infer")
async def dependency_infer(request: Request, name: str, body: DependencyInferBody) -> dict:
    """AI 识别依赖：只在本项目节点间识别，结果以草稿（proposed）入库，人工确认后生效。
    需求图整体识别；用例图按模块 / 需求圈定，或 all_modules 逐模块识别尚未跑过的模块（前端打开视图时自动触发）。"""
    _require_project(request, name, "knowledge.manage")
    kind = _dep_kind(body.kind)
    if kind == "case" and body.all_modules:
        store = request.app.state.dependencies
        modules = sorted({n["module"] for n in _dep_nodes(request, name, kind).values() if n.get("module")})
        todo = [m for m in modules if body.force or store.auto_done(name, _dep_scope(kind, module=m)) is None]
        results = []
        for m in todo[:20]:   # 单次最多 20 个模块，其余下次打开视图继续
            try:
                results.append(await _infer_scope(request, name, kind, m, "", body.model))
            except HTTPException as e:
                results.append({"scope": _dep_scope(kind, module=m), "proposed": [], "skipped": [], "error": e.detail})
        return {"proposed": [p for r in results for p in r["proposed"]],
                "skipped": [x for r in results for x in r["skipped"]],
                "modules": [r["scope"].split(":", 1)[1] for r in results],
                "errors": [r["error"] for r in results if r.get("error")],
                "remaining": max(0, len(todo) - 20)}
    if kind == "case" and not (body.module or body.requirement_id):
        raise HTTPException(status_code=400, detail="用例依赖识别请先选择模块或需求，避免一次送入整个用例库")
    return await _infer_scope(request, name, kind, body.module, body.requirement_id, body.model)


# ---- 报表 ----


@router.get("/api/v1/reports/summary")
async def reports_summary(
    request: Request, days: int = 30, project: str | None = None
) -> dict:
    """报表聚合：任务/用例产出、AI 一次通过率、采纳率、审核动作、趋势与分布。

    days=0 表示全部历史。纯留痕统计，不产生模型调用。
    """
    from app.reports import summarize

    if project:
        _require_project(request, project, "project.view")
    records = (request.app.state.tasks.list(limit=100000, project=project) if project
               else request.app.state.tasks.list(limit=100000, projects=_visible_projects(request)))
    data = summarize(records, days=max(0, days), project=project,
                     plans=request.app.state.plans.list())
    rules = request.app.state.rules   # 选了项目只数该项目的（含全局规则）
    data["rules"] = {
        "candidates": len(rules.list("candidate", project)),
        "active": len(rules.list("active", project)),
    }
    return data


# ---- 学习候选与规则库（需求三十六~三十九）----


@router.get("/api/v1/learning/rules")
async def list_rules(request: Request, status: str | None = None, project: str | None = None) -> dict:
    _require_perm(request, "sys.learning")  # 学习规则页仅管理员可见；规则注入生成走服务端内部逻辑，不受影响
    return {"rules": [r.model_dump() for r in request.app.state.rules.list(status, project)]}


class LearningAnalyzeBody(BaseModel):
    project: str | None = None
    model: str | None = None


@router.post("/api/v1/learning/analyze")
async def analyze_learning(request: Request, body: LearningAnalyzeBody | None = None) -> dict:
    _ai_ctx(request, project=(body.project if body else None), purpose="修改习惯学习")
    """分析人工修改留痕，提炼规则候选（需求三十八，仅管理员）：候选须人工确认后才生效。"""
    _require_perm(request, "sys.learning")
    from app.agents.quality import run_learning_analysis
    from app.learning import collect_samples

    body = body or LearningAnalyzeBody()
    project = (body.project or "").strip() or None
    samples = collect_samples(request.app.state.tasks, project=project,
                              plans=request.app.state.plans, requirements=request.app.state.requirements)
    if not samples:
        return {"candidates": [], "samples": 0, "by_project": [], "message": "暂无人工修改留痕可供学习"}
    # 按项目分组各调一次：不同项目的修改习惯不能混在一批里归纳（A 项目「主流程统一 P0」会被当成 B 项目的规则），
    # 候选归到各自的项目；没选项目时就是把每个有留痕的项目各分析一遍。任务项目为「-」/ 空的归「无项目」
    groups: dict[str, list[dict]] = {}
    for smp in samples:
        key = project or (str(smp.get("项目") or "").strip() if str(smp.get("项目") or "").strip() not in ("", "-") else "")
        groups.setdefault(key, []).append(smp)
    order = sorted(groups, key=lambda k: (k == "", k))

    async def _one(key: str) -> dict:
        try:
            cands = await run_learning_analysis(request.app.state.llm, groups[key], body.model, project=key or None)
        except (MissingAPIKeyError, AllModelsFailedError, LLMOutputError) as e:
            return {"project": key or None, "samples": len(groups[key]), "added": [], "error": str(e)}
        added = request.app.state.rules.add_candidates(cands, project=key or None)
        return {"project": key or None, "samples": len(groups[key]), "added": added}

    import asyncio as _asyncio
    results = await _asyncio.gather(*[_one(k) for k in order])
    if all(r.get("error") for r in results):
        raise HTTPException(status_code=502, detail="；".join(str(r["error"]) for r in results))
    added = [r for res in results for r in res["added"]]
    logger.info("学习分析：{} 个项目 / 样本 {} 条 → 新候选 {} 条（{}）", len(order), len(samples), len(added),
                "，".join(f"{r['project'] or '无项目'} {len(r['added'])}" for r in results))
    return {
        "candidates": [r.model_dump() for r in added],
        "samples": len(samples),
        "by_project": [{"project": r["project"], "samples": r["samples"], "added": len(r["added"]),
                        **({"error": r["error"]} if r.get("error") else {})} for r in results],
        "total_candidates": len(request.app.state.rules.list("candidate", project)),
    }


class RuleConfirmBody(BaseModel):
    scope: str  # system / team / project / module
    project: str | None = None
    module: str | None = None


@router.post("/api/v1/learning/rules/{rule_id}/confirm")
async def confirm_rule(request: Request, rule_id: str, body: RuleConfirmBody) -> dict:
    """负责人确认候选生效（需求三十八：加入项目规则/团队规则），并指定适用范围（需求三十九）。"""
    _require_perm(request, "sys.learning")
    try:
        rule = request.app.state.rules.confirm(rule_id, body.scope, body.project, body.module)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return rule.model_dump()


@router.post("/api/v1/learning/rules/{rule_id}/ignore")
async def ignore_rule(request: Request, rule_id: str) -> dict:
    _require_perm(request, "sys.learning")
    try:
        return request.app.state.rules.ignore(rule_id).model_dump()
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]))


class RuleUpdateBody(BaseModel):
    content: str


@router.put("/api/v1/learning/rules/{rule_id}")
async def update_rule(request: Request, rule_id: str, body: RuleUpdateBody) -> dict:
    _require_perm(request, "sys.learning")
    try:
        return request.app.state.rules.update(rule_id, body.content).model_dump()
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/api/v1/learning/rules/{rule_id}")
async def delete_rule(request: Request, rule_id: str) -> dict:
    _require_perm(request, "sys.learning")
    if not request.app.state.rules.delete(rule_id):
        raise HTTPException(status_code=404, detail=f"规则不存在: {rule_id}")
    return {"deleted": rule_id}


@router.post("/api/v1/tasks/{task_id}/final")
async def upload_final_cases(
    request: Request, task_id: str,
    files: list[UploadFile] = File(default=[]), file: UploadFile | None = File(default=None),
    apply: bool = Form(default=False),
) -> dict:
    """离线评审终稿回传（F-6-8）：上传人工定稿文件，与生成结果做字段级 diff 留痕。

    与在线评审（F-6-6）构成评审闭环双通道，diff 是离线通道的学习语料入口。
    终稿可分多个文件上传（如按模块拆分的多个 Excel），合并后作为一份终稿对比。
    apply=true「以终稿为准」：文件里的用例直接成为线上用例（配得上的沿用 uid、内容变了版本 +1，文件里没有的进回收站，
    多出来的新增，顺序按文件、编号重排），整份标为人工定稿（已通过、锁定）；diff 留痕照旧。
    """
    import asyncio

    from app.knowledge.importers import CaseImportError, parse_cases_file
    from app.tasks.diff import diff_cases

    settings = get_settings()
    store = request.app.state.tasks
    record = _task(request, task_id, "case.review")
    if not (record.result or {}).get("cases"):
        raise HTTPException(status_code=409, detail="任务无生成结果，无法对比终稿")
    if apply and record.status != "completed":
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，不能用终稿覆盖用例")

    uploads = _upload_list(files, file, "终稿文件")
    final_cases: list[dict] = []
    names: list[str] = []
    paths: list[str] = []  # 落盘相对路径：回溯沉淀时重新解析终稿
    for upload in uploads:
        name = _safe_filename(upload.filename)
        saved = await _read_upload(upload, store.output_dir / task_id / "final", settings.max_upload_size_mb * 1024 * 1024)
        try:
            final_cases.extend(await asyncio.to_thread(parse_cases_file, saved))
        except (CaseImportError, UnsafeFileError, UnicodeDecodeError, ValueError) as e:
            logger.warning("用例文件 {} 解析失败：{}", name, e)   # 提示只回给页面的话事后查不到原因
            raise HTTPException(status_code=400, detail=f"{name}：{e}" if len(uploads) > 1 else str(e))
        names.append(name)
        paths.append(str(saved.relative_to(store.output_dir)))

    diff = diff_cases(record.result["cases"], final_cases)
    logger.info("任务 {} 终稿回传 diff：{}", task_id, diff["stats"])
    _by = _operator(request)
    record.offline_review = {
        "filename": "、".join(names),
        "files": names,
        "paths": paths,
        "by": _by,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **diff,
    }
    _acc = _accumulator(request.app)
    if not apply:
        store.save(record)
        _acc.schedule(f"final:{task_id}", lambda: _acc.ingest_cases(record, _by, cases=final_cases, label="离线终稿"))
        return {"task_id": task_id, "stats": diff["stats"], "added": diff["added"],
                "deleted": diff["deleted"], "modified": diff["modified"]}

    # ---- 以终稿为准：覆盖线上用例并整份标为人工定稿 ----
    from app.agents import GenerationResult
    from app.agents.service import _renumber
    from app.recycle import add_to_bin
    from app.tasks.final_apply import apply_final
    from app.tasks.points import new_uid
    from app.versions import case_entities, ensure_versions, record_version

    plan = apply_final(record.result["cases"], final_cases, new_uid)
    if plan["invalid"]:
        raise HTTPException(status_code=400, detail="终稿里有用例不合法，整份未应用：" + "；".join(plan["invalid"][:10])
                            + (f"…（共 {len(plan['invalid'])} 条）" if len(plan["invalid"]) > 10 else ""))
    if plan["deleted"]:
        _require_delete(request)   # 文件里没有的用例要进回收站：删除权限与在线评审删除一致
    ensure_versions(task_id, "case", case_entities(record.result["cases"]), by=record.created_by)   # 存量任务打底首版
    for uid, _before, after in plan["modified"]:
        record_version(task_id, "case", uid, "final", after, by=_by, reason="离线终稿覆盖")
    for case in plan["deleted"]:
        uid = str(case.get("uid") or "")
        add_to_bin(task_id, "case", uid, f"{case.get('case_id', '')} {case.get('title', '')}",
                   {"case": case, "review": dict(record.case_reviews.get(uid) or {})}, by=_by)
        record.case_reviews.pop(uid, None)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for case in plan["cases"]:   # 人工定稿即通过并锁定；驳回意见清掉
        state = record.case_reviews.setdefault(case["uid"], {"status": "pending", "comment": "", "reject_count": 0, "locked": False})
        state.update(status="approved", locked=True, comment="离线终稿", fields=[], steps=[])
        state.pop("reject_types", None)
    record.review_log.append({"action": "final_apply", "by": _by, "at": now, "file": "、".join(names),
                              "modified": len(plan["modified"]), "added": len(plan["added"]), "deleted": len(plan["deleted"])})
    result = GenerationResult.model_validate({**record.result, "cases": plan["cases"]})
    _renumber(result.cases)
    for case in result.cases:   # 新增的记首版（配上的已在上面记过改动版本）
        if any(case.uid == a["uid"] for a in plan["added"]):
            record_version(task_id, "case", case.uid, "import", case.model_dump(), by=_by, reason="离线终稿新增")
    record.offline_review.update(applied=True, apply_stats={"total": len(result.cases), "modified": len(plan["modified"]),
                                                            "added": len(plan["added"]), "deleted": len(plan["deleted"])})
    response = _finalize_task(store, task_id, store.output_dir / task_id, record.sources, result,
                              request.app.state.templates.get((record.context or {}).get("template_id")))
    logger.info("任务 {} 终稿覆盖：{} 条用例（改 {} / 增 {} / 删 {}），全部标为人工定稿", task_id, len(result.cases),
                len(plan["modified"]), len(plan["added"]), len(plan["deleted"]))
    request.state.audit_detail = f"以终稿为准：{len(result.cases)} 条（改 {len(plan['modified'])} / 增 {len(plan['added'])} / 删 {len(plan['deleted'])}）"
    # 知识沉淀：全部用例已是评审通过的，按「评审通过用例」入库；之前以「离线终稿」来源入过的清掉，不重复
    _acc.schedule(f"cases:{task_id}", lambda: _acc.ingest_cases(store.get(task_id), _by))
    _acc.schedule(f"final:{task_id}", lambda: _acc.ingest_cases(store.get(task_id), _by, cases=[], label="离线终稿"))
    return {**response, "stats": diff["stats"], "added": diff["added"], "deleted": diff["deleted"], "modified": diff["modified"],
            "applied": True, "apply_stats": record.offline_review["apply_stats"]}


@router.get("/api/v1/tasks")
async def list_tasks(
    request: Request, status: str | None = None, project: str | None = None,
    created_by: str | None = None, limit: int = 50, business_line: str = "",
    include_deleted: bool = False,
) -> dict:
    """任务列表（F-6-1）：倒序返回任务概要（含项目名与创建人），支持按状态/项目/创建人/产品线过滤。

    include_deleted=true 连已删除的任务一起返回（带 deleted_at / deleted_by，供「已删除」筛选与恢复），仅有删除权限者可用。
    """
    if include_deleted:
        _require_delete(request)
    records = request.app.state.tasks.list(status=status, limit=100000, projects=_visible_projects(request),
                                           deleted=None if include_deleted else False)
    if project is not None:
        records = [r for r in records if (r.context or {}).get("project") == project]
    line_projects = _line_projects(request, business_line)
    if line_projects is not None:
        records = [r for r in records if (r.context or {}).get("project") in line_projects]
    if created_by is not None:
        records = [r for r in records if r.created_by == created_by]
    records = records[:limit]
    trees: dict = {}
    return {
        "tasks": [
            {
                "task_id": r.task_id,
                **_task_scope(request, r, trees),
                "status": r.status,
                "progress": r.progress,
                "created_at": r.created_at,
                "sources": r.sources,
                "project": (r.context or {}).get("project"),
                "requirement_id": (r.context or {}).get("requirement_id"),
                "requirement_title": (r.context or {}).get("requirement_title"),
                "created_by": r.created_by,
                "case_count": len((r.result or {}).get("cases", [])),
                "point_count": sum(len(m.get("points") or []) for m in (r.analysis or {}).get("test_points") or []),
                "point_approved": sum(1 for m in (r.analysis or {}).get("test_points") or [] for p in m.get("points") or []
                                      if isinstance(p, dict) and p.get("status") == "approved"),
                # 待审数：审核页的任务选择列表用（没有审核记录的按待审算，草稿不算）
                "point_pending": sum(1 for m in (r.analysis or {}).get("test_points") or [] for p in m.get("points") or []
                                     if isinstance(p, dict) and p.get("status", "pending") == "pending"),
                "case_pending": sum(1 for c in (r.result or {}).get("cases", [])
                                    if (r.case_reviews.get(str(c.get("uid") or "")) or {}).get("status", "pending") == "pending"),
                # 已通过 / 已驳回数：设计任务页每行的「正式 / 待审 / 驳回」用（原来为这几个数字拉项目的全部用例，一次几十 MB）
                **_case_review_counts(r),
                "revision_count": len(r.revisions),
                "error": r.error,
                **({"deleted_at": r.deleted_at, "deleted_by": r.deleted_by} if r.deleted_at else {}),
            }
            for r in records
        ]
    }


def _delete_task(request: Request, task_id: str) -> TaskRecord:
    """删除任务的统一校验：存在且可见 → 项目内 case.edit → 删除权限（仅管理员）→ 不在执行中。"""
    record = _task(request, task_id, "case.edit")
    _require_delete(request)
    if record.status in ("queued", "running"):
        raise HTTPException(status_code=409, detail="任务正在执行中，请先取消再删除")
    deleted = request.app.state.tasks.delete(task_id, by=_operator(request))
    if deleted is None:
        raise HTTPException(status_code=409, detail="任务当前不可删除")
    _accumulator(request.app).forget(task_id)  # 自动沉淀的知识随任务删除
    return deleted


class TaskBatchDeleteBody(BaseModel):
    ids: list[str]


@router.post("/api/v1/tasks/batch-delete")
async def batch_delete_tasks(request: Request, body: TaskBatchDeleteBody) -> dict:
    """任务列表批量删除：逐个套用单条规则，不存在 / 无权限 / 执行中的跳过并带原因返回，其余逻辑删除（可恢复）。"""
    deleted: list[str] = []
    skipped: list[dict] = []
    for task_id in dict.fromkeys(body.ids):
        try:
            _delete_task(request, task_id)
            deleted.append(task_id)
        except HTTPException as e:
            skipped.append({"task_id": task_id, "reason": str(e.detail)})
    request.state.audit_detail = f"删除 {len(deleted)} 个，跳过 {len(skipped)} 个"
    return {"deleted": deleted, "skipped": skipped}


@router.delete("/api/v1/tasks/{task_id}")
async def delete_task(request: Request, task_id: str) -> dict:
    """逻辑删除任务（任务列表「删除」）：任务及其测试点 / 用例从列表与详情隐藏，不再进入用例中心、报表与知识统计；
    版本历史、回收站与审计留档保留；有删除权限者可在任务列表「已删除」里恢复。测试计划里的用例快照独立于任务，不受影响。"""
    record = _delete_task(request, task_id)
    return {"task_id": task_id, "deleted": True, "deleted_at": record.deleted_at}


@router.post("/api/v1/tasks/{task_id}/restore")
async def restore_task(request: Request, task_id: str) -> dict:
    """恢复已删除的任务：回到列表与详情，用例重新计入用例中心与统计。"""
    store = request.app.state.tasks
    record = store.get(task_id, include_deleted=True)
    if record is None or not record.deleted_at:
        raise HTTPException(status_code=404, detail=f"已删除的任务不存在: {task_id}")
    _require_project(request, (record.context or {}).get("project"), "case.edit")
    _require_delete(request)
    store.restore(task_id)
    _acc = _accumulator(request.app)
    _by = _operator(request)
    _acc.schedule(f"restore:{task_id}", lambda: _acc.reingest_task(store.get(task_id), _by))
    return {"task_id": task_id, "deleted": False}


@router.post("/api/v1/tasks/{task_id}/cancel")
async def cancel_task(request: Request, task_id: str, force: bool = False) -> dict:
    """取消进行中的后台任务（任务管理）：中断执行，任务标记失败并留痕取消原因。

    force=true：没有后台执行句柄却一直 queued / running 的孤儿任务直接标记失败（之后可「继续完成」）。
    """
    store = request.app.state.tasks
    record = _task(request, task_id, "point.ai")
    if record.status not in ("queued", "running"):
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，无可取消的执行")
    forced = force and not store.job_active(task_id)
    if not store.cancel(task_id, force=force):
        raise HTTPException(
            status_code=409,
            detail="该任务没有后台执行句柄（正在前台同步请求中执行，或句柄已丢失）：等待其完成，"
                   "或确认它确实没在跑后用「标记失败」（force=true）结束它再继续完成",
        )
    return {"task_id": task_id, "status": "failed", "canceled": True, "forced": forced}


@router.post("/api/v1/tasks/{task_id}/retry")
async def retry_task(request: Request, task_id: str) -> dict:
    """失败任务「继续完成」（断点续跑）：沿用原需求 / 模型 / 模板 / 项目，复用检查点里已完成的拆解与模块，只补缺失部分。

    模型欠费 / 配额用尽等导致中途失败的任务，充值或换模型后点此即可从断点恢复；已完成但有模块生成失败的任务同样可补全。
    """
    from app.agents.service import GenerationResult
    from app.tasks.points import confirmable_points

    store = request.app.state.tasks
    record = _task(request, task_id, "point.ai")
    ctx = record.context or {}
    info = _resume_info(record)
    if record.status not in ("failed", "completed") or not info["resumable"]:
        raise HTTPException(status_code=409, detail=f"任务状态为 {record.status}，没有可继续的内容")
    if info["mode"] == "restore":
        # 已有生成结果的失败任务：恢复为已完成（用例与审核原样），新通过的测试点在测试点页再点生成
        record.status, record.error, record.progress = "completed", None, None
        store.save(record)
        pending = _points_pending_generation(record)
        logger.info("任务 {} 恢复为已完成（增量生成中断），待生成测试点 {} 条", task_id, sum(len(p["points"]) for p in pending))
        return {"task_id": task_id, "status": "completed", "mode": "restore",
                "pending_points": sum(len(p["points"]) for p in pending), "poll_url": f"/api/v1/tasks/{task_id}"}
    if not (ctx.get("requirement") or "").strip():
        raise HTTPException(status_code=409, detail="任务缺少需求文本，无法继续（请重新创建）")
    template = request.app.state.templates.get(ctx.get("template_id"))
    if template is None:
        raise HTTPException(status_code=409, detail="任务使用的模板已不存在，无法继续")
    task_dir = store.output_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    record.error = None
    ctx = {**ctx, "retried_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "retry_count": int(ctx.get("retry_count") or 0) + 1}
    record.context = ctx
    store.save(record)

    # 情形 A：已完成但有模块生成失败 → 把现有用例按模块装入检查点，只重新生成失败模块并合并
    if info["mode"] == "fill":
        from app.templates import TestCase

        by_module: dict[str, list[dict]] = {}
        for c in (record.result or {}).get("cases") or []:
            by_module.setdefault(str(c.get("module", "")), []).append(c)
        modules = {}
        for name, cases in by_module.items():
            if name in info["failed_modules"]:
                continue
            modules[name] = GenerationResult(cases=[TestCase.model_validate(c) for c in cases], passed=True,
                                             review_rounds=0).model_dump()
        record.checkpoint = {"modules": modules, "updated_at": ctx["retried_at"]}
        store.save(record)
        points = confirmable_points((record.analysis or {}).get("test_points", [])) if record.analysis else []
        points = points or (record.result or {}).get("test_points") or []
        if not points:
            raise HTTPException(status_code=409, detail="任务没有可用的测试点，无法补全")
        async def _fill() -> None:
            store.set_progress(task_id, status="running", progress="generating_reviewing")
            await _generate_confirmed(request, task_id, points, resume=True)

        _submit_or_fail(store, task_id, _fill, request, record)
        logger.info("任务 {} 补全失败模块：{}（保留 {} 个模块）", task_id, info["failed_modules"], len(modules))
        return {"task_id": task_id, "status": "queued", "mode": "fill", "failed_modules": info["failed_modules"],
                "poll_url": f"/api/v1/tasks/{task_id}"}

    # 情形 B：确认测试点之后失败（含服务重启打断）→ 直接从已确认的测试点续生成，不重新拆解；
    # 拆解确认模式的任务只要已有拆解结果就走这里，避免重新拆解覆盖人工审核记录
    if (ctx.get("resume_stage") == "confirmed" or ctx.get("confirm_points")) and (record.analysis or {}).get("test_points"):
        points = confirmable_points(record.analysis["test_points"], ctx.get("confirm_terminal") or None)   # 按端确认的只续跑该端
        if not points:
            raise HTTPException(status_code=409, detail="没有已通过的测试点，无法继续")
        async def _resume() -> None:
            store.set_progress(task_id, status="running", progress="generating_reviewing")
            await _generate_confirmed(request, task_id, points, resume=True)

        _submit_or_fail(store, task_id, _resume, request, record)
        logger.info("任务 {} 从已确认测试点续跑（已完成模块 {}）", task_id, info["kept_modules"])
        return {"task_id": task_id, "status": "queued", "mode": "resume", "kept_modules": info["kept_modules"],
                "poll_url": f"/api/v1/tasks/{task_id}"}

    # 情形 C：直接生成流程失败 → 复用检查点（已拆解 / 已生成模块）重新启动
    extra = {k: ctx[k] for k in ("requirement_id", "requirement_title", "requirement_ids", "requirement_titles",
                                 "deleted_requirement_ids", "requirement_deleted", "module_id", "version_id",
                                 "retried_at", "retry_count", "density") if k in ctx}
    resp = await _launch_task(
        request, task_id, task_dir, record.sources or ["text"], ctx["requirement"], template,
        ctx.get("model"), ctx.get("reviewer_model"), ctx.get("knowledge_space"), ctx.get("project"),
        bool(ctx.get("confirm_points")), True, extra_context=extra, resume=True,
    )
    logger.info("任务 {} 第 {} 次继续（模式 {}，已完成模块 {}）", task_id, ctx["retry_count"], info["mode"], info["kept_modules"])
    return {**resp, "mode": info["mode"], "kept_modules": info["kept_modules"], "kept_chunks": info.get("kept_chunks", 0)}


# ---- 我的工作台 / 全局搜索 / 覆盖追溯视图（18 章 / 21 章）----


@router.get("/api/v1/workbench")
async def workbench(request: Request) -> dict:
    """我的工作台：我的项目、待评审、待修改、待执行、待确认需求、我的 AI 任务、最近操作。"""
    from app.audit import recent_by_user
    from app.tasks.points import iter_point_dicts as iter_points

    me = _operator(request)
    pstore = request.app.state.projects
    visible = _visible_projects(request)
    my_role = _current_user(request)["role"]
    projects = [{"project": p["name"], "role": my_role, "role_label": _role_label(request, my_role), "status": p["status"]}
                for p in pstore.list() if visible is None or p["name"] in visible]
    can_review = {p["project"] for p in projects} if (_has_perm(request, "case.review") or _has_perm(request, "point.review")) else set()

    pending_review, to_fix, my_ai = [], [], []
    for r in request.app.state.tasks.list(limit=100000, projects=visible):
        ctx = r.context or {}
        proj = ctx.get("project")
        pts = list(iter_points((r.analysis or {}).get("test_points", [])))
        cases = (r.result or {}).get("cases", [])
        pt_pending = sum(1 for _, p in pts if p.get("status", "pending") == "pending")
        pt_rejected = sum(1 for _, p in pts if p.get("status") == "rejected")
        case_states = [(r.case_reviews.get(str(c.get("uid") or "")) or {}).get("status", "pending") for c in cases]
        c_pending, c_rejected = case_states.count("pending"), case_states.count("rejected")
        base = {"task_id": r.task_id, "project": proj, "requirement_title": ctx.get("requirement_title"),
                "sources": r.sources, "status": r.status, "created_by": r.created_by, "created_at": r.created_at}
        if proj in can_review or (proj is None and _is_admin(request)):
            if r.status == "awaiting_confirmation" and pt_pending:
                pending_review.append({**base, "kind": "point", "count": pt_pending})
            elif r.status == "completed" and c_pending:
                pending_review.append({**base, "kind": "case", "count": c_pending})
        if (pt_rejected or c_rejected) and (r.created_by == me or _can(request, proj, "case.edit")):
            to_fix.append({**base, "points": pt_rejected, "cases": c_rejected, "has_proposal": bool(r.pending_fix)})
        if r.created_by == me:
            my_ai.append({**base, "error": r.error, "progress": r.progress, "case_count": len(cases)})
    pending_review.sort(key=lambda x: x["created_at"], reverse=True)
    to_fix.sort(key=lambda x: x["created_at"], reverse=True)
    my_ai.sort(key=lambda x: x["created_at"], reverse=True)

    mine = await my_plan_items(request)
    reqs = [
        {"req_id": q["req_id"], "title": q["title"], "project": q["project"],
         "open_questions": len(request.app.state.requirements.open_questions(q)), "updated_at": q["updated_at"]}
        for q in request.app.state.requirements.list()
        if q["status"] == "pending_confirm" and _record_visible(request, q["project"])
        and can(request, q["project"], "requirement.edit")
    ]
    return {
        "projects": projects,
        "pending_review": {"count": len(pending_review), "items": pending_review[:8]},
        "to_fix": {"count": len(to_fix), "items": to_fix[:8]},
        "to_execute": {"count": mine["pending"], "items": mine["items"][:8]},
        "pending_requirements": {"count": len(reqs), "items": reqs[:8]},
        "my_ai_tasks": {"running": sum(1 for t in my_ai if t["status"] in ("queued", "running")),
                        "failed": sum(1 for t in my_ai if t["status"] == "failed"),
                        "awaiting": sum(1 for t in my_ai if t["status"] == "awaiting_confirmation"),
                        "items": my_ai[:8]},
        "recent_ops": recent_by_user(me, 10),
    }


def can(request: Request, project: str | None, action: str) -> bool:
    return _can(request, project, action)


@router.get("/api/v1/search")
async def global_search(request: Request, q: str, limit: int = 8) -> dict:
    """全局搜索（18 章）：需求 / 任务 / 测试点 / 用例 / 计划 / 知识文档，按成员关系过滤。"""
    from app.reports import project_cases
    from app.tasks.points import iter_point_dicts as iter_points

    kw = q.strip().lower()
    if not kw:
        return {"q": q, "groups": []}
    lim = max(1, min(limit, 30))
    tstore = request.app.state.tasks
    records = tstore.list(limit=100000, projects=_visible_projects(request))

    def hit(text: str) -> bool:
        return kw in (text or "").lower()

    reqs = [{"req_id": r["req_id"], "title": r["title"], "project": r["project"], "status": r["status"]}
            for r in request.app.state.requirements.list()
            if _record_visible(request, r["project"]) and (hit(r["title"]) or hit(r["raw_text"]) or hit(r.get("description", "")))]
    tasks = [{"task_id": r.task_id, "project": (r.context or {}).get("project"), "status": r.status,
              "sources": r.sources, "requirement_title": (r.context or {}).get("requirement_title")}
             for r in records
             if hit(r.task_id) or any(hit(x) for x in r.sources) or hit((r.context or {}).get("requirement_title", ""))]
    points = []
    for r in records:
        for module, p in iter_points((r.analysis or {}).get("test_points", [])):
            if hit(p.get("point", "")) or hit(p.get("tp_id", "")):
                points.append({"task_id": r.task_id, "project": (r.context or {}).get("project"), "tp_id": p.get("tp_id"),
                               "point": p.get("point"), "module": module.get("module", "") if isinstance(module, dict) else str(module),
                               "status": p.get("status")})
                if len(points) >= lim:
                    break
        if len(points) >= lim:
            break
    cases = [{"task_id": c["task_id"], "project": c["project"], "case_id": c["case_id"], "title": c["title"],
              "module": c["module"], "review": c["review"]}
             for c in project_cases(records, None)
             if hit(c["case_id"]) or hit(c["title"]) or hit(c["keywords"])][:lim]
    plans = [{"plan_id": p["plan_id"], "name": p["name"], "project": p["project"], "status": p["status"]}
             for p in request.app.state.plans.list()
             if _record_visible(request, p.get("project")) and (hit(p["name"]) or hit(p["plan_id"]))]
    docs = []
    if getattr(request.app.state, "knowledge", None) is not None:
        docs = [{"doc_id": d.doc_id, "source": d.source, "space": d.space, "level": d.level}
                for d in request.app.state.knowledge.store.list_docs()
                if _knowledge_visible(request, d) and hit(d.source)]
    groups = [
        {"kind": "requirement", "label": "需求", "items": reqs[:lim], "total": len(reqs)},
        {"kind": "task", "label": "任务", "items": tasks[:lim], "total": len(tasks)},
        {"kind": "point", "label": "测试点", "items": points, "total": len(points)},
        {"kind": "case", "label": "用例", "items": cases, "total": len(cases)},
        {"kind": "plan", "label": "测试计划", "items": plans[:lim], "total": len(plans)},
        {"kind": "knowledge", "label": "知识文档", "items": docs[:lim], "total": len(docs)},
    ]
    return {"q": q, "groups": [g for g in groups if g["items"]]}


@router.get("/api/v1/projects/{name}/coverage")
async def project_coverage(request: Request, name: str) -> dict:
    """覆盖追溯视图（21.1）：项目内每条需求的 测试点 → 用例 → 计划 → 执行 覆盖情况，及未挂需求的任务。"""
    _require_project(request, name, "project.view")
    rstore = request.app.state.requirements
    rows = []
    linked: set[str] = set()
    for req in rstore.list(name):
        t = _req_trace(request, req)
        linked.update(req["tasks"])
        rows.append({"req_id": req["req_id"], "title": req["title"], "status": req["status"],
                     "module_id": req.get("module_id"), "version_id": req.get("version_id"),
                     "tasks": len(req["tasks"]), **t["totals"], "coverage": t["coverage"]})
    unlinked = [{"task_id": r.task_id, "sources": r.sources, "status": r.status, "created_at": r.created_at}
                for r in request.app.state.tasks.list(limit=100000, project=name)
                if r.task_id not in linked]
    summary = {
        "requirements": len(rows),
        "with_points": sum(1 for r in rows if r["coverage"]["has_points"]),
        "with_cases": sum(1 for r in rows if r["coverage"]["has_cases"]),
        "in_plan": sum(1 for r in rows if r["coverage"]["in_plan"]),
        "executed": sum(1 for r in rows if r["coverage"]["executed"]),
    }
    return {"project": name, "summary": summary, "requirements": rows, "unlinked_tasks": unlinked}


# ---- 操作日志与安全日志（17 章）----


@router.get("/api/v1/audit")
async def audit_list(
    request: Request, project: str = "", kind: str = "", user: str = "", keyword: str = "",
    days: int = 30, security: bool | None = None, failed_only: bool = False, page: int = 1, page_size: int = 50,
) -> dict:
    """操作日志：系统管理员看全部（含安全日志）；项目成员看所属项目业务日志与自己的操作。"""
    from app.audit import KINDS, list_logs

    if project:
        _require_project(request, project, "log.view")
    if security and not _has_perm(request, "sys.audit"):
        raise HTTPException(status_code=403, detail="安全日志需要「查看全部操作日志与安全日志」权限")
    since = None
    if days > 0:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    line = ((request.app.state.projects.get(project) or {}).get("business_line") or None) if project else None
    data = list_logs(project=project or None, line=line, kind=kind or None, user=user or None, keyword=keyword or None,
                     since=since, security=security,
                     visible=None if _has_perm(request, "sys.audit") else (_visible_projects(request) or set()), me=_operator(request),
                     failed_only=failed_only, page=max(1, page), page_size=min(200, max(1, page_size)))
    data["kinds"] = KINDS
    return data


# ---- AI 中心（15 章）：AI 任务中心 / 调用日志 / Prompt 管理 ----


def _task_kind(record: TaskRecord) -> str:
    ctx = record.context or {}
    if ctx.get("requirement_id"):
        base = "需求测试设计"
    else:
        base = "用例生成"
    if record.status == "awaiting_confirmation" or ctx.get("confirm_points"):
        return base + "（拆解确认）"
    return base


def _task_partial(record: TaskRecord) -> list[str]:
    """部分成功明示：生成通过但评审未收敛 / 有未解决问题 / 分片失败 / 模型降级。"""
    notes = []
    r = record.result or {}
    if record.status == "completed":
        if r.get("passed") is False:
            notes.append("评审未收敛（超轮次强制出稿）")
        if r.get("unresolved"):
            notes.append(f"{len(r['unresolved'])} 个评审问题未解决")
        if r.get("failed_modules"):
            notes.append(f"{len(r['failed_modules'])} 个模块生成失败（可继续完成补全）")
        elif any("失败" in str(t.get("action", "")) or t.get("error") for t in r.get("trace", [])):
            notes.append("部分分片失败")
    return notes


@router.get("/api/v1/ai/tasks")
async def ai_tasks(request: Request, status: str = "", project: str = "", mine: bool = False, limit: int = 200) -> dict:
    """AI 任务中心：全部生成/设计任务，附类型、失败原因、部分成功提示、Prompt 版本与可重试标记。"""
    me = _operator(request)
    out = []
    for r in request.app.state.tasks.list(limit=100000, project=project or None,
                                          projects=None if project else _visible_projects(request)):
        ctx = r.context or {}
        if status and r.status != status:
            continue
        if mine and r.created_by != me:
            continue
        out.append({
            "task_id": r.task_id, "kind": _task_kind(r), "status": r.status, "progress": r.progress,
            "project": ctx.get("project"), "requirement_id": ctx.get("requirement_id"),
            "requirement_title": ctx.get("requirement_title"), "model": ctx.get("model"),
            "created_by": r.created_by, "created_at": r.created_at, "sources": r.sources,
            "error": r.error, "error_kind": _error_kind(r.error), "partial": _task_partial(r), "prompt_versions": r.prompt_versions,
            "retry_count": int(ctx.get("retry_count") or 0), "retryable": _resume_info(r)["resumable"],
            "resume": _resume_info(r),
            "case_count": len((r.result or {}).get("cases", [])),
        })
        if len(out) >= limit:
            break
    counts = {}
    for t in out:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    return {"tasks": out, "counts": counts}


@router.get("/api/v1/ai/calls")
async def ai_calls_list(
    request: Request, project: str = "", task_id: str = "", requirement_id: str = "", purpose: str = "",
    model: str = "", status: str = "", by: str = "", keyword: str = "", days: int = 0, page: int = 1, page_size: int = 50,
) -> dict:
    from app.llm.calllog import list_calls

    if project:
        _require_project(request, project, "log.view")
    since = None
    if days > 0:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return list_calls(project=project or None, task_id=task_id or None, requirement_id=requirement_id or None,
                      purpose=purpose or None, model=model or None, status=status or None, by=by or None,
                      keyword=keyword.strip() or None, since=since, visible=_visible_projects(request),
                      page=max(1, page), page_size=min(200, max(1, page_size)))


@router.get("/api/v1/ai/calls/{call_id}")
async def ai_call_detail(request: Request, call_id: int) -> dict:
    from app.llm.calllog import get_call

    row = get_call(call_id)
    if row is None:
        raise HTTPException(status_code=404, detail="调用记录不存在")
    if row.get("project"):
        if not _record_visible(request, row["project"]):
            raise HTTPException(status_code=403, detail="无权查看该项目的调用记录")
    elif not _is_admin(request) and row.get("by") != _operator(request):
        raise HTTPException(status_code=403, detail="该调用记录未归属项目，仅发起人或管理员可查看")
    return row


@router.get("/api/v1/ai/stats")
async def ai_stats(request: Request, days: int = 30, project: str = "") -> dict:
    from app.llm.calllog import stats

    if project:
        _require_project(request, project, "log.view")
    since = None
    if days > 0:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    data = stats(since=since, visible=_visible_projects(request), project=project or None)
    # 费用折算：按模型配置的单价（美元 / 百万 token）；未配单价的模型费用记 0 并标注
    registry = request.app.state.registry
    def _price(name: str):
        try:
            return registry.get(name)
        except Exception:
            return None
    total_cost = 0.0
    for row in data["by_model"]:
        cfg = _price(row["model"])
        priced = cfg is not None and (cfg.input_price or cfg.output_price)
        row["cost_usd"] = cfg.cost_usd(row["prompt_tokens"], row["completion_tokens"]) if priced else 0.0
        row["priced"] = bool(priced)
        total_cost += row["cost_usd"]
    data["cost_usd"] = round(total_cost, 2)
    data["unpriced_models"] = [r["model"] for r in data["by_model"] if not r["priced"] and r["tokens"]]
    if _is_admin(request):
        from app.llm.calllog import month_usage
        now = datetime.now(timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        spent = 0.0
        for u in month_usage(month_start):
            cfg = _price(u["model"])
            if cfg is not None:
                spent += cfg.cost_usd(u["prompt_tokens"], u["completion_tokens"])
        budget = registry.monthly_budget_usd
        data["budget"] = {"month": now.strftime("%Y-%m"), "monthly_budget_usd": budget, "spent_usd": round(spent, 2),
                          "remaining_usd": round(budget - spent, 2) if budget else None,
                          "used_ratio": round(spent / budget, 3) if budget else None}
    return data


@router.get("/api/v1/ai/prompts")
async def list_prompts(request: Request, kind: str = "", state: str = "", keyword: str = "",
                       page: int = 1, page_size: int = 0) -> dict:
    """Prompt 列表：kind=system/user/block，state=builtin/customized/draft；page_size=0 不分页。"""
    store = request.app.state.prompts
    if kind and kind not in ("system", "user", "block", "shared"):
        raise HTTPException(status_code=400, detail="kind 仅支持 system / user / block / shared")
    if state and state not in store.STATES:
        raise HTTPException(status_code=400, detail=f"state 仅支持 {' / '.join(store.STATES)}")
    return store.query(kind=kind, state=state, keyword=keyword, page=max(1, page), page_size=min(200, max(0, page_size)))


@router.get("/api/v1/ai/prompts/{key}")
async def get_prompt(request: Request, key: str) -> dict:
    from app.prompts import PromptError

    try:
        item = request.app.state.prompts.get(key)
    except PromptError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # expanded：正文里的「【共享:名称】」标记展开后的全文——模型实际收到的就是它；共享片段本身与没有标记的 Prompt 二者相同
    return {**item, "expanded": request.app.state.prompts.expanded(key)}


class PromptVersionBody(BaseModel):
    content: str
    note: str = ""
    activate: bool = False


@router.post("/api/v1/ai/prompts/{key}/versions")
async def create_prompt_version(request: Request, key: str, body: PromptVersionBody) -> dict:
    """新建 Prompt 版本（管理员）：默认草稿，activate=true 立即生效；占位符与默认版本一致方可保存。"""
    from app.prompts import PromptError

    user = _require_perm(request, "sys.prompts")
    try:
        version = request.app.state.prompts.create_version(key, body.content, note=body.note,
                                                           by=user["username"], activate=body.activate)
    except PromptError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info("Prompt {} 新建版本 v{}（{}，激活={}）", key, version["version_no"], user["username"], body.activate)
    return request.app.state.prompts.get(key)


@router.post("/api/v1/ai/prompts/{key}/versions/{version_no}/activate")
async def activate_prompt_version(request: Request, key: str, version_no: int) -> dict:
    """激活/回滚到指定版本（管理员）。"""
    from app.prompts import PromptError

    user = _require_perm(request, "sys.prompts")
    try:
        item = request.app.state.prompts.activate(key, version_no, by=user["username"])
    except PromptError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info("Prompt {} 激活 v{}（{}）", key, version_no, user["username"])
    return item


@router.post("/api/v1/ai/prompts/{key}/versions/{version_no}/archive")
async def archive_prompt_version(request: Request, key: str, version_no: int) -> dict:
    from app.prompts import PromptError

    _require_perm(request, "sys.prompts")
    try:
        return request.app.state.prompts.archive(key, version_no)
    except PromptError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/v1/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> dict:
    from app.tasks.blind_spots import blind_spot_entities
    from app.tasks.points import dup_pair_entities

    from app.terminals import case_terminals, fill_point_terminals, point_terminal_stats, task_terminal_keys, terminal_options

    record = _task(request, task_id, "case.view")
    if _fill_terminals(request, record):   # 旧任务 / 新增的点按模块补端（幂等）
        request.app.state.tasks.save(record)
    pending = _points_pending_generation(record) if record.status == "completed" else []
    case_terms = case_terminals(record, _link_terminals(request, record))
    return {**record.model_dump(exclude={"checkpoint", "quality_cache"}), "editing": _active_editing(request.app, task_id),
            "error_kind": _error_kind(record.error), "resume": _resume_info(record),
            "progress_detail": _progress_detail(request.app.state.tasks, record),
            "blind_spots": blind_spot_entities(record), "dup_pairs": dup_pair_entities(record),
            "case_dup_pairs": dup_pair_entities(record, "cases"),
            "points_pending_generation": [p["tp_id"] for tp in pending for p in tp["points"]],
            # 端清单 + 这个任务里文档自有的端 + 用例跟随模块归属得到的项目里的端
            "terminals": terminal_options([*task_terminal_keys(record.analysis), *case_terms.values()]),
            "point_terminals": point_terminal_stats((record.analysis or {}).get("test_points") or [], _generated_tp_ids(record)),
            "case_terminals": case_terms,
            "module_links": _task_module_links(request, record)}


def _case_review_counts(record: TaskRecord) -> dict:
    approved = rejected = 0
    reviews = record.case_reviews
    for c in (record.result or {}).get("cases", []):
        st = (reviews.get(str(c.get("uid") or "")) or {}).get("status")
        if st == "approved":
            approved += 1
        elif st == "rejected":
            rejected += 1
    return {"case_approved": approved, "case_rejected": rejected}


_TASK_SCOPE_CACHE: dict[str, tuple] = {}


def _task_scope(request: Request, record: TaskRecord, trees: dict) -> dict:
    """任务落在项目模块树的哪些模块、哪些端上（任务列表按左侧模块树筛选与计数用）：
    module_ids 测试点 / 用例归属的项目模块，unlinked 是否有没归属的，terminals 测试点与用例的端。trees 为按项目缓存的模块清单。"""
    from app.module_links import link_terminals
    from app.terminals import case_terminals, point_terminal

    project = (record.context or {}).get("project") or ""
    if project not in trees:
        from app.module_links import project_nodes

        trees[project] = project_nodes(request.app.state.modules, project)
    tree = trees[project]
    # 按「任务版本号 + 模块树」缓存：任务列表每次打开 / 自动刷新都要给所有任务算一遍，用例多了单进程要占住近一秒
    key = (request.app.state.tasks.rev_of(record.task_id), project, tree["sig"])
    hit = _TASK_SCOPE_CACHE.get(record.task_id)
    if hit is not None and hit[0] == key:
        return hit[1]
    links = _task_module_links(request, record, trees)
    terms = set(case_terminals(record, link_terminals(links, tree)).values())
    for entry in (record.analysis or {}).get("test_points") or []:
        terms.update(point_terminal(p) for p in entry.get("points") or [] if isinstance(p, dict))
    out = {"module_ids": sorted({v["module_id"] for v in links.values() if v["module_id"]}),
           "unlinked": any(not v["module_id"] for v in links.values()), "terminals": sorted(terms)}
    _TASK_SCOPE_CACHE[record.task_id] = (key, out)
    return out


def _link_terminals(request: Request, record: TaskRecord) -> dict[str, str]:
    """{文档模块名: 归属的项目模块所在的端}（见 app/module_links.py）。"""
    from app.module_links import link_terminals, project_nodes, task_links

    tree = project_nodes(request.app.state.modules, (record.context or {}).get("project") or "")
    return link_terminals(task_links(record, tree), tree)


def _fill_terminals(request: Request, record: TaskRecord) -> bool:
    """给测试点补端（幂等）：没有端的按模块名 / 整理稿章节，仍是「其他」的按归属的项目模块所在的端。有改动返回 True（调用方保存）。"""
    from app.terminals import fill_link_terminals, fill_point_terminals

    n = fill_point_terminals(record.analysis)
    n += fill_link_terminals(record.analysis, _link_terminals(request, record))
    return bool(n)


@router.get("/api/v1/tasks/{task_id}/cases/{uid}")
async def get_task_case(request: Request, task_id: str, uid: str) -> dict:
    """任务里的一条用例（完整内容 + 审核状态）。用例库抽屉修改用例时取它，不必为一条用例拉整份任务详情。"""
    record = _task(request, task_id, "case.view")
    case = next((c for c in (record.result or {}).get("cases") or [] if str(c.get("uid") or "") == uid), None)
    if case is None:
        raise HTTPException(status_code=404, detail=f"用例不存在: {uid}")
    return {"case": case, "review": record.case_reviews.get(uid) or {}}


def _task_module_links(request: Request, record: TaskRecord, trees: dict | None = None) -> dict[str, dict]:
    """任务里每个文档模块归到项目模块树的哪个节点（见 app/module_links.py）；trees 为按项目缓存的模块清单。"""
    from app.module_links import project_nodes, task_links

    project = (record.context or {}).get("project") or ""
    trees = trees if trees is not None else {}
    if project not in trees:
        trees[project] = project_nodes(request.app.state.modules, project)
    return task_links(record, trees[project])


class ModuleLinkBody(BaseModel):
    module: str                      # 文档模块名（测试点分组 / 用例上的模块）
    module_id: str | None = None     # 归到的项目模块 id；空串 = 不归属任何模块；null = 恢复自动对应


@router.post("/api/v1/tasks/{task_id}/module-links")
async def set_task_module_link(request: Request, task_id: str, body: ModuleLinkBody) -> dict:
    """人工指定文档模块归属的项目模块。只改归属，测试点 / 用例上的模块名、版本与审核状态都不变。"""
    from app.module_links import set_link, task_module_names

    record = _task(request, task_id, "point.edit" if _has_perm(request, "point.edit") else "case.edit")   # 能改测试点或用例的都能调
    name = body.module.strip()
    if name not in task_module_names(record):
        raise HTTPException(status_code=404, detail=f"任务里没有这个模块: {name}")
    mstore = request.app.state.modules
    target = ""
    if body.module_id:
        node = mstore.get(body.module_id)
        if node is None or node.get("deleted_at") or node["project"] != (record.context or {}).get("project"):
            raise HTTPException(status_code=400, detail="归属的模块不在本项目的模块树里")
        if node.get("kind") == "terminal":
            raise HTTPException(status_code=400, detail="不能直接归到端上，请选端下面的模块")
        target = mstore.path(body.module_id)
    set_link(record, name, body.module_id)
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"{name} → {target or ('恢复自动对应' if body.module_id is None else '不归属')}"
    return {"task_id": task_id, "module_links": _task_module_links(request, record)}


class ModuleLinkBatchBody(BaseModel):
    links: dict[str, str | None] = {}   # 文档模块名 → 项目模块 id；空串 = 不归属；null = 恢复自动对应
    create: list[str] = []              # 这些文档模块按名称（去掉章节序号）在 create_under 下新建项目模块并归过去；已有同名的直接用
    create_under: str = ""              # 新建在哪个端 / 模块下面


@router.post("/api/v1/tasks/{task_id}/module-links/batch")
async def set_task_module_links(request: Request, task_id: str, body: ModuleLinkBatchBody) -> dict:
    """一次指定多个文档模块的归属（导入的用例常带十几个模块名）。先全部校验，有一个不合法就都不改。"""
    from app.module_links import _NUMBERING_RE, set_link, task_module_names
    from app.projects import ProjectError

    record = _task(request, task_id, "point.edit" if _has_perm(request, "point.edit") else "case.edit")
    project = (record.context or {}).get("project") or ""
    names = task_module_names(record)
    mstore = request.app.state.modules
    links = {str(k).strip(): v for k, v in body.links.items()}
    create = list(dict.fromkeys(str(x).strip() for x in body.create))
    missing = [n for n in [*links, *create] if n not in names]
    if missing:
        raise HTTPException(status_code=404, detail=f"任务里没有这些模块: {'、'.join(missing[:5])}")
    if not links and not create:
        raise HTTPException(status_code=400, detail="没有要调整的模块")
    for mid in {v for v in links.values() if v}:
        node = mstore.get(mid)
        if node is None or node.get("deleted_at") or node["project"] != project:
            raise HTTPException(status_code=400, detail="归属的模块不在本项目的模块树里")
        if node.get("kind") == "terminal":
            raise HTTPException(status_code=400, detail="不能直接归到端上，请选端下面的模块")
    created: list[str] = []
    if create:
        _require_project(request, project, "version.manage")   # 新建模块要有维护模块树的权限
        parent = mstore.get(body.create_under) if body.create_under else None
        if parent is None or parent.get("deleted_at") or parent["project"] != project:
            raise HTTPException(status_code=400, detail="请选择新建在哪个端或模块下面")
        children = {m["name"]: m["module_id"] for m in mstore.list(project) if m.get("parent_id") == parent["module_id"]}
        for name in create:
            bare = (_NUMBERING_RE.sub(r"\1", name).strip() or name).replace("/", "-")[:60].strip()
            if bare not in children:
                try:
                    children[bare] = mstore.create(project, bare, parent_id=parent["module_id"], created_by=_operator(request))["module_id"]
                except ProjectError as e:
                    raise HTTPException(status_code=400, detail=f"新建模块「{bare}」失败：{e}")
                created.append(bare)
            links[name] = children[bare]
    for name, mid in links.items():
        set_link(record, name, mid)
    request.app.state.tasks.save(record)
    request.state.audit_detail = f"批量调整 {len(links)} 个模块的归属" + (f"，新建模块 {len(created)} 个" if created else "")
    return {"task_id": task_id, "changed": len(links), "created": created, "module_links": _task_module_links(request, record)}


# ---- 编辑占用提示（完整需求 11 章）：内存瞬态状态，重启即清（占用本就随会话失效）----

_EDITING_TTL_SECONDS = 300


def _editing_registry(app) -> dict:
    if not hasattr(app.state, "editing"):
        app.state.editing = {}
    return app.state.editing


def _active_editing(app, task_id: str) -> list[dict]:
    registry = _editing_registry(app)
    cutoff = datetime.now(timezone.utc).timestamp() - _EDITING_TTL_SECONDS
    stale = [k for k, v in registry.items() if v["ts"] < cutoff]
    for k in stale:
        registry.pop(k, None)
    return [
        {"kind": k[1], "entity_id": k[2], "by": v["by"], "at": v["at"]}
        for k, v in registry.items() if k[0] == task_id
    ]


class EditingBody(BaseModel):
    kind: str        # point / case
    entity_id: str   # point: tp_id；case: uid
    action: str      # start / stop / force_release


@router.post("/api/v1/tasks/{task_id}/editing")
async def task_editing(request: Request, task_id: str, body: EditingBody) -> dict:
    """「某某正在编辑」占用提示（需求 11）：start 登记 / stop 释放 / force_release 管理员解除。

    占用只用于提示与协作提醒，不阻塞保存——并发覆盖由乐观锁版本号拦截，解除占用不绕过版本冲突。
    """
    _task(request, task_id, "case.edit")
    if body.kind not in ("point", "case"):
        raise HTTPException(status_code=400, detail="kind 须为 point 或 case")
    registry = _editing_registry(request.app)
    key = (task_id, body.kind, str(body.entity_id))
    operator = _operator(request)
    now = datetime.now(timezone.utc)
    holder = registry.get(key)
    if body.action == "start":
        if holder is None or holder["by"] == operator:
            registry[key] = {"by": operator, "at": now.isoformat(timespec="seconds"), "ts": now.timestamp()}
            holder = None
        # 他人占用中：不抢占，返回占用者供前端提示
    elif body.action == "stop":
        if holder and holder["by"] == operator:
            registry.pop(key, None)
        holder = None
    elif body.action == "force_release":
        user = getattr(request.state, "user", None)
        if user is not None and user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="仅管理员可强制解除编辑占用")
        registry.pop(key, None)
        holder = None
    else:
        raise HTTPException(status_code=400, detail="action 须为 start/stop/force_release")
    return {"task_id": task_id, "kind": body.kind, "entity_id": body.entity_id,
            "holder": ({"by": holder["by"], "at": holder["at"]} if holder else None),
            "editing": _active_editing(request.app, task_id)}


_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv",
    "xmind": "application/vnd.xmind.workbook",
}


@router.get("/api/v1/tasks/{task_id}/points/export")
async def export_points(request: Request, task_id: str, scope: str = "all", fmt: str = "xlsx", terminal: str = "") -> FileResponse:
    """测试点导出：fmt=xlsx（编号、模块、端、测试点、维度、来源、状态、审核意见、是否已生成用例与覆盖用例编号、延伸依据）
    或 fmt=xmind（思维导图，与页面脑图同结构：需求 → 模块 → 测试点 → 来源 / 依据 / 意见）；scope=approved 只导已通过的；
    terminal=h5 / game_admin / merchant_admin / e2e / 文档自有的端名称 … 只导该端的测试点（文件名带端名）。"""
    import asyncio

    from app.terminals import fill_point_terminals, filter_modules, label_of, task_terminal

    if fmt not in ("xlsx", "xmind"):
        raise HTTPException(status_code=400, detail="fmt 仅支持 xlsx / xmind")
    terminal = (terminal or "").strip()

    record = _task(request, task_id, "case.export")
    if _fill_terminals(request, record):
        request.app.state.tasks.save(record)
    if terminal and not task_terminal(record.analysis, terminal):   # 端清单里的端，或这个任务里文档自有的端
        raise HTTPException(status_code=400, detail=f"未知的端：{terminal}")
    modules = (record.analysis or {}).get("test_points") or []
    if not modules:
        raise HTTPException(status_code=404, detail="任务没有测试点拆解结果")
    modules = filter_modules(modules, terminal or None)
    if not modules:
        raise HTTPException(status_code=404, detail=f"「{label_of(terminal)}」没有测试点")
    links: dict[str, list[str]] = {}
    for c in (record.result or {}).get("cases") or []:
        for tp in c.get("point_ids") or []:
            links.setdefault(str(tp), []).append(str(c.get("case_id") or ""))
    generated = set((record.context or {}).get("generated_tp_ids") or [])
    task_dir = request.app.state.tasks.output_dir / task_id
    name = ("正式测试点" if scope == "approved" else "测试点") + (f"-{label_of(terminal)}" if terminal else "") + f".{fmt}"
    if fmt == "xmind":
        sources = record.sources or []
        root_title = (record.context or {}).get("requirement_title") or (Path(sources[0]).stem if sources and sources[0] != "text" else "测试点")
        if terminal:
            root_title = f"{root_title} · {label_of(terminal)}"
        path = await asyncio.to_thread(export_points_xmind, modules, task_dir / name, root_title, scope == "approved", links)
    else:
        path = await asyncio.to_thread(export_points_excel, modules, task_dir / name, links, generated, scope == "approved")
    return FileResponse(path, media_type=_MEDIA_TYPES.get(fmt), filename=name)


def _cases_fingerprint(record: TaskRecord) -> str:
    """当前用例内容的指纹（含审核状态与模板）：导出文件与之不一致就重新生成，兜底所有改动路径。"""
    import hashlib
    import json as _json

    payload = {"cases": (record.result or {}).get("cases") or [], "reviews": record.case_reviews,
               "template": (record.context or {}).get("template_id")}
    return hashlib.sha1(_json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


@router.get("/api/v1/tasks/{task_id}/files/{fmt}")
async def download_file(request: Request, task_id: str, fmt: str, scope: str = "all", layout: str = "", terminal: str = "") -> FileResponse:
    """下载导出文件：用例内容（含删除 / 修改 / 审核状态）与上次导出不一致时先重新导出，保证文件与页面一致。

    scope=approved 只导出审核通过的正式用例（即时生成，不缓存）；
    layout=compact 仅对 xmind 生效：脑图只到用例一层，步骤与预期放备注（节点数 = 用例数）；
    terminal=h5 / game_admin / merchant_admin / e2e … 只导该端的用例（按来源测试点归端；即时生成，文件名带端名）。
    """
    from app.terminals import label_of, task_terminal

    record = _task(request, task_id, "case.export")
    if fmt not in _MEDIA_TYPES:
        raise HTTPException(status_code=404, detail=f"不支持的导出格式: {fmt}")
    terminal = (terminal or "").strip()
    # 端清单里的端、这个任务里文档自有的端，或用例跟随模块归属得到的项目里的端
    if terminal and not task_terminal(record.analysis, terminal) and terminal not in _link_terminals(request, record).values():
        raise HTTPException(status_code=400, detail=f"未知的端：{terminal}")
    if scope == "approved" or terminal or (fmt == "xmind" and layout == "compact"):
        path = await _export_task_files(request, record, approved_only=(scope == "approved"), fmt=fmt,
                                        compact=(layout == "compact"), terminal=terminal or None)
        if path is None:
            raise HTTPException(status_code=404, detail=(f"「{label_of(terminal)}」没有{'审核通过的正式' if scope == 'approved' else ''}用例可导出"
                                                        if terminal else "没有审核通过的正式用例可导出"))
        return FileResponse(path, media_type=_MEDIA_TYPES.get(fmt), filename=Path(path).name)
    path = record.files.get(fmt)
    if path is None and not (record.result or {}).get("cases"):
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 无 {fmt} 产物")
    if record.files_dirty or path is None or not Path(path).exists() or record.files_hash != _cases_fingerprint(record):
        await _export_task_files(request, record)
        path = record.files.get(fmt)
    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 无 {fmt} 产物")
    return FileResponse(path, media_type=_MEDIA_TYPES.get(fmt), filename=Path(path).name)


async def _export_task_files(request: Request, record: TaskRecord, approved_only: bool = False,
                             fmt: str | None = None, compact: bool = False, terminal: str | None = None) -> Path | None:
    """按需导出三种格式（线程池执行，不阻塞事件循环），完成后记录内容指纹并清除 dirty 标记。

    approved_only=True 只导出正式用例到独立文件（不缓存、不影响全量产物），返回该文件路径；terminal 给了只导该端的用例（同样独立文件）。
    """
    import asyncio

    from app.agents import GenerationResult
    from app.terminals import case_terminals, label_of

    result = GenerationResult.model_validate(record.result)
    template = request.app.state.templates.get((record.context or {}).get("template_id"))
    task_dir = request.app.state.tasks.output_dir / record.task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    sources = record.sources or []
    root_title = Path(sources[0]).stem if sources and sources[0] != "text" else "测试用例"
    if approved_only or compact or terminal:
        cases = [c for c in result.cases if (record.case_reviews.get(c.uid) or {}).get("status") == "approved"] \
            if approved_only else list(result.cases)
        if terminal:
            terms = case_terminals(record, _link_terminals(request, record))
            cases = [c for c in cases if terms.get(c.uid) == terminal]
            root_title = f"{root_title} · {label_of(terminal)}"
        if not cases:
            return None
        stem = "正式用例" if approved_only else "测试用例"
        if terminal:
            stem += f"-{label_of(terminal)}"
        if compact:
            stem += "-紧凑"
        exporters = {"xlsx": lambda: export_excel(cases, task_dir / f"{stem}.xlsx", template),
                     "csv": lambda: export_csv(cases, task_dir / f"{stem}.csv", template),
                     "xmind": lambda: export_xmind(cases, task_dir / f"{stem}.xmind", root_title=root_title, compact=compact)}
        return Path(await asyncio.to_thread(exporters[fmt or "xlsx"]))

    def _do():
        return {
            "xlsx": str(export_excel(result.cases, task_dir / "测试用例.xlsx", template)),
            "csv": str(export_csv(result.cases, task_dir / "测试用例.csv", template)),
            "xmind": str(export_xmind(result.cases, task_dir / "测试用例.xmind", root_title=root_title)),
        }

    record.files = await asyncio.to_thread(_do)
    record.files_dirty = False
    record.files_hash = _cases_fingerprint(record)
    request.app.state.tasks.save(record)
    return None
