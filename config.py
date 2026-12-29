# -*- coding: utf-8 -*-
"""科创生签到系统 - 全局配置"""
import os
import sys

# ---- 路径 ----
# PyInstaller 单文件模式下 __file__ 指向临时解压目录，需改为 exe 所在目录，
# 这样 数据/ 才会落在 exe 同级，重启不丢失。
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "数据")
os.makedirs(DATA_DIR, exist_ok=True)


def resource_path(name):
    """获取打包后随程序分发的资源路径（如 app.ico）"""
    base = getattr(sys, "_MEIPASS", BASE_DIR)
    return os.path.join(base, name)

STUDENTS_FILE = os.path.join(DATA_DIR, "students.json")     # 学生档案
CHECKINS_FILE = os.path.join(DATA_DIR, "checkins.json")     # 签到记录
PROJECTS_FILE = os.path.join(DATA_DIR, "projects.json")     # 科创项目上报
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")     # 考勤设置
LEAVES_FILE = os.path.join(DATA_DIR, "leaves.json")         # 请假记录
ROSTER_HISTORY_FILE = os.path.join(DATA_DIR, "students_history.json")  # 档案修改快照
TEACHERS_FILE = os.path.join(DATA_DIR, "teachers.json")     # 教师账号（密码哈希）
PENDING_MESSAGES_FILE = os.path.join(DATA_DIR, "pending_messages.json")  # 离线消息队列
FACE_CHECKS_FILE = os.path.join(DATA_DIR, "face_checks.json")  # 随机人脸抽查记录
FACE_DIR = os.path.join(DATA_DIR, "faces")                  # 人脸样本（按学号分目录）

# ---- 人脸识别 ----
FACE_CAMERA_INDEX = 0         # 摄像头序号
FACE_SAMPLES = 5              # 每人建议采集样本数
FACE_VERIFY_DIST = 85         # 本人核验阈值（LBPH 距离，越小越严）
FACE_LOGIN_DIST = 80          # 刷脸登录识别阈值（比核验更严格）
FACE_CAPTURE_FRAMES = 3       # 刷脸时连续采集的帧数（取最优帧结果）
DEFAULT_STUDENT_PASSWORD = "123456"   # 新建学生/未设置密码时的默认密码

# ---- 版本与日志 ----
APP_VERSION = "1.5.0"
UPDATE_INFO_FILE = os.path.join(BASE_DIR, "update.json")   # 新版本提示信息
LOG_DIR = os.path.join(DATA_DIR, "logs")                   # 运行日志目录
FACE_LIVENESS_DIFF = 1.2      # 活体检测：连续帧平均差异低于此值视为静态照片
SPOTCHECK_MIN_MINUTES = 15    # 签到后的随机人脸抽查：最短间隔（分钟）
SPOTCHECK_MAX_MINUTES = 30    # 最长间隔（分钟）
SPOTCHECK_TIMEOUT_SECONDS = 90  # 学生端完成抽查的时限（秒）

# ---- 服务器 ----
SERVER_HOST = "0.0.0.0"
SERVER_PORT = 9527            # 首选端口；被占用时自动依次尝试下列备选端口
SERVER_PORT_CANDIDATES = [9527, 9530, 9531, 9532, 9540, 9600, 8080, 8888]
# 手机 H5 教师端：随签到服务器启动，手机与教师电脑需处于同一局域网
MOBILE_WEB_PORT = 9627
MOBILE_WEB_PORT_CANDIDATES = [9627, 9630, 9631, 9632, 9640, 9680]
# 学生端连接时若服务器未启动，依次尝试的地址（便于教师端运行在另一台机器）
DEFAULT_SERVER_ADDR = "127.0.0.1"

# ---- 局域网自动发现（UDP 广播） ----
DISCOVERY_PORT = 9528
DISCOVERY_PORTS = [9528, 9529, 9533, 9534, 9535]   # 发现端口被占用时依次尝试
DISCOVERY_MAGIC = "SIGNIN_DISCOVER_V1"

