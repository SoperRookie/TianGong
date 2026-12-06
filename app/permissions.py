"""功能权限与角色（2026-12 起：角色管能做什么，产品线 / 项目成员管能看什么）。

- 每个用户有一个全局角色（用户管理里选）；角色可由管理员新建，逐项勾选功能权限（app/roles.py 落库）；
- 角色分四个级别：平台级 / 产品线级 / 项目级 / 普通级，级别决定能勾到哪一层的权限，平台级可见全部数据；
- 内置「系统管理员」(admin) 拥有全部权限且不可修改；
- 数据范围另由「数据可见范围」模式 + 产品线成员 / 项目成员决定：看不到的项目，任何功能权限都用不上；
- 产品线成员 / 项目成员不再分角色（旧数据里的成员角色保留但不参与鉴权）。

权限分两类：ACTIONS 是项目内业务动作，各业务接口以 (项目, 动作) 校验；SYSTEM_ACTIONS 是平台级功能（不挂项目）。
"""

from __future__ import annotations

PROJECT_ROLES = {
    "project_admin": "项目管理员",
    "test_lead": "测试负责人",
    "tester": "测试人员",
    "viewer": "只读人员",
}

ACTIONS = frozenset({
    # 项目：查看、编辑、成员管理
    "project.view", "project.edit", "project.members",
    # 版本/模块：查看、新增/编辑/归档/删除
    "version.view", "version.manage",
    # 需求（M2 需求中心接入时启用）：查看、新增/编辑/删除/上传、AI 分析
    "requirement.view", "requirement.edit", "requirement.ai",
    # 测试点：查看、新增/编辑/删除、提交评审/评审、AI 生成/AI 修改
    "point.view", "point.edit", "point.review", "point.ai",
    # 用例：查看、新增/编辑/删除/复制/导入、评审、AI 生成/修改、导出
    "case.view", "case.edit", "case.review", "case.ai", "case.export",
    # 计划：查看、创建/编辑/删除/结束、任务分配
    "plan.view", "plan.manage", "plan.assign",
    # 执行：查看、执行/修改结果、上传附件
    "exec.view", "exec.run", "exec.attach",
    # 日志：项目日志与 AI 操作日志查看
    "log.view",
    # 知识库（16 章）：项目/模块层查看与维护；公共层仅系统管理员
    "knowledge.view", "knowledge.manage",
})

_VIEW_ACTIONS = frozenset(a for a in ACTIONS if a.endswith(".view"))

ROLE_ACTIONS: dict[str, frozenset[str]] = {
    "project_admin": ACTIONS,
    "test_lead": ACTIONS - {"project.edit", "project.members"},
    "tester": _VIEW_ACTIONS | {
        "point.edit", "point.ai", "case.edit", "case.ai", "case.export",
        "exec.run", "exec.attach",
    },
    "viewer": _VIEW_ACTIONS,
}


# 平台级功能（不挂项目）
SYSTEM_ACTIONS = frozenset({
    "project.create", "project.delete", "line.manage", "line.delete", "data.delete",
    "sys.users", "sys.roles", "sys.settings", "sys.models", "sys.prompts", "sys.templates",
    "sys.learning", "sys.knowledge", "sys.eval", "sys.audit",
})
ALL_ACTIONS = ACTIONS | SYSTEM_ACTIONS

# 角色页的勾选清单：分组 → [(权限, 名称)]
PERMISSION_GROUPS: list[dict] = [
    {"key": "project", "label": "项目", "items": [
        ("project.view", "查看项目"), ("project.create", "新建项目"), ("project.edit", "编辑项目 / 确认项目画像"),
        ("project.members", "管理项目成员"), ("project.delete", "删除项目（连同内容）"),
        ("version.view", "查看版本与模块"), ("version.manage", "维护版本与模块")]},
    {"key": "line", "label": "产品线", "items": [
        ("line.manage", "新建 / 编辑产品线、管理产品线成员（自带新建 / 删除线内项目）"), ("line.delete", "删除产品线")]},
    {"key": "requirement", "label": "需求", "items": [
        ("requirement.view", "查看需求"), ("requirement.edit", "新增 / 编辑 / 上传 / 审核整理稿"),
        ("requirement.ai", "AI 提取与分析")]},
    {"key": "point", "label": "测试点", "items": [
        ("point.view", "查看测试点"), ("point.edit", "新增 / 编辑测试点"), ("point.review", "评审测试点"),
        ("point.ai", "AI 拆解 / 修改测试点")]},
    {"key": "case", "label": "测试用例", "items": [
        ("case.view", "查看用例"), ("case.edit", "新增 / 编辑 / 导入用例"), ("case.review", "评审用例"),
        ("case.ai", "AI 生成 / 修改用例"), ("case.export", "导出用例")]},
    {"key": "plan", "label": "测试计划与执行", "items": [
        ("plan.view", "查看计划"), ("plan.manage", "创建 / 编辑计划、生成报告"), ("plan.assign", "分配执行任务"),
        ("exec.view", "查看执行结果"), ("exec.run", "执行并记录结果"), ("exec.attach", "上传执行附件")]},
    {"key": "knowledge", "label": "知识与日志", "items": [
        ("knowledge.view", "查看项目知识库"), ("knowledge.manage", "维护项目知识库"),
        ("log.view", "查看项目操作日志"), ("sys.audit", "查看全部操作日志与安全日志")]},
    {"key": "delete", "label": "删除", "items": [
        ("data.delete", "删除项目内数据（需求 / 任务 / 用例 / 计划 / 版本 / 模块 / 知识）")]},
    {"key": "system", "label": "系统管理", "items": [
        ("sys.users", "用户管理"), ("sys.roles", "角色与权限"), ("sys.settings", "访问控制与安全设置"),
        ("sys.models", "模型配置"), ("sys.prompts", "Prompt 管理"), ("sys.templates", "用例模板管理"),
        ("sys.learning", "学习规则与记忆"), ("sys.knowledge", "公共知识库与知识回溯"), ("sys.eval", "需求分析评测")]},
]
ACTION_LABELS: dict[str, str] = {k: label for g in PERMISSION_GROUPS for k, label in g["items"]}
ACTION_TITLES: dict[str, str] = {k: f"{g['label']}·{label}" for g in PERMISSION_GROUPS for k, label in g["items"]}   # 提示与日志用
assert set(ACTION_LABELS) == set(ALL_ACTIONS), set(ACTION_LABELS) ^ set(ALL_ACTIONS)

