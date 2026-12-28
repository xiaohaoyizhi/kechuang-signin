# -*- coding: utf-8 -*-
"""通信协议：4 字节大端长度前缀 + JSON 负载"""
import json
import struct
import socket
import time

LEN_FORMAT = ">I"           # 无符号 32 位大端
LEN_SIZE = struct.calcsize(LEN_FORMAT)
MAX_MSG = 32 * 1024 * 1024  # 单条消息上限 32MB（屏幕截图可能较大）


def encode_msg(obj):
    """把消息编码为带长度前缀的完整字节串（便于一次编码、多次发送）"""
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return struct.pack(LEN_FORMAT, len(data)) + data


def send_msg(sock, obj):
    """发送一条 JSON 消息，失败抛出异常"""
    sock.sendall(encode_msg(obj))


def recv_exact(sock, n):
    """从 sock 精确读取 n 字节，连接关闭返回 b''"""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def recv_msg(sock):
    """接收一条消息，返回 dict；连接正常关闭返回 None"""
    header = recv_exact(sock, LEN_SIZE)
    if len(header) < LEN_SIZE:
        return None
    (length,) = struct.unpack(LEN_FORMAT, header)
    if length <= 0 or length > MAX_MSG:
        raise ValueError("非法消息长度: %d" % length)
    body = recv_exact(sock, length)
    if len(body) < length:
        return None
    return json.loads(body.decode("utf-8"))


def discover_servers(magic, port, timeout=2.0):
    """UDP 广播搜索局域网内的签到服务器，返回 [(IP, 端口)]（去重）
    port 可以是单个端口或端口列表（逐个广播）"""
    ports = port if isinstance(port, (list, tuple)) else [port]
    results = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.5)
        for p in ports:
            sock.sendto(magic.encode("utf-8"), ("255.255.255.255", p))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(512)
            except socket.timeout:
                continue
            try:
                obj = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if obj.get("service") == "signin":
                item = (addr[0], int(obj.get("port", 9527)))
                if item not in results:
                    results.append(item)
    except Exception:
        pass
    finally:
        sock.close()
    return results


def get_local_ips():
    """枚举本机所有可用 IPv4 地址，内网地址优先"""
    ips = []
    try:
        hostname = socket.gethostname()
        infos = socket.getaddrinfo(hostname, None, socket.AF_INET)
        for info in infos:
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    # 常用内网段排序靠前
    def _rank(ip):
        for prefix in ("192.168.", "10.", "172."):
            if ip.startswith(prefix):
                return 0
        return 1
    ips.sort(key=_rank)
    return ips
