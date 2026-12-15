"""FastAPI 应用入口。启动：uvicorn app.main:app --reload；Web 界面访问 http://localhost:8000/"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from loguru import logger

from app import __version__
from app.api.path_params import KeepEncodedSlashMiddleware
from app.api.routes import router
from app.auth import AuthStore
from app.config import BASE_DIR, get_settings
from app.llm.client import LLMClient
from app.llm.registry import ModelRegistry
from app.learning import RuleStore
from app.logging_setup import setup_logging
from app.memory import MemoryStore
from app.tasks import TaskStore
from app.templates import TemplateStore

_s = get_settings()
setup_logging(_s.log_level, _s.log_dir, file_level=_s.log_file_level, max_mb=_s.log_file_max_mb,
              retention_days=_s.log_file_retention_days, compress=_s.log_file_compress, console=_s.console_log)
del _s


def _ensure_models_config(settings) -> None:
    """首次部署没有 config/models.yaml 时生成一份空模型清单：LLM 模型在页面「模型配置」添加，
    Embedding 段（知识库向量化，不在页面管理）从样例复制。运行时配置不入库，页面保存不会改脏仓库。"""
    import yaml

    path = settings.models_config_path
    if path.exists():
        return
    example = {}
    if settings.models_example_path.exists():
        example = yaml.safe_load(settings.models_example_path.read_text(encoding="utf-8")) or {}
    data = {"default_model": None, "max_retries": int(example.get("max_retries", 1)), "models": []}
    for key in ("default_embedding", "embeddings"):
        if key in example:
            data[key] = example[key]
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# LLM 模型配置：由平台「系统设置 → 模型配置」页面管理，首次启动自动生成（模型清单为空，请到页面添加）。\n"
        "# 密钥不写入本文件：api_key_env 为密钥所在环境变量名，请在部署环境/.env 中配置。\n"
        "# embeddings 段（知识库向量化）不在页面管理，需要时手工编辑后重启；样例见 models.example.yaml。\n"
    )
    path.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    logger.warning("未找到 {}，已生成空模型清单；请登录后在 系统设置 → 模型配置 添加模型", path)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    _ensure_models_config(settings)
    registry = ModelRegistry.from_yaml(settings.models_config_path)
    app.state.registry = registry
    app.state.llm = LLMClient(registry)
    app.state.tasks = TaskStore(output_dir=settings.outputs_dir)
    app.state.templates = TemplateStore(storage_path=settings.data_dir / "templates.json")
    app.state.memory = MemoryStore(
        storage_path=settings.data_dir / "memory.json",
        pref_threshold=settings.memory_pref_threshold,
        revision_threshold=settings.memory_revision_threshold,
    )
    app.state.rules = RuleStore(storage_path=settings.data_dir / "rules.json")
    from app.projects import ModuleStore, ProjectStore, UserPrefStore, VersionStore

    app.state.projects = ProjectStore(storage_path=settings.data_dir / "projects.json")
    from app.projects import BusinessLineStore
    app.state.business_lines = BusinessLineStore()
    app.state.user_prefs = UserPrefStore()
    app.state.versions = VersionStore()
    app.state.modules = ModuleStore()
    from app.knowledge.accumulate import KnowledgeAccumulator
    from app.knowledge.profile import ProfileStore

    app.state.profiles = ProfileStore()          # 项目画像（AI 提炼 → 管理员确认 → 全链路注入）
    app.state.accumulator = KnowledgeAccumulator(app)  # 知识自动沉淀
    from app.plans import PlanStore, migrate_task_executions

    app.state.plans = PlanStore()
    migrated = migrate_task_executions(app.state.tasks, app.state.plans)
    if migrated:
        logger.info("M4 执行迁移：{} 个任务的历史执行轮次已搬入测试计划", migrated)
    from app.requirements import RequirementStore, migrate_tasks

    app.state.requirements = RequirementStore()
    from app.analysis_eval import AnalysisEvalStore
    app.state.analysis_eval = AnalysisEvalStore()   # 需求分析评测集与回归评测结果
    interrupted = app.state.analysis_eval.mark_interrupted()
    if interrupted:
        logger.warning("{} 次需求分析评测因上次服务重启中断，已标为失败", interrupted)
    from app.dependencies import DependencyStore
    app.state.dependencies = DependencyStore()
    migrated = migrate_tasks(app.state.tasks, app.state.requirements)
    from app.requirements import repair_migrated_titles
    repaired = repair_migrated_titles(app.state.requirements, app.state.tasks)
    if repaired:
        logger.info("迁移需求标题修复：{} 条由文件名改为正文标题", repaired)
    from app.requirements import backfill_question_modules
    filled = backfill_question_modules(app.state.requirements)
    if filled:
        logger.info("待确认事项所属模块回填：{} 条存量事项补上了模块", filled)
    if migrated:
        logger.info("M2 需求迁移：{} 个历史任务已建为需求实体并回填关联", migrated)
    from app.prompts import PromptStore, set_current

    app.state.prompts = PromptStore()
    set_current(app.state.prompts)
    app.state.auth = AuthStore(
        storage_path=settings.data_dir / "auth.json",
        session_ttl_hours=settings.session_ttl_hours,
        max_failures=settings.login_max_failures,
        lockout_minutes=settings.login_lockout_minutes,
    )
    app.state.auth.ensure_admin(settings.admin_username, settings.admin_password)
    from app.roles import RoleStore, legacy_role_for

    app.state.roles = RoleStore()
    app.state.auth.role_exists = app.state.roles.exists
    if app.state.roles.fresh:
        # 一次性迁移：旧的「项目成员 / 产品线成员里选角色」折算成每人一个全局角色
        open_mode = (app.state.auth.access_mode() or ("open" if settings.open_projects else "member")) == "open"
        moved = 0
        for u in app.state.auth.list_users():
            if u["role"] == "admin":
                continue
            role = legacy_role_for([p["role"] for p in app.state.projects.projects_of(u["username"])],
                                   [l["role"] for l in app.state.business_lines.lines_of(u["username"])], open_mode)
            if role != u["role"]:
                app.state.auth.set_role(u["username"], role)
                moved += 1
        logger.info("角色表初始化：写入预置角色，{} 个用户按原项目 / 产品线角色折算了全局角色", moved)
    _acquire_instance_lock(settings)
    _purge_logs(settings)
    purge_job = asyncio.get_running_loop().create_task(_purge_logs_daily(settings))  # 之后每天清理一次，长期运行也不积压
    logger.info(
        "服务启动：默认模型={} 可用模型={} 输出目录={} 日志目录={}",
        registry.default_model,
        [m["name"] for m in registry.list_public()],
        settings.outputs_dir,
        settings.log_dir,
    )
    yield
    # 关停：在等延迟的知识沉淀作业立即放行并等它跑完（最多 60 秒），不丢最后一次评审的沉淀
    acc = getattr(app.state, "accumulator", None)
    if acc is not None and acc.jobs:
        try:
            await asyncio.wait_for(acc.drain(), 60)
        except (asyncio.TimeoutError, Exception) as e:
            logger.warning("关停时等待知识沉淀作业未完成：{}", e)
    from app.db import flush_persist

    flush_persist()
    set_current(None)
    purge_job.cancel()
    _release_instance_lock()
    logger.info("服务关闭")
    from app.logging_setup import close_file_handler

    close_file_handler()  # reload 子进程随后被信号终止，不会再有退出钩子：这里是释放日志队列的最后机会


_lock_handle = None


def _acquire_instance_lock(settings) -> None:
    """单实例守卫：用户/项目/任务等为进程内内存态 + 整表回写，多 worker 会互相覆盖，启动即拦截。"""
    global _lock_handle
    if not settings.single_instance_lock:
        return
    import fcntl

    settings.outputs_dir.mkdir(parents=True, exist_ok=True)
    handle = open(settings.outputs_dir / ".instance.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError(
            "检测到另一个天工实例正在使用同一数据目录。当前架构只支持单进程（uvicorn 不要加 --workers），"
            "如需多实例请先迁移到按键读写的存储层。"
        )
    handle.write(str(__import__("os").getpid()))
    handle.flush()
    _lock_handle = handle


def _release_instance_lock() -> None:
    global _lock_handle
    if _lock_handle is not None:
        try:
            _lock_handle.close()
        except OSError:
            pass
        _lock_handle = None


async def _purge_logs_daily(settings) -> None:
    while True:
        await asyncio.sleep(24 * 3600)
        await asyncio.to_thread(_purge_logs, settings)


def _purge_logs(settings) -> None:
    if settings.log_retention_days <= 0:
        return
    from datetime import datetime, timedelta, timezone

    from app.audit import purge_before as purge_audit
    from app.llm.calllog import purge_before as purge_calls

    cutoff = (datetime.now(timezone.utc) - timedelta(days=settings.log_retention_days)).isoformat(timespec="seconds")
    try:
        n1, n2 = purge_calls(cutoff), purge_audit(cutoff)
        if n1 or n2:
            logger.info("日志留存清理：AI 调用日志 {} 条，操作日志 {} 条（早于 {} 天）", n1, n2, settings.log_retention_days)
    except Exception as e:  # pragma: no cover
        logger.warning("日志清理失败：{}", e)


_settings_boot = get_settings()
app = FastAPI(
    title="天工 TianGong", version=__version__, lifespan=lifespan,
    docs_url="/docs" if _settings_boot.expose_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _settings_boot.expose_docs else None,
)
app.include_router(router)
# 项目名可含「/」：%2F 过路由时不解码（app/api/path_params.py），须在最外层，先于鉴权中间件看到路径
app.add_middleware(KeepEncodedSlashMiddleware)
# 响应压缩：接口返回的 JSON 动辄几百 KB 到几 MB（任务详情、计划详情），前面的 nginx 也没开 gzip，原来全部原样传输。
# 压缩级别取 4：JSON 已能压到十分之一左右，再高只是多耗 CPU（默认 9 级压几 MB 的响应会明显占住单进程）
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402

app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)

# 前端第三方库本地托管（kity / kityminder-core，MeterSphere 同款脑图内核）：内网部署无外部依赖
from fastapi.staticfiles import StaticFiles  # noqa: E402

app.mount("/vendor", StaticFiles(directory=BASE_DIR / "app" / "web" / "vendor"), name="vendor")
app.mount("/brand", StaticFiles(directory=BASE_DIR / "app" / "web" / "brand"), name="brand")  # 夜枭标志与表情

# 无需登录即可访问：登录接口、健康检查（Web 首页为静态壳，登录态由前端接口驱动）
_PUBLIC_API_PATHS = {"/api/v1/auth/login", "/health"}


def _client_ip(request: Request) -> str:
    """客户端 IP：只有来自可信代理的请求才采信 X-Forwarded-For，否则一律用直连地址（防审计 IP 伪造）。"""
    direct = request.client.host if request.client else ""
    trusted = {p.strip() for p in get_settings().trusted_proxies.split(",") if p.strip()}
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd and direct in trusted:
        hops = [h.strip() for h in fwd.split(",") if h.strip()]
        for hop in reversed(hops):  # 从右往左跳过可信代理，取第一个非代理地址
            if hop not in trusted:
                return hop
    return direct


# 允许用 ?token= 鉴权的下载类路径（浏览器直接打开链接无法带 Authorization 头）
_QUERY_TOKEN_PATHS = ("/files/", "/attachments/")
# 强制改密期间仍允许访问的接口
_MUST_CHANGE_ALLOW = {"/api/v1/auth/password", "/api/v1/auth/me", "/api/v1/auth/logout"}
# 强制绑定两步验证期间放行的接口：绑定本身、看自己 / 退出、改密；读安全设置只放行 GET（见中间件）
_MUST_BIND_TOTP_ALLOW = _MUST_CHANGE_ALLOW | {"/api/v1/auth/totp/setup", "/api/v1/auth/totp/enable"}
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'"
    ),
}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """登录鉴权：/api/v1/* 需携带有效 Bearer Token（文件下载支持 ?token= 查询参数）。

    同时充当操作日志采集点（完整需求 17 章）：全部写接口按路由映射为中文动作落 audit_log。
    """
    import time

    from app.audit import describe, record

    path = request.url.path
    if (
        get_settings().auth_enabled
        and path.startswith("/api/v1")
        and path not in _PUBLIC_API_PATHS
    ):
        header = request.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        if not token and any(seg in path for seg in _QUERY_TOKEN_PATHS):
            token = request.query_params.get("token")
        user = request.app.state.auth.verify(token)
        if user is None:
            return JSONResponse({"detail": "未登录、会话已过期或账号已禁用，请重新登录"}, status_code=401)
        if user.get("must_change_password") and path not in _MUST_CHANGE_ALLOW:
            return JSONResponse({"detail": "初始口令须先修改后才能使用系统", "must_change_password": True}, status_code=403)
        if (
            user.get("must_bind_totp") and path not in _MUST_BIND_TOTP_ALLOW
            and not (path == "/api/v1/auth/settings" and request.method == "GET")
        ):
            return JSONResponse({"detail": "系统已要求全员开启两步验证，须先绑定验证器后才能使用系统", "must_bind_totp": True}, status_code=403)
        request.state.user = user
    described = describe(request.method, path)
    started = time.monotonic()
    response = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    # 页面与本地托管脚本 / 品牌资源：每次都向服务器校验（ETag 命中返 304），避免浏览器按启发式规则
    # 长期缓存旧版脚本（脑图内核修复后页面仍加载旧 kity 的根因）
    if path == "/" or path.startswith(("/vendor/", "/brand/")) or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache"
    elif path.startswith("/assets/") and response.status_code == 200:
        # 构建产物文件名带内容哈希，内容变了名字就变：让浏览器长期缓存，不必每次打开页面都回源校验
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if described is not None:
        kind, action, target = described
        user = getattr(request.state, "user", None)
        record(
            user=(user or {}).get("username") if user else ("anonymous" if not get_settings().auth_enabled else None),
            ip=_client_ip(request), ua=request.headers.get("User-Agent", ""),
            kind=kind, action=action, target=getattr(request.state, "audit_target", "") or target,
            project=getattr(request.state, "audit_project", None),
            method=request.method, path=path, status=response.status_code,
            detail=getattr(request.state, "audit_detail", ""),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    return response


# Vue 前端（web/，v2.3 改造）：构建产物 web/dist 存在时优先托管；否则回退到旧的单文件页面 app/web/index.html
_WEB_DIST = BASE_DIR / "web" / "dist"
if (_WEB_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=_WEB_DIST / "assets"), name="assets")


@app.get("/", include_in_schema=False)
async def web_index() -> FileResponse:
    """Web 界面：web/dist/index.html（Vue 3 + Vite 构建，哈希路由）；未构建时回退旧单页。"""
    if (_WEB_DIST / "index.html").is_file():
        return FileResponse(_WEB_DIST / "index.html")
    return FileResponse(BASE_DIR / "app" / "web" / "index.html")