# 角色级别：决定这个角色最多能勾到哪一层的权限，以及数据范围
#   platform 平台级：可勾全部（含系统管理），可见全部产品线与项目
#   line     产品线级：可勾产品线维护、建 / 删项目及以下；可见范围 = 所在产品线的全部项目 ∪ 自己是成员的项目
#   project  项目级：可勾项目编辑、成员管理、删除项目内数据及以下；可见范围同上
#   normal   普通级：只有业务功能（需求 / 测试点 / 用例 / 计划 / 执行 / 知识）；可见范围同上
LEVELS: dict[str, str] = {"platform": "平台级", "line": "产品线级", "project": "项目级", "normal": "普通级"}
_LEVEL_RANK = {"normal": 0, "project": 1, "line": 2, "platform": 3}
_LINE_ACTIONS = {"line.manage", "project.create", "project.delete"}
_PROJECT_ACTIONS = {"project.edit", "project.members", "data.delete"}


# 自带权限：勾了左边的就自动拥有右边的（2026-12-06：能维护产品线的人可以在线内新建 / 删除项目）。
# 自带的权限与来源同层，不会越级；范围仍受可见范围约束（看不到的产品线下的项目建不了也删不了）。
IMPLIED: dict[str, frozenset[str]] = {"line.manage": frozenset({"project.create", "project.delete"})}
IMPLIED_BY: dict[str, str] = {b: a for a, bs in IMPLIED.items() for b in bs}


def expand_permissions(perms) -> frozenset[str]:
    """补上自带的权限。"""
    out = set(perms)
    for src, extra in IMPLIED.items():
        if src in out:
            out |= extra
    return frozenset(out)


def action_level(action: str) -> str:
    """权限所在的层：勾选它至少需要的角色级别。"""
    if action in _LINE_ACTIONS:
        return "line"
    if action in _PROJECT_ACTIONS:
        return "project"
    if action in SYSTEM_ACTIONS:
        return "platform"   # sys.* 与 line.delete
    return "normal"


def level_allows(level: str, action: str) -> bool:
    return _LEVEL_RANK.get(level, 0) >= _LEVEL_RANK[action_level(action)]


def actions_for_level(level: str) -> frozenset[str]:
    return frozenset(a for a in ALL_ACTIONS if level_allows(level, a))


ADMIN_ROLE = "admin"
DEFAULT_ROLE = "member"
_NORMAL = actions_for_level("normal")
# 预置角色：首次启动写入角色表，之后（admin 以外）可在页面上改、可删
PRESET_ROLES: list[dict] = [
    {"key": ADMIN_ROLE, "name": "系统管理员", "level": "platform", "description": "拥有全部权限，不可修改",
     "permissions": sorted(ALL_ACTIONS)},
    {"key": "line_admin", "name": "产品线管理员", "level": "line",
     "description": "维护产品线与成员、在产品线下新建 / 删除项目，线内项目的全部业务功能",
     "permissions": sorted(_NORMAL | {"line.manage", "project.create", "project.delete", "project.edit", "project.members"})},
    {"key": "project_admin", "name": "项目管理员", "level": "project", "description": "项目编辑与成员管理，项目内全部业务功能",
     "permissions": sorted(_NORMAL | {"project.edit", "project.members"})},
    {"key": DEFAULT_ROLE, "name": "普通成员", "level": "normal", "description": "可见项目内的全部业务功能，不含项目管理与删除",
     "permissions": sorted(_NORMAL)},
    {"key": "tester", "name": "测试人员", "level": "normal", "description": "编写与执行：测试点、用例、执行",
     "permissions": sorted(ROLE_ACTIONS["tester"])},
    {"key": "viewer", "name": "只读人员", "level": "normal", "description": "只能查看", "permissions": sorted(ROLE_ACTIONS["viewer"])},
]


def role_allows(role: str | None, action: str) -> bool:
    """旧的固定项目角色矩阵（仅用于一次性迁移与预置角色的默认勾选）。"""
    if action not in ACTIONS:
        raise ValueError(f"未知权限动作: {action}")
    return action in ROLE_ACTIONS.get(role or "", frozenset())


def is_write_action(action: str) -> bool:
    """非查看类动作：已归档项目一律拒绝。"""
    return action not in _VIEW_ACTIONS