# ---- 教师账号 ----
# 仅用于首次初始化：程序会把这里的账号哈希后写入 数据/teachers.json；
# 之后修改密码请用教师端「修改密码」，本处配置不再覆盖已有账号密码。
# 在此新增账号会在下次启动时自动创建（初始密码为本处填写的值）。
TEACHER_ACCOUNTS = {
    "admin": "123456",
}

# ---- 屏幕监控 ----
SCREEN_JPEG_QUALITY = 60      # 单个放大窗口：JPEG 压缩质量 (1-95)
SCREEN_MAX_WIDTH = 960        # 单个放大窗口：截图最大宽度
SCREEN_INTERVAL = 1.2         # 单个放大窗口：截图间隔(秒)

# 屏幕墙缩略图流：更低分辨率/质量/帧率，显著降低多人监控时的带宽与 CPU
SCREEN_THUMB_WIDTH = 480
SCREEN_THUMB_QUALITY = 45
SCREEN_THUMB_INTERVAL = 2.0

HEARTBEAT_INTERVAL = 15       # 心跳间隔(秒)
CLIENT_TIMEOUT = 45           # 客户端无响应超时(秒)

# ---- 考勤 ----
# 应到时间之前签到为正常，之后为迟到；离开时间之前签退为早退
DEFAULT_ARRIVE_BY = "09:00"
DEFAULT_LEAVE_AFTER = "17:00"

# ---- 法定节假日（内置，来源：国务院办公厅 2026、2027 年部分节假日安排通知） ----
# 周末自动算非上课日；这里只列法定放假日和调休上班日，程序自动识别。
# 教师仍可在「考勤设置」中追加自定义日期，自定义优先于内置。
CN_STAT_HOLIDAYS = {
    2026: [
        "2026-01-01", "2026-01-02", "2026-01-03",              # 元旦
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18",
        "2026-02-19", "2026-02-20", "2026-02-21", "2026-02-22",
        "2026-02-23",                                          # 春节
        "2026-04-04", "2026-04-05", "2026-04-06",              # 清明节
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04",
        "2026-05-05",                                          # 劳动节
        "2026-06-19", "2026-06-20", "2026-06-21",              # 端午节
        "2026-09-25", "2026-09-26", "2026-09-27",              # 中秋节
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
        "2026-10-05", "2026-10-06", "2026-10-07",              # 国庆节
    ],
    2027: [
        "2027-01-01", "2027-01-02", "2027-01-03",              # 元旦
        "2027-02-05", "2027-02-06", "2027-02-07", "2027-02-08",
        "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
        "2027-02-13",                                          # 春节
        "2027-04-03", "2027-04-04", "2027-04-05",              # 清明节
        "2027-05-01", "2027-05-02", "2027-05-03", "2027-05-04",
        "2027-05-05",                                          # 劳动节
        "2027-06-09",                                          # 端午节
        "2027-09-15",                                          # 中秋节
        "2027-10-01", "2027-10-02", "2027-10-03", "2027-10-04",
        "2027-10-05", "2027-10-06", "2027-10-07",              # 国庆节
    ],
}
CN_STAT_WORKDAYS = {
    2026: ["2026-01-04", "2026-02-14", "2026-02-28", "2026-05-09",
           "2026-09-20", "2026-10-10"],                        # 调休上班日
    2027: ["2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26",
           "2027-10-09"],                                      # 调休上班日
}


def day_type(d, user_holidays=(), user_workdays=()):
    """判断日期类型：''=上课日；'周末' / '节假日' / '法定节假日' = 非上课日。
    优先级：教师自定义调休上班日 > 教师自定义节假日 > 法定调休上班日
            > 法定节假日 > 周末
    """
    ds = d.strftime("%Y-%m-%d")
    if ds in set(user_workdays or ()):
        return ""
    if ds in set(user_holidays or ()):
        return "节假日"
    if ds in set(CN_STAT_WORKDAYS.get(d.year, ())):
        return ""
    if ds in set(CN_STAT_HOLIDAYS.get(d.year, ())):
        return "法定节假日"
    if d.weekday() >= 5:
        return "周末"
    return ""
