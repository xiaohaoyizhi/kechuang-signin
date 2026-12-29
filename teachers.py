# -*- coding: utf-8 -*-
"""教师账号存储
密码以 PBKDF2-SHA256 加盐哈希保存到 数据/teachers.json；
config.TEACHER_ACCOUNTS 仅作为首次初始化（或新增账号）的初始密码来源。
"""
import os
import json
import threading

import config
import passwords

_lock = threading.RLock()


def _load():
    if not os.path.exists(config.TEACHERS_FILE):
        return None
    try:
        with open(config.TEACHERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save(accounts):
    tmp = config.TEACHERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.TEACHERS_FILE)


def ensure_accounts():
    """加载账号；首次运行时用 config 中的初始账号生成哈希文件"""
    with _lock:
        accounts = _load() or {}
        changed = not os.path.exists(config.TEACHERS_FILE)
        for user, pwd in (config.TEACHER_ACCOUNTS or {}).items():
            if user not in accounts:
                # 新增账号：用配置中的初始密码生成哈希
                accounts[user] = passwords.hash_password(pwd)
                changed = True
            elif not passwords.is_hash(accounts[user]):
                # 兼容旧版直接存明文的情况
                accounts[user] = passwords.hash_password(
                    accounts[user] or pwd)
                changed = True
        if changed:
            _save(accounts)
        return accounts


def verify(username, password):
    accounts = ensure_accounts()
    return passwords.verify_password(
        accounts.get((username or "").strip()), password)


def set_password(username, old_password, new_password):
    """教师自助修改密码（需校验原密码）"""
    username = (username or "").strip()
    new_password = (new_password or "").strip()
    if not username:
        return {"ok": False, "msg": "账号不能为空"}
    if len(new_password) < 4:
        return {"ok": False, "msg": "新密码至少 4 位"}
    with _lock:
        accounts = ensure_accounts()
        if username not in accounts:
            return {"ok": False, "msg": "账号不存在"}
        if not passwords.verify_password(accounts[username],
                                         old_password or ""):
            return {"ok": False, "msg": "原密码不正确"}
        accounts[username] = passwords.hash_password(new_password)
        _save(accounts)
    return {"ok": True, "msg": "密码修改成功，请牢记新密码"}
