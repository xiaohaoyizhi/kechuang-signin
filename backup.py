# -*- coding: utf-8 -*-
"""数据自动备份
每天首次启动时把 数据/ 复制一份到 数据备份/<日期>/，自动清理过期备份。
备份内容包含学生名单、签到记录、请假、人脸样本等，防止误删/损坏。
"""
import os
import shutil
from datetime import datetime, timedelta

import config

# 备份放在程序目录下（与 数据 同级），避免被当作业务数据再次备份
BACKUP_ROOT = os.path.join(config.BASE_DIR, "数据备份")
KEEP_DAYS = 7


def backup_dir():
    return BACKUP_ROOT


def _prune(keep_days=KEEP_DAYS):
    """删除超过保留天数的备份目录"""
    if not os.path.isdir(BACKUP_ROOT):
        return
    limit = (datetime.now() - timedelta(days=keep_days)).date()
    for name in os.listdir(BACKUP_ROOT):
        path = os.path.join(BACKUP_ROOT, name)
        if not os.path.isdir(path):
            continue
        try:
            day = datetime.strptime(name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < limit:
            shutil.rmtree(path, ignore_errors=True)


def daily_backup(keep_days=KEEP_DAYS, force=False):
    """每天首次启动时备份一次；返回备份目录，未执行备份返回 None"""
    if not os.path.isdir(config.DATA_DIR):
        return None
    today = datetime.now().strftime("%Y-%m-%d")
    target = os.path.join(BACKUP_ROOT, today)
    if os.path.isdir(target) and not force:
        return None
    tmp = target + ".tmp"
    try:
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(config.DATA_DIR, tmp)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp, target)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    _prune(keep_days)
    return target
