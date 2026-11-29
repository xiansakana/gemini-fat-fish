#!/usr/bin/env python3
"""Gemini 娘服务器资源监控页：独立端口、带 token、自动刷新。

挂在 http://<服务器IP>:8771/?token=xxx 上，展示整机 CPU / 负载、内存、
磁盘、网络收发，systemd 服务与 Docker 容器状态，以及按 CPU / 内存排序的
进程 Top。只用 Python 标准库，指标直接读 /proc（Linux）；非 Linux 环境下
自动降级为空值，方便本地开发调试，不会崩。
"""

from __future__ import annotations

import glob
import hmac
import json
import os
import platform
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("FISH_ROOT") or (
    os.path.dirname(SCRIPT_DIR) if os.path.basename(SCRIPT_DIR) == "deploy" else SCRIPT_DIR
)


def load_env(path: str) -> dict[str, str]:
    data: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                data[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return data


ENV = load_env(os.path.join(ROOT, ".env"))
# 优先用独立 token；没设则回退到日志页 token，省得再生成一次。
TOKEN = (
    os.environ.get("MONITOR_TOKEN")
    or ENV.get("MONITOR_TOKEN")
    or ENV.get("LOGVIEW_TOKEN")
    or ""
)
PORT = int(os.environ.get("MONITOR_PORT") or ENV.get("MONITOR_PORT") or "8771")
HOST = os.environ.get("MONITOR_HOST") or ENV.get("MONITOR_HOST") or "0.0.0.0"
IS_LINUX = os.path.isdir("/proc")

# 关键服务：本机在跑的都在里面；不在的会显示 inactive，方便一眼看出缺哪个。
KEY_UNITS = [
    "gemini-fish",
    "gemini-fish-qq",
    "gemini-fish-logview",
    "gemini-fish-monitor",
    "gemini-fish-update.timer",
    "ssh",
    "cron",
    "chronyd",
    "docker",
    "sslh",
    "sing-box",
]

# 伪文件系统，别拿它们算磁盘占用。
SKIP_FS = {
    "tmpfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2", "devpts",
    "securityfs", "pstore", "bpf", "tracefs", "debugfs", "hugetlbfs",
    "mqueue", "fusectl", "configfs", "binfmt_misc", "overlay", "squashfs",
    "autofs", "ramfs", "efivarfs",
}


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def run(cmd: list[str], timeout: int = 6) -> str:
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout + done.stderr).decode("utf-8", "replace")


def pct(used: int, total: int) -> float:
    return round(used * 100.0 / total, 1) if total else 0.0


# ------------------------------ 采集 ------------------------------

def cpu_snapshot() -> tuple[int, int] | None:
    """返回 (idle, total) jiffies；两次采样之差算 CPU 使用率。"""
    first = read_text("/proc/stat").splitlines()
    if not first:
        return None
    fields = first[0].split()
    if not fields or fields[0] != "cpu":
        return None
    nums = [int(x) for x in fields[1:] if x.isdigit()]
    if len(nums) < 5:
        return None
    idle = nums[3] + nums[4]  # idle + iowait
    return idle, sum(nums)


def cpu_model() -> str:
    for line in read_text("/proc/cpuinfo").splitlines():
        if line.lower().startswith("model name"):
            return line.split(":", 1)[1].strip()
    return ""


def load_avg() -> dict:
    parts = read_text("/proc/loadavg").split()
    try:
        return {
            "m1": float(parts[0]),
            "m5": float(parts[1]),
            "m15": float(parts[2]),
        }
    except (ValueError, IndexError):
        return {"m1": 0.0, "m5": 0.0, "m15": 0.0}


def memory_info() -> dict:
    vals: dict[str, int] = {}
    for line in read_text("/proc/meminfo").splitlines():
        if ":" in line:
            key, raw = line.split(":", 1)
            bits = raw.split()
            if bits and bits[0].isdigit():
                vals[key] = int(bits[0])
    # /proc/meminfo 的单位是 kB，统一转成字节，跟磁盘/网络指标保持一致
    total = vals.get("MemTotal", 0) * 1024
    available = vals.get("MemAvailable", vals.get("MemFree", 0)) * 1024
    used = max(0, total - available)
    swap_total = vals.get("SwapTotal", 0) * 1024
    swap_used = (vals.get("SwapTotal", 0) - vals.get("SwapFree", 0)) * 1024
    return {
        "total": total,
        "used": used,
        "available": available,
        "cached": vals.get("Cached", 0) * 1024,
        "buffers": vals.get("Buffers", 0) * 1024,
        "percent": pct(used, total),
        "swap_total": swap_total,
        "swap_used": swap_used,
        "swap_percent": pct(swap_used, swap_total),
    }


