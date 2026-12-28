# -*- coding: utf-8 -*-
"""人脸识别引擎：Haar 检测 + LBPH 识别

样本保存在 数据/faces/<学号>/*.jpg（120x120 灰度、已直方图均衡）。
服务端启动后按需训练，新增/删除样本后自动重建模型。
"""
import os
import glob
import base64
import threading

try:
    import numpy as np
    import cv2
    _HAS_CV2 = True
except Exception:  # 缺少 OpenCV 时优雅降级
    np = None
    cv2 = None
    _HAS_CV2 = False

FACE_SIZE = (120, 120)

# 教师人脸样本命名空间（与学生学号区分，避免同名冲突）
TEACHER_FACE_PREFIX = "teacher@"


def teacher_face_id(account):
    """教师账号对应的人脸样本 ID（即 数据/faces/ 下的目录名）"""
    return TEACHER_FACE_PREFIX + str(account or "").strip()


def is_teacher_face_id(face_id):
    return str(face_id or "").startswith(TEACHER_FACE_PREFIX)


def teacher_account(face_id):
    """从教师人脸样本 ID 还原教师账号"""
    return str(face_id or "")[len(TEACHER_FACE_PREFIX):]


def available():
    return _HAS_CV2


class FaceEngine:
    def __init__(self, root_dir,
                 verify_dist=None, login_dist=None):
        import config as _cfg
        self.root_dir = root_dir
        self.verify_dist = verify_dist if verify_dist is not None \
            else _cfg.FACE_VERIFY_DIST
        self.login_dist = login_dist if login_dist is not None \
            else _cfg.FACE_LOGIN_DIST
        self._lock = threading.RLock()
        self._cascade = None
        self._model = None
        self._labels = []          # 模型 label -> 学号
        self._dirty = True
        self._count_cache = {}     # student_id -> (目录 mtime, 样本数)
        try:
            os.makedirs(root_dir, exist_ok=True)
        except Exception:
            pass

    # ---------- 基础 ----------
    def _get_cascade(self):
        if self._cascade is None:
            path = os.path.join(cv2.data.haarcascades,
                                "haarcascade_frontalface_default.xml")
            self._cascade = cv2.CascadeClassifier(path)
        return self._cascade

    def _decode(self, frame_b64):
        if isinstance(frame_b64, bytes):
            buf = frame_b64
        else:
            buf = base64.b64decode(frame_b64)
        arr = np.frombuffer(buf, np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)

    def detect_and_crop(self, frame_bgr):
        """检测最大人脸并返回归一化灰度图；无人脸返回 None"""
        if frame_bgr is None:
            return None
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        faces = self._get_cascade().detectMultiScale(
            gray, scaleFactor=1.15, minNeighbors=5, minSize=(80, 80))
        if len(faces) == 0:
            return None
        x, y, w, h = sorted(faces, key=lambda r: r[2] * r[3],
                            reverse=True)[0]
        margin = int(w * 0.12)
        x0, y0 = max(0, x - margin), max(0, y - margin)
        x1 = min(gray.shape[1], x + w + margin)
        y1 = min(gray.shape[0], y + h + margin)
        crop = gray[y0:y1, x0:x1]
        crop = cv2.resize(crop, FACE_SIZE, interpolation=cv2.INTER_AREA)
        return cv2.equalizeHist(crop)

    def _read_gray(self, path):
        """读取灰度样本；用字节流避免中文路径问题"""
        try:
            with open(path, "rb") as f:
                data = f.read()
            arr = np.frombuffer(data, np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        except Exception:
            return None

    def _samples_dir(self, student_id):
        return os.path.join(self.root_dir, str(student_id))

    def count(self, student_id):
        student_id = str(student_id)
        d = self._samples_dir(student_id)
        try:
            mtime = os.path.getmtime(d)
        except OSError:
            mtime = 0
        with self._lock:
            cached = self._count_cache.get(student_id)
            if cached is not None and cached[0] == mtime:
                return cached[1]
            n = len(glob.glob(os.path.join(d, "*.jpg")))
            self._count_cache[student_id] = (mtime, n)
            return n

    def status(self):
        """返回 {学号: 样本数}"""
        result = {}
        try:
            for name in os.listdir(self.root_dir):
                p = os.path.join(self.root_dir, name)
                if os.path.isdir(p):
                    n = self.count(name)
                    if n:
                        result[name] = n
        except Exception:
            pass
        return result

    # ---------- 录入/删除 ----------
    def enroll(self, student_id, frames_b64):
        """采集若干帧并保存样本；返回 (ok, msg, 保存数量)"""
        if not _HAS_CV2:
            return False, "未安装 OpenCV，无法使用人脸功能", 0
        student_id = str(student_id)
        frames_b64 = [f for f in (frames_b64 or []) if f]
        if not frames_b64:
            return False, "没有收到图像", 0
        with self._lock:
            # 重新录入时先清空旧样本
            self.delete(student_id)
            d = self._samples_dir(student_id)
            os.makedirs(d, exist_ok=True)
            saved = 0
            for fb in frames_b64:
                try:
                    img = self._decode(fb)
                    crop = self.detect_and_crop(img)
                except Exception:
                    crop = None
                if crop is None:
                    continue
                path = os.path.join(d, "%d.jpg" % (saved + 1))
                try:
                    # 用字节流写文件：OpenCV 的文件接口在中文路径下会失败
                    ok, buf = cv2.imencode(".jpg", crop,
                                           [cv2.IMWRITE_JPEG_QUALITY, 90])
                    if ok:
                        with open(path, "wb") as f:
                            f.write(buf.tobytes())
                        saved += 1
                except Exception:
                    pass
            self._dirty = True
        if saved == 0:
            return False, "未检测到清晰的人脸，请正对摄像头重试", 0
        return True, "已保存 %d 张人脸样本" % saved, saved

    def delete(self, student_id):
        import shutil
        d = self._samples_dir(student_id)
        if os.path.isdir(d):
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
        with self._lock:
            self._count_cache.pop(str(student_id), None)
            self._dirty = True

    # ---------- 模型 ----------
    def _ensure_model(self):
        """按需重建 LBPH 模型；无样本时模型为 None"""
        with self._lock:
            if not self._dirty:
                return self._model
            self._dirty = False
            self._model = None
            self._labels = []
            images, labels = [], []
            status = self.status()
            for idx, sid in enumerate(sorted(status.keys())):
                files = sorted(glob.glob(os.path.join(self._samples_dir(sid),
                                                      "*.jpg")))
                sid_added = False
                for p in files:
                    img = self._read_gray(p)
                    if img is None:
                        continue
                    if img.shape != (FACE_SIZE[1], FACE_SIZE[0]):
                        img = cv2.resize(img, FACE_SIZE)
                    images.append(img)
                    labels.append(idx)
                    sid_added = True
                if sid_added:
                    self._labels.append(sid)
            if not images:
                return None
            try:
                model = cv2.face.LBPHFaceRecognizer_create(
                    radius=1, neighbors=8, grid_x=8, grid_y=8)
                model.train(images, np.array(labels))
                self._model = model
            except Exception:
                self._model = None
            return self._model

    def _predict(self, crop):
        model = self._ensure_model()
        if model is None:
            return None, 999.0
        try:
            label, dist = model.predict(crop)
        except Exception:
            return None, 999.0
        if 0 <= label < len(self._labels):
            return self._labels[label], float(dist)
        return None, 999.0

    # ---------- 活体检测（防照片/屏幕翻拍） ----------
    def check_liveness(self, frames_b64):
        """比较多帧之间的画面变化，判断是否为真人活动画面。
        返回 (ok, msg, 最大帧差)。帧数不足 2 时不做判断（视为通过）。
        """
        if not _HAS_CV2:
            return True, "", 0.0
        frames_b64 = [f for f in (frames_b64 or []) if f]
        if len(frames_b64) < 2:
            return True, "", 0.0
        import config as _cfg
        grays = []
        for fb in frames_b64[:5]:
            try:
                img = self._decode(fb)
                if img is None:
                    continue
                g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                g = cv2.resize(g, (80, 60), interpolation=cv2.INTER_AREA)
                grays.append(g.astype(np.int16))
            except Exception:
                continue
        if len(grays) < 2:
            return True, "", 0.0
        max_diff = 0.0
        for a, b in zip(grays, grays[1:]):
            diff = float(np.mean(np.abs(a - b)))
            if diff > max_diff:
                max_diff = diff
        threshold = getattr(_cfg, "FACE_LIVENESS_DIFF", 1.2)
        if max_diff < threshold:
            return (False,
                    "检测到画面静止（疑似照片或屏幕翻拍），请本人面对摄像头"
                    "并轻微转头/眨眼后重试", round(max_diff, 2))
        return True, "", round(max_diff, 2)

    # ---------- 识别 ----------
    def verify(self, student_id, frame_b64):
        """核验人脸是否属于该学号（签到/项目身份核验用）"""
        if not _HAS_CV2:
            return {"ok": False, "msg": "未安装 OpenCV，无法使用人脸功能"}
        student_id = str(student_id)
        if self.count(student_id) == 0:
            return {"ok": False, "msg": "尚未录入人脸，请先完成人脸录入"}
        try:
            crop = self.detect_and_crop(self._decode(frame_b64))
        except Exception:
            crop = None
        if crop is None:
            return {"ok": False, "msg": "未检测到人脸，请正对摄像头"}
        pred, dist = self._predict(crop)
        if pred is None:
            return {"ok": False, "msg": "人脸库为空，请先录入人脸"}
        if pred == student_id and dist <= self.verify_dist:
            return {"ok": True, "msg": "人脸核验通过", "distance": round(dist, 1)}
        return {"ok": False,
                "msg": "人脸与本人不符（距离 %.0f / 阈值 %.0f），请正对镜头重试"
                       % (dist, self.verify_dist),
                "distance": round(dist, 1)}

    def identify(self, frame_b64):
        """在全体已录入学生中识别，用于刷脸登录"""
        if not _HAS_CV2:
            return {"ok": False, "msg": "未安装 OpenCV，无法使用人脸功能"}
        try:
            crop = self.detect_and_crop(self._decode(frame_b64))
        except Exception:
            crop = None
        if crop is None:
            return {"ok": False, "msg": "未检测到人脸，请正对摄像头"}
        pred, dist = self._predict(crop)
        if pred is None:
            return {"ok": False, "msg": "人脸库为空，请先录入人脸"}
        if dist > self.login_dist:
            return {"ok": False,
                    "msg": "未能识别（距离 %.0f / 阈值 %.0f），可稍等再试或手动登录"
                           % (dist, self.login_dist),
                    "distance": round(dist, 1)}
        return {"ok": True, "msg": "识别成功", "student_id": pred,
                "distance": round(dist, 1)}

    def photo_b64(self, student_id):
        """返回该学生的一张样本照片（base64 JPEG），用于教师端头像展示"""
        files = sorted(glob.glob(os.path.join(self._samples_dir(student_id),
                                              "*.jpg")))
        if not files:
            return None
        try:
            with open(files[0], "rb") as f:
                return base64.b64encode(f.read()).decode("ascii")
        except Exception:
            return None
