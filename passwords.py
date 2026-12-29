# -*- coding: utf-8 -*-
"""密码哈希工具
使用 PBKDF2-SHA256 加盐哈希，避免密码明文落盘；
同时兼容旧版本直接存的明文密码（首次加载时自动转换为哈希）。
"""
import hashlib
import hmac
import secrets

ALGO = "pbkdf2_sha256"
ITERATIONS = 120000


def hash_password(password):
    pwd = str(password)
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"),
                             salt.encode("utf-8"), ITERATIONS)
    return "%s$%d$%s$%s" % (ALGO, ITERATIONS, salt, dk.hex())


def is_hash(stored):
    return isinstance(stored, str) and stored.startswith(ALGO + "$")


def verify_password(stored, password):
    """校验密码；stored 为旧版明文时退化为明文比较"""
    if stored is None:
        return False
    if not is_hash(stored):
        return hmac.compare_digest(str(stored), str(password))
    try:
        _, iters, salt, expected = str(stored).split("$", 3)
        dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"),
                                 salt.encode("utf-8"), int(iters))
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


def migrate_student(info, default_password):
    """把学生档案中的明文密码转为哈希；返回是否发生了修改"""
    stored = info.get("password")
    if is_hash(stored):
        return False
    plain = str(stored) if stored not in (None, "") else str(default_password)
    info["password"] = hash_password(plain)
    return True