def disk_info() -> list[dict]:
    out: list[dict] = []
    if IS_LINUX:
        seen: set[str] = set()
        for line in read_text("/proc/mounts").splitlines():
            fields = line.split()
            if len(fields) < 3:
                continue
            dev, mount, fstype = fields[0], fields[1], fields[2]
            if fstype in SKIP_FS or dev in seen:
                continue
            # 伪文件系统挂点（/proc、/sys、/run/credentials、/dev）没有磁盘占用意义
            if mount.startswith(("/proc/", "/sys/", "/run/credentials/", "/dev/")):
                continue
            if not os.path.isdir(mount):
                continue
            try:
                usage = shutil.disk_usage(mount)
            except OSError:
                continue
            seen.add(dev)
            out.append({
                "device": dev,
                "mount": mount,
                "fs": fstype,
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "percent": pct(usage.used, usage.total),
            })
        out.sort(key=lambda item: (item["mount"] != "/", item["mount"]))
    else:
        mount = os.path.abspath(os.sep)
        usage = shutil.disk_usage(mount)
        out.append({
            "device": mount, "mount": mount, "fs": "-",
            "total": usage.total, "used": usage.used, "free": usage.free,
            "percent": pct(usage.used, usage.total),
        })
    return out[:10]


def network_info() -> list[dict]:
    lines = read_text("/proc/net/dev").splitlines()[2:]
    out: list[dict] = []
    for line in lines:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        nums = rest.split()
        if len(nums) < 9:
            continue
        try:
            out.append({"iface": name.strip(), "rx": int(nums[0]), "tx": int(nums[8])})
        except ValueError:
            continue
    return out


