"""角色表：角色 = 名称 + 勾选的功能权限（app/permissions.py 的 ALL_ACTIONS）。全量落库（kv_docs / roles）。

用户的 role 字段存角色 key。admin 为内置系统管理员：全部权限、不可改不可删；其余角色（含预置）可改可删，
有用户在用的角色不能删。
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone

from app.permissions import ADMIN_ROLE, ALL_ACTIONS, LEVELS, PRESET_ROLES, action_level, expand_permissions, level_allows


class RoleError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_BAD = re.compile(r'[<>"\\\x00-\x1f]')


class RoleStore:
    def __init__(self):
        from app.db import DocStore

        self._doc = DocStore("roles")
        self._roles: dict[str, dict] = self._doc.load_all()
        self.fresh = not self._roles   # 首次启动：调用方据此把旧的项目 / 产品线角色折算成用户角色
        if self.fresh:
            for r in PRESET_ROLES:
                self._put({**r, "builtin": True, "created_at": _now(), "created_by": None})
        admin = next(r for r in PRESET_ROLES if r["key"] == ADMIN_ROLE)
        cur = self._roles.get(ADMIN_ROLE)
        if cur is None or set(cur.get("permissions") or []) != set(admin["permissions"]):
            self._put({**(cur or {"builtin": True, "created_at": _now(), "created_by": None}), **admin})
        # 自带权限补齐：已有角色勾了「产品线维护」的，补上新建 / 删除项目，角色页上看到的与实际生效的一致
        for r in list(self._roles.values()):
            full = sorted(expand_permissions(r.get("permissions") or []))
            if r["key"] != ADMIN_ROLE and full != sorted(r.get("permissions") or []):
                self._put({**r, "permissions": full})

    def _put(self, role: dict) -> None:
        self._roles[role["key"]] = role
        self._doc.put(role["key"], role)

    # ---- 查询 ----
    def list(self) -> list[dict]:
        return sorted(self._roles.values(), key=lambda r: (r["key"] != ADMIN_ROLE, not r.get("builtin"), r.get("created_at") or ""))

    def get(self, key: str | None) -> dict | None:
        return self._roles.get(key or "")

    def exists(self, key: str | None) -> bool:
        return (key or "") in self._roles

    def name_of(self, key: str | None) -> str:
        r = self._roles.get(key or "")
        return r["name"] if r else (key or "")

    def level_of(self, key: str | None) -> str:
        if key == ADMIN_ROLE:
            return "platform"
        r = self._roles.get(key or "")
        return (r or {}).get("level") if (r or {}).get("level") in LEVELS else "normal"

    def permissions(self, key: str | None) -> frozenset[str]:
        if key == ADMIN_ROLE:
            return ALL_ACTIONS
        r = self._roles.get(key or "")
        if not r:
            return frozenset()
        level = self.level_of(key)
        return frozenset(p for p in expand_permissions(r["permissions"]) if p in ALL_ACTIONS and level_allows(level, p))

    # ---- 维护 ----
    def _clean(self, name: str | None, permissions, level: str, exclude: str | None = None) -> tuple[str, list[str]]:
        if level not in LEVELS:
            raise RoleError(f"未知角色级别: {level}（可用 {'/'.join(LEVELS)}）")
        name = (name or "").strip()
        if not name:
            raise RoleError("角色名称不能为空")
        if len(name) > 30 or _BAD.search(name):
            raise RoleError("角色名称不超过 30 字，且不含尖括号、引号与反斜杠")
        if any(r["name"] == name and r["key"] != exclude for r in self._roles.values()):
            raise RoleError(f"角色已存在: {name}")
        perms = sorted(expand_permissions(str(p) for p in (permissions or [])))
        unknown = [p for p in perms if p not in ALL_ACTIONS]
        if unknown:
            raise RoleError(f"未知权限: {'、'.join(unknown[:5])}")
        over = [p for p in perms if not level_allows(level, p)]
        if over:
            from app.permissions import ACTION_LABELS
            raise RoleError(f"{LEVELS[level]}角色不能勾选更高一层的权限：" + "、".join(
                f"{ACTION_LABELS[p]}（{LEVELS[action_level(p)]}）" for p in over[:5]))
        return name, perms

    def create(self, name: str, description: str = "", permissions=None, level: str = "normal",
               operator: str | None = None) -> dict:
        name, perms = self._clean(name, permissions, level)
        key = "r_" + secrets.token_hex(4)
        while key in self._roles:
            key = "r_" + secrets.token_hex(4)
        role = {"key": key, "name": name, "level": level, "description": (description or "").strip()[:200], "permissions": perms,
                "builtin": False, "created_at": _now(), "created_by": operator}
        self._put(role)
        return role

    def update(self, key: str, name: str | None = None, description: str | None = None, permissions=None,
               level: str | None = None, operator: str | None = None) -> dict:
        role = self._roles.get(key)
        if role is None:
            raise RoleError(f"角色不存在: {key}")
        if key == ADMIN_ROLE:
            raise RoleError("系统管理员角色拥有全部权限，不可修改")
        level = level if level is not None else self.level_of(key)
        new_name, perms = self._clean(name if name is not None else role["name"],
                                      permissions if permissions is not None else role["permissions"], level, exclude=key)
        role = {**role, "name": new_name, "level": level, "permissions": perms, "updated_at": _now(), "updated_by": operator}
        if description is not None:
            role["description"] = description.strip()[:200]
        self._put(role)
        return role

    def delete(self, key: str) -> None:
        if key not in self._roles:
            raise RoleError(f"角色不存在: {key}")
        if key == ADMIN_ROLE:
            raise RoleError("系统管理员角色不可删除")
        self._roles.pop(key)
        self._doc.remove(key)


_LEGACY_RANK = {"viewer": 0, "tester": 1, "member": 2, "project_admin": 3, "line_admin": 4}
_LEGACY_PROJECT = {"project_admin": "project_admin", "test_lead": "member", "tester": "tester", "viewer": "viewer"}
_LEGACY_LINE = {"line_admin": "line_admin", "member": "member", "viewer": "viewer"}


def legacy_role_for(project_roles: list[str], line_roles: list[str], open_mode: bool = False) -> str:
    """旧的「成员里选角色」折算成一个全局角色：取权限最高的那个。
    开放模式下原来人人视同项目管理员且可建项目、维护产品线 → 产品线管理员；什么成员都不是的 → 普通成员。"""
    if open_mode:
        return "line_admin"
    cands = [_LEGACY_PROJECT[r] for r in project_roles if r in _LEGACY_PROJECT] + [_LEGACY_LINE[r] for r in line_roles if r in _LEGACY_LINE]
    return max(cands, key=lambda r: _LEGACY_RANK[r]) if cands else "member"
