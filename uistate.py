# -*- coding: utf-8 -*-
"""界面状态记忆：窗口大小、上次页签等，保存在 数据/ui_state.json"""
import os
import json

import config

_FILE = os.path.join(config.DATA_DIR, "ui_state.json")


def load():
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get(key, default=None):
    return load().get(key, default)


def set_value(key, value):
    data = load()
    data[key] = value
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _FILE)
    except Exception:
        pass