def system_info() -> dict:
    uptime = 0.0
    up = read_text("/proc/uptime").split()
    if up:
        try:
            uptime = float(up[0])
        except ValueError:
            pass
    os_name = ""
    for line in read_text("/etc/os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            os_name = line.split("=", 1)[1].strip().strip('"')
            break
    return {
        "hostname": platform.node(),
        "os": os_name or platform.platform(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "uptime": int(uptime),
        "cpu_model": cpu_model(),
        "cores": os.cpu_count() or 1,
        "python": platform.python_version(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "linux": IS_LINUX,
    }


def services_info() -> dict:
    states: dict[str, str] = {}
    for unit in KEY_UNITS:
        text = run(["systemctl", "is-active", unit], 5).strip()
        lines = [line for line in text.splitlines() if line.strip()]
        states[unit] = lines[0].strip() if lines else "unknown"

    running: list[dict] = []
    text = run(
        ["systemctl", "list-units", "--type=service", "--state=running", "--no-pager", "--plain"],
        8,
    )
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 4 and fields[0].endswith(".service"):
            running.append({
                "name": fields[0][:-8],
                "load": fields[1],
                "active": fields[2],
                "sub": fields[3],
                "desc": " ".join(fields[4:])[:120],
            })
    return {"key": states, "running": running[:80]}


def containers_info() -> list[dict]:
    out: list[dict] = []
    text = run(["docker", "ps", "--format", "{{.Names}}|{{.Status}}|{{.Image}}"], 8)
    for line in text.splitlines():
        fields = line.split("|")
        if len(fields) >= 2:
            out.append({
                "name": fields[0],
                "status": fields[1],
                "image": fields[2] if len(fields) > 2 else "",
            })
    return out


def proc_snapshot() -> dict[str, dict]:
    """扫 /proc 取每个进程的 CPU 累计 jiffies 和 RSS(kB)。"""
    procs: dict[str, dict] = {}
    for entry in glob.glob("/proc/[0-9]*"):
        pid = os.path.basename(entry)
        try:
            stat = read_text(os.path.join(entry, "stat")).strip()
            left, right = stat.find("("), stat.rfind(")")
            if left < 0 or right < 0:
                continue
            name = stat[left + 1:right]
            fields = stat[right + 2:].split()
            if len(fields) < 13:
                continue
            state, ppid = fields[0], fields[1]
            ticks = int(fields[11]) + int(fields[12])
            rss = 0
            for line in read_text(os.path.join(entry, "status")).splitlines():
                if line.startswith("VmRSS:"):
                    bits = line.split()
                    if len(bits) >= 2:
                        rss = int(bits[1])
                    break
            procs[pid] = {"name": name, "state": state, "ppid": ppid, "ticks": ticks, "rss": rss}
        except (OSError, ValueError, IndexError):
            continue
    return procs


# 采样状态只由 metrics_snapshot 在锁内读写，避免并发请求互相踩。
_lock = threading.Lock()
_prev_cpu: tuple[int, int] | None = None
_prev_procs: dict[str, dict] = {}
_prev_t = 0.0


def metrics_snapshot() -> dict:
    global _prev_cpu, _prev_procs, _prev_t
    with _lock:
        now_cpu = cpu_snapshot()
        now_procs = proc_snapshot()
        now = time.monotonic()
        old_cpu, old_procs, old_t = _prev_cpu, _prev_procs, _prev_t
        _prev_cpu, _prev_procs, _prev_t = now_cpu, now_procs, now
        dt = now - old_t

        cpu_usage = 0.0
        if now_cpu and old_cpu and dt > 0:
            total_delta = now_cpu[1] - old_cpu[1]
            idle_delta = now_cpu[0] - old_cpu[0]
            if total_delta > 0:
                cpu_usage = round(
                    max(0.0, min(100.0, (1 - idle_delta / total_delta) * 100)), 1
                )

        try:
            hz = os.sysconf("SC_CLK_TCK") or 100
        except (AttributeError, ValueError, OSError):
            hz = 100

        processes: list[dict] = []
        for pid, info in now_procs.items():
            old = old_procs.get(pid)
            usage = 0.0
            if old and dt > 0:
                ticks = info["ticks"] - old["ticks"]
                if ticks > 0:
                    usage = min(100.0, ticks / hz / dt * 100)
            processes.append({
                "pid": int(pid),
                "name": info["name"],
                "state": info["state"],
                "ppid": int(info["ppid"]) if info["ppid"].isdigit() else 0,
                "cpu": round(usage, 1),
                "rss": info["rss"],
            })

    by_cpu = sorted(processes, key=lambda p: p["cpu"], reverse=True)[:8]
    by_mem = sorted(processes, key=lambda p: p["rss"], reverse=True)[:8]
    return {
        "ok": True,
        "system": system_info(),
        "cpu": {
            "usage": cpu_usage,
            "load": load_avg(),
        },
        "memory": memory_info(),
        "disks": disk_info(),
        "network": network_info(),
        "services": services_info(),
        "containers": containers_info(),
        "processes": {"by_cpu": by_cpu, "by_mem": by_mem, "count": len(processes)},
        "at": time.time(),
    }


# ------------------------------ 页面 ------------------------------

LOGIN = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>服务器监控 · 登录</title>
<style>
body{margin:0;background:#12141a;color:#d7dbe5;font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.login{max-width:400px;margin:18vh auto;padding:24px;background:#171a22;border:1px solid #242835;border-radius:10px}
h2{margin:0 0 12px;font-size:16px}p{color:#7f8798;font-size:12.5px}
code{color:#a99bf7}
input,button{width:100%;margin-top:10px;padding:8px 10px;background:#12141a;color:#d7dbe5;border:1px solid #242835;border-radius:6px}
button{cursor:pointer}button:hover{border-color:#8b7cf6}
</style></head><body>
<form class="login" method="get" action="/">
  <h2>服务器资源监控</h2>
  <p>需要访问令牌。在服务器 .env 里看 <code>MONITOR_TOKEN</code>（没设则同 <code>LOGVIEW_TOKEN</code>），或者带 <code>?token=</code> 打开一次即可记住。</p>
  <input type="password" name="token" placeholder="访问令牌" autofocus>
  <button type="submit">进入</button>
</form>
</body></html>
"""

PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>服务器资源监控</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#12141a;color:#d7dbe5;font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{display:flex;flex-wrap:wrap;align-items:center;gap:12px;padding:14px 20px;background:#171a22;border-bottom:1px solid #242835;position:sticky;top:0;z-index:2}
.title{font-size:16px;font-weight:600}.host{color:#8b7cf6;font-size:13px;font-weight:400;margin-left:6px}
.meta{color:#7f8798;font-size:12.5px;margin-left:auto}
.ctrl{display:flex;align-items:center;gap:8px;font-size:12.5px;color:#7f8798}
.ctrl select,.ctrl button{background:#12141a;color:#d7dbe5;border:1px solid #242835;border-radius:6px;padding:5px 8px;font-size:12.5px}
.ctrl button{cursor:pointer}.ctrl button:hover{border-color:#8b7cf6}
main{padding:18px 20px;max-width:1500px;margin:0 auto}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin-bottom:14px}
.card{background:#171a22;border:1px solid #242835;border-radius:10px;padding:14px 16px}
.card .label{color:#7f8798;font-size:12.5px}
.card .big{font-size:25px;font-weight:650;margin:6px 0 2px;font-variant-numeric:tabular-nums}
.card .sub{color:#7f8798;font-size:12px;line-height:1.7}
.bar{height:6px;background:#242835;border-radius:4px;overflow:hidden;margin:8px 0 4px}
.bar>i{display:block;height:100%;border-radius:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:12px;margin-bottom:14px}
.panel{background:#171a22;border:1px solid #242835;border-radius:10px;padding:14px 16px;min-width:0}
.panel h3{margin:0 0 12px;font-size:14px;font-weight:600;color:#c8cede}
.panel h3 small{font-weight:400;color:#7f8798;font-size:12px}
.row{display:flex;justify-content:space-between;gap:10px;padding:5px 0;border-bottom:1px dashed #242835;font-size:12.5px}
.row:last-child{border-bottom:0}
.row .k{color:#9aa3b5;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .v{color:#d7dbe5;white-space:nowrap;font-variant-numeric:tabular-nums}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:7px;vertical-align:1px}
.g{background:#4ade80}.y{background:#fbbf24}.r{background:#f87171}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{text-align:left;padding:5px 6px;border-bottom:1px solid #242835;font-variant-numeric:tabular-nums}
th{color:#7f8798;font-weight:500}
td.num,th.num{text-align:right}
.scroll{max-height:330px;overflow:auto}
.warn{margin:14px 20px 0;padding:10px 14px;border:1px solid #7f5a1f;background:#2a2415;border-radius:8px;color:#fbbf24;font-size:12.5px}
footer{padding:6px 20px 24px;color:#5d6575;font-size:11.5px;text-align:center}
</style></head><body>
<header>
  <div class="title">服务器资源监控<span class="host" id="host"></span></div>
  <div class="meta"><span id="os"></span> · <span id="clock"></span></div>
  <div class="ctrl">
    <label><input type="checkbox" id="auto" checked> 自动</label>
    <select id="interval">
      <option value="1000">1 秒</option>
      <option value="3000" selected>3 秒</option>
      <option value="5000">5 秒</option>
      <option value="10000">10 秒</option>
    </select>
    <button id="refresh">刷新</button>
  </div>
</header>
<div class="warn" id="warn" hidden></div>
<main>
  <section class="cards" id="cards"></section>
  <section class="grid">
    <div class="panel"><h3>网络流量 <small>（速率按相邻两次刷新计算）</small></h3><div id="net"></div></div>
    <div class="panel"><h3>关键服务</h3><div id="key-services"></div></div>
  </section>
  <section class="grid">
    <div class="panel"><h3>运行中的服务 <small id="svc-count"></small></h3><div id="services" class="scroll"></div></div>
    <div class="panel"><h3>Docker 容器</h3><div id="containers" class="scroll"></div></div>
  </section>
  <section class="grid">
    <div class="panel"><h3>进程 Top · CPU <small>（瞬时，首次采样为 0）</small></h3><div id="proc-cpu"></div></div>
    <div class="panel"><h3>进程 Top · 内存</h3><div id="proc-mem"></div></div>
  </section>
</main>
<footer>数据来自 /proc、systemctl 与 docker，每 3 秒自动刷新 · Gemini Fish monitor</footer>
<script>
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtBytes = n => {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  const u = ['KB','MB','GB','TB'];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n >= 100 ? 0 : 1) + ' ' + u[i];
};
const fmtUptime = s => {
  s = Math.floor(s || 0);
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return (d ? d + ' 天 ' : '') + h + ' 小时 ' + m + ' 分';
};
function bar(p) {
  p = Math.max(0, Math.min(100, Number(p) || 0));
  const c = p >= 85 ? '#f87171' : p >= 60 ? '#fbbf24' : '#4ade80';
  return '<div class="bar"><i style="width:' + p.toFixed(1) + '%;background:' + c + '"></i></div>';
}
function card(label, big, sub) {
  return '<div class="card"><div class="label">' + esc(label) + '</div><div class="big">' + esc(big) + '</div><div class="sub">' + sub + '</div></div>';
}
function dot(s) {
  s = String(s || '');
  const c = (s === 'active' || s.indexOf('Up') === 0) ? 'g' : (s === 'activating' || s.indexOf('starting') >= 0) ? 'y' : 'r';
  return '<i class="dot ' + c + '"></i>';
}
function renderCards(d) {
  const s = d.system || {}, c = d.cpu || {}, m = d.memory || {}, load = c.load || {};
  $('host').textContent = s.hostname || '';
  $('os').textContent = [s.os, s.kernel, s.arch].filter(Boolean).join(' · ');
  $('clock').textContent = s.time || '';
  if (!s.linux) {
    $('warn').hidden = false;
    $('warn').textContent = '当前不是 Linux：/proc 指标不可用，显示的是降级数据。';
  } else {
    $('warn').hidden = true;
  }
  let html = '';
  html += card('CPU 使用率', (c.usage || 0).toFixed(1) + '%',
    bar(c.usage) + '负载 ' + (load.m1 || 0).toFixed(2) + ' / ' + (load.m5 || 0).toFixed(2) + ' / ' + (load.m15 || 0).toFixed(2) + '（1/5/15 分钟）<br>' + esc(s.cpu_model || '-') + ' · ' + esc(s.cores || '?') + ' 核');
  html += card('内存', (m.percent || 0).toFixed(1) + '%',
    bar(m.percent) + '已用 ' + fmtBytes(m.used) + ' / ' + fmtBytes(m.total) + '<br>可用 ' + fmtBytes(m.available) + ' · 缓存 ' + fmtBytes(m.cached) + '<br>Swap ' + fmtBytes(m.swap_used) + ' / ' + fmtBytes(m.swap_total));
  (d.disks || []).forEach(function (dk) {
    html += card('磁盘 ' + dk.mount, (dk.percent || 0).toFixed(1) + '%',
      bar(dk.percent) + '已用 ' + fmtBytes(dk.used) + ' / ' + fmtBytes(dk.total) + '<br>' + esc(dk.fs) + ' · ' + esc(dk.device));
  });
  html += card('运行时间', fmtUptime(s.uptime),
    '主机名 ' + esc(s.hostname || '-') + '<br>Python ' + esc(s.python || '-') + ' · 进程 ' + esc((d.processes || {}).count || 0));
  $('cards').innerHTML = html;
}
let lastNet = null, lastNetT = 0;
function renderNet(d) {
  const now = Date.now();
  let html = '';
  (d.network || []).forEach(function (n) {
    let rx = '—', tx = '—';
    const prev = lastNet && lastNet[n.iface];
    if (prev && now > lastNetT) {
      const sec = (now - lastNetT) / 1000;
      rx = fmtBytes(Math.max(0, n.rx - prev.rx) / sec) + '/s';
      tx = fmtBytes(Math.max(0, n.tx - prev.tx) / sec) + '/s';
    }
    html += '<div class="row"><span class="k">' + esc(n.iface) + '</span><span class="v">↓ ' + rx + ' · ↑ ' + tx + '</span></div>';
    html += '<div class="row"><span class="k" style="padding-left:12px;color:#5d6575">累计收 / 发</span><span class="v">' + fmtBytes(n.rx) + ' / ' + fmtBytes(n.tx) + '</span></div>';
  });
  $('net').innerHTML = html || '<div class="row"><span class="k">无网络接口数据</span></div>';
  lastNet = {};
  (d.network || []).forEach(function (n) { lastNet[n.iface] = {rx:n.rx, tx:n.tx}; });
  lastNetT = now;
}
function renderServices(d) {
  const svc = d.services || {};
  let key = '';
  Object.keys(svc.key || {}).forEach(function (u) {
    const st = svc.key[u];
    key += '<div class="row"><span class="k">' + dot(st) + esc(u) + '</span><span class="v">' + esc(st) + '</span></div>';
  });
  $('key-services').innerHTML = key || '<div class="row"><span class="k">无</span></div>';
  const running = svc.running || [];
  $('svc-count').textContent = '(' + running.length + ')';
  $('services').innerHTML = running.map(function (x) {
    return '<div class="row"><span class="k">' + dot(x.sub) + esc(x.name) + '</span><span class="v">' + esc(x.desc || x.sub) + '</span></div>';
  }).join('') || '<div class="row"><span class="k">无法读取（非 systemd 系统？）</span></div>';
  $('containers').innerHTML = (d.containers || []).map(function (x) {
    return '<div class="row"><span class="k">' + dot(x.status) + esc(x.name) + '</span><span class="v">' + esc(x.status) + '</span></div>';
  }).join('') || '<div class="row"><span class="k">无运行中的容器</span></div>';
}
function procTable(list) {
  if (!list || !list.length) return '<div class="row"><span class="k">无数据</span></div>';
  let h = '<table><thead><tr><th>PID</th><th>名称</th><th>状态</th><th class="num">CPU%</th><th class="num">内存</th></tr></thead><tbody>';
  list.forEach(function (p) {
    h += '<tr><td>' + esc(p.pid) + '</td><td>' + esc(p.name) + '</td><td>' + esc(p.state) + '</td><td class="num">' + (p.cpu || 0).toFixed(1) + '</td><td class="num">' + fmtBytes(p.rss * 1024) + '</td></tr>';
  });
  return h + '</tbody></table>';
}
async function load() {
  try {
    const res = await fetch('/api/metrics', {cache: 'no-store'});
    const d = await res.json();
    if (!d.ok) throw new Error(d.error || 'bad response');
    renderCards(d);
    renderNet(d);
    renderServices(d);
    $('proc-cpu').innerHTML = procTable((d.processes || {}).by_cpu);
    $('proc-mem').innerHTML = procTable((d.processes || {}).by_mem);
  } catch (e) {
    $('warn').hidden = false;
    $('warn').textContent = '刷新失败：' + e.message;
  }
}
let timer = null;
function setupTimer() {
  if (timer) { clearInterval(timer); timer = null; }
  if ($('auto').checked) timer = setInterval(load, Number($('interval').value));
}
$('auto').addEventListener('change', setupTimer);
$('interval').addEventListener('change', setupTimer);
$('refresh').addEventListener('click', load);
setupTimer();
load();
</script>
</body></html>
"""


def auth_ok(value: str) -> bool:
    return bool(TOKEN) and hmac.compare_digest(str(value), TOKEN)


class Handler(BaseHTTPRequestHandler):
    server_version = "fish-monitor/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _send(self, body: bytes, status: int = 200, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookie(self) -> str:
        # cookie 名用 mf，避免与日志页的 lv 在同一 host 下互相覆盖（cookie 不分端口）。
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                if key.strip() == "mf":
                    return value.strip()
        return ""

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/healthz":
            self._json({"ok": True})
            return

        if parsed.path == "/":
            token = (query.get("token") or [""])[0]
            if auth_ok(token):
                cookie = f"mf={TOKEN}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                self._send(PAGE.encode("utf-8"), headers={"Set-Cookie": cookie})
                return
            if auth_ok(self._cookie()):
                self._send(PAGE.encode("utf-8"))
                return
            self._send(LOGIN.encode("utf-8"), status=401)
            return

        if not (auth_ok(self._cookie()) or auth_ok((query.get("token") or [""])[0])):
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return

        if parsed.path == "/api/metrics":
            try:
                self._json(metrics_snapshot())
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            return

        self._json({"ok": False, "error": "not found"}, 404)


def main() -> None:
    if not TOKEN:
        raise SystemExit("缺少 MONITOR_TOKEN（或 LOGVIEW_TOKEN），先在 .env 里设置")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"资源监控页已启动：http://{HOST}:{PORT}/?token={TOKEN}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
