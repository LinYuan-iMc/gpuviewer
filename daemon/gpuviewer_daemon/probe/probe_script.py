#!/usr/bin/env python3
"""GPUViewer 探针：自包含、纯标准库、兼容 Python 3.6。输出一个 JSON 快照。

所有读取函数带 base 参数（默认 "/proc"），tests/fixtures/proc 提供同名样本文件。
nvidia-smi 相关函数优先读 <base>/nvidia-smi-*.txt（测试用），否则执行真实命令。
"""
import base64
import contextlib
import ctypes
import json
import os
import subprocess
import sys
import threading
import time

PSEUDO_FS = {"proc", "sysfs", "devtmpfs", "tmpfs", "devpts", "securityfs",
             "cgroup2", "cgroup", "overlay", "squashfs", "bpf", "tracefs",
             "fusectl", "pstore", "binfmt_misc", "hugetlbfs", "mqueue",
             "debugfs", "configfs", "efivarfs", "ramfs", "nsfs", "autofs",
             "rpc_pipefs", "sunrpc", "fuse", "iso9660", "udf", "erofs"}
PSEUDO_PREFIX = ("/snap", "/boot/efi", "/run/", "/sys/", "/proc/", "/dev/")
# /run/ 前缀整体过滤：systemd credentials 等运行时挂载无监控价值


def _read(path):
    with open(path) as f:
        return f.read()


def _read_first(path_list):
    for p in path_list:
        try:
            return _read(p)
        except (IOError, OSError):
            continue
    return ""


# ---------- 主机 ----------
def read_host(base="/proc"):
    try:
        uname = os.uname()
        hostname, kernel = uname.nodename, uname.release
    except AttributeError:                      # 非 POSIX（仅测试环境）
        hostname, kernel = "", ""
    os_release = ""
    text = _read_first([base + "/os-release", "/etc/os-release"])
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            os_release = line.split("=", 1)[1].strip('"')
            break
    uptime = 0.0
    text = _read(base + "/uptime")
    if text:
        uptime = float(text.split()[0])
    return {"hostname": hostname, "os_release": os_release,
            "kernel": kernel, "uptime_s": uptime}


# ---------- CPU ----------
def _parse_stat(text):
    total, cores = None, []
    for line in text.splitlines():
        parts = line.split()
        if line.startswith("cpu "):
            total = [int(x) for x in parts[1:]]
        elif line.startswith("cpu") and parts:
            cores.append([int(x) for x in parts[1:]])
    return total, cores


def _pct(a, b):
    if not a or not b:
        return 0.0
    idle_a = a[3] + (a[4] if len(a) > 4 else 0)
    idle_b = b[3] + (b[4] if len(b) > 4 else 0)
    dt = sum(b) - sum(a)
    di = idle_b - idle_a
    if dt <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (dt - di) * 100.0 / dt)), 1)


def read_cpu(base="/proc", interval=0.2):
    total_a, cores_a = _parse_stat(_read(base + "/stat"))
    time.sleep(interval)
    total_b, cores_b = _parse_stat(_read(base + "/stat"))
    la = [float(x) for x in _read(base + "/loadavg").split()[:3]]
    return {"cores": len(cores_a), "utilization_total": _pct(total_a, total_b),
            "utilization_per_core": [_pct(a, b) for a, b in zip(cores_a, cores_b)],
            "load1": la[0], "load5": la[1], "load15": la[2]}


# ---------- 内存 ----------
def read_mem(base="/proc"):
    info = {}
    for line in _read(base + "/meminfo").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        info[k] = int(v.strip().split()[0]) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    return {"total": total, "used": max(0, total - avail), "available": avail,
            "cached": info.get("Cached", 0) + info.get("Buffers", 0),
            "swap_total": info.get("SwapTotal", 0),
            "swap_used": max(0, info.get("SwapTotal", 0) - info.get("SwapFree", 0))}


# ---------- 磁盘 ----------
def _disks_from_lines(lines, statvfs_fn, stat_fn=None):
    if stat_fn is None:
        stat_fn = os.stat
    seen, seen_dev, out = set(), set(), []
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mount, fstype = parts[0], parts[1], parts[2]
        if fstype in PSEUDO_FS or mount.startswith(PSEUDO_PREFIX):
            continue
        if (dev, mount) in seen:
            continue
        seen.add((dev, mount))
        try:
            st = statvfs_fn(mount)
        except (IOError, OSError):
            continue
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        pct = round(used * 100.0 / (used + avail), 1) if (used + avail) > 0 else 0.0
        # 同一文件系统的重复挂载（bind mount 等）内核里 st_dev 相同 → 去重保首
        try:
            fsid = stat_fn(mount).st_dev
        except (IOError, OSError):
            fsid = None
        if fsid is not None:
            if fsid in seen_dev:
                continue
            seen_dev.add(fsid)
        out.append({"mount": mount, "total": total, "used": used,
                    "avail": avail, "pct": pct})
    return out


def read_disks(base="/proc"):
    return _disks_from_lines(_read(base + "/mounts").splitlines(), os.statvfs)


# ---------- 网络 ----------
def read_net(base="/proc"):
    out = []
    for line in _read(base + "/net/dev").splitlines()[2:]:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        base_name = name.split("@")[0]            # veth1234@if2 → veth1234
        if base_name == "lo" or base_name.startswith(
                ("veth", "docker", "br-", "virbr", "flannel", "tunl")):
            continue
        f = rest.split()
        out.append({"name": name, "rx_bytes": int(f[0]), "tx_bytes": int(f[8])})
    return out


# ---------- GPU ----------
GPU_QUERY = ("index,name,uuid,utilization.gpu,utilization.memory,memory.used,"
             "memory.total,temperature.gpu,power.draw,power.limit,fan.speed")


# ---------- NVML：驱动自带的 C 库，ctypes 直调（纯标准库，被监控机不需要装任何包）----------
# 为什么不用 nvidia-smi：它是 NVML 的命令行外壳，每次调用要起进程、初始化、枚举、格式化；
# 负载高的机器上一次 --query-gpu 实测 1.4~1.6s、pmon 2~3s，而同样 8 张卡的指标直接问
# NVML 只要 40~120ms（nvitop 就是这么做的）。代价是每次探针新进程要付一次 nvmlInit
# （负载高时 0.4~0.9s）。库找不到或初始化失败时退回 nvidia-smi 路径。
_NVML_LIBS = ("libnvidia-ml.so.1", "libnvidia-ml.so", "nvidia-ml.dll")
_NVML_TEMPERATURE_GPU = 0
_NVML_VALUE_NOT_AVAILABLE = (1 << 64) - 1      # WDDM 下 usedGpuMemory 的占位值
_NVML_LIB = None                               # 进程内缓存：常驻 worker 只初始化一次
_NVML_TRIED = False


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMem(ctypes.Structure):               # v1：used 把驱动预留也算进去
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class _NvmlMemV2(ctypes.Structure):              # v2：reserved 单列（nvidia-smi 用的就是它）
    _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong),
                ("reserved", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


def _nvml_meminfo(lib, h):
    """(used, total) MiB。优先 v2：v1 的 used 把驱动预留（L40 每卡 611 MiB，ECC/页表/固件）
    算进"已用"，空闲卡会显示占用了 0.6G 却没有任何进程；v2 的 used 与 nvidia-smi 一致。"""
    fn = getattr(lib, "nvmlDeviceGetMemoryInfo_v2", None)
    if fn is not None:
        m = _NvmlMemV2()
        m.version = ctypes.sizeof(_NvmlMemV2) | (2 << 24)
        if fn(h, ctypes.byref(m)) == 0:
            return m.used / 1048576.0, m.total / 1048576.0
    m = _NvmlMem()
    if lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) != 0:
        return None, None
    return m.used / 1048576.0, m.total / 1048576.0


class _NvmlProcInfo(ctypes.Structure):          # v1 布局：pid + 显存字节
    _fields_ = [("pid", ctypes.c_uint), ("usedGpuMemory", ctypes.c_ulonglong)]


def _nvml_load():
    """加载 NVML 并初始化；任何失败返回 None（调用方退回 nvidia-smi）。
    进程内只尝试一次：常驻 worker 模式下初始化一次反复使用（负载高时 init 要 0.8s，
    是单次探针最大的固定开销）；失败也不重试——worker 由 daemon 重启即可恢复。"""
    global _NVML_LIB, _NVML_TRIED
    if _NVML_TRIED:
        return _NVML_LIB
    _NVML_TRIED = True
    for name in _NVML_LIBS:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        try:
            if lib.nvmlInit() == 0:
                _NVML_LIB = lib
        except Exception:                       # noqa: BLE001
            pass
        return _NVML_LIB
    return None


def _nvml_ok(ret):
    return ret == 0


def _nvml_str(lib, fn, handle, size=96):
    buf = ctypes.create_string_buffer(size)
    try:
        return fn(handle, buf, ctypes.c_uint(size)) == 0 and buf.value.decode("utf-8", "replace")
    except Exception:                           # noqa: BLE001
        return ""


def nvml_gpus(lib):
    """与 read_gpus 同构：index/name uuid/利用率/显存/温度/功耗/风扇。"""
    count = ctypes.c_uint(0)
    if lib.nvmlDeviceGetCount(ctypes.byref(count)) != 0:
        return []
    out = []
    for i in range(count.value):
        h = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex(ctypes.c_uint(i), ctypes.byref(h)) != 0:
            continue
        u = _NvmlUtil()
        lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u))
        used_mib, total_mib = _nvml_meminfo(lib, h)
        temp, pwr, lim, fan = (ctypes.c_uint(0) for _ in range(4))
        r_temp = lib.nvmlDeviceGetTemperature(h, ctypes.c_uint(_NVML_TEMPERATURE_GPU), ctypes.byref(temp))
        r_pwr = lib.nvmlDeviceGetPowerUsage(h, ctypes.byref(pwr))
        r_lim = lib.nvmlDeviceGetEnforcedPowerLimit(h, ctypes.byref(lim))
        r_fan = lib.nvmlDeviceGetFanSpeed(h, ctypes.byref(fan))
        out.append({
            "index": i, "name": _nvml_str(lib, lib.nvmlDeviceGetName, h),
            "uuid": _nvml_str(lib, lib.nvmlDeviceGetUUID, h),
            "utilization": float(u.gpu), "mem_utilization": float(u.memory),
            "mem_used": used_mib, "mem_total": total_mib,
            "temperature": float(temp.value) if _nvml_ok(r_temp) else None,
            "power_draw": pwr.value / 1000.0 if _nvml_ok(r_pwr) else None,        # mW → W
            "power_limit": lim.value / 1000.0 if _nvml_ok(r_lim) else None,
            "fan_speed": float(fan.value) if _nvml_ok(r_fan) else None})
    return out


def nvml_procs(lib, gpus):
    """占卡进程：[(gpu_uuid, pid, process_name, used_mb)]，与 compute-apps 文本同构。
    NVML 给的是每个设备句柄下的进程列表，process_name 需另查，这里留空（命令行由 /proc 补）。"""
    out = []
    for g in gpus:
        h = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex(ctypes.c_uint(g["index"]), ctypes.byref(h)) != 0:
            continue
        cnt = ctypes.c_uint(256)
        arr = (_NvmlProcInfo * 256)()
        if lib.nvmlDeviceGetComputeRunningProcesses(h, ctypes.byref(cnt), arr) != 0:
            continue
        for k in range(min(cnt.value, 256)):
            p = arr[k]
            used = None if p.usedGpuMemory == _NVML_VALUE_NOT_AVAILABLE else p.usedGpuMemory / 1048576.0
            out.append((g["uuid"], str(p.pid), "", used))
    return out


def _num(s):
    if s is None:
        return None
    s = s.strip()
    if not s or s in ("[N/A]", "N/A", "[Not Supported]"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _run_or_read(cmd, fallback_path):
    if os.path.exists(fallback_path):
        return _read(fallback_path)
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5)
        if out.returncode != 0:
            return ""
        return out.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def _nvidia_launch(base, want_pmon=True):
    """并行预取 nvidia-smi（仅 NVML 不可用时的退路）：串行各 ~0.4-0.6s 是探针耗时主因。
    fixture 模式（gpu.txt 存在）返回 (None, None) 走文件路径。

    pmon 不在这里跑：它要观测满 1s（负载高时 2~3s），由 daemon 在后台异步执行、
    经 argv 送给探针合并（见 collect 的 pmon_text 参数）；want_pmon 参数保留但不再使用。"""
    if os.path.exists(base + "/nvidia-smi-gpu.txt"):
        return None, None
    try:
        pg = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=" + GPU_QUERY,
             "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        pp = subprocess.Popen(
            ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,"
             "used_memory", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return pg, pp
    except Exception:
        return None, None


def _nvidia_collect(proc, timeout=6):
    """收割预取的 Popen → (文本, 是否超时)。proc 为 None（fixture 模式）→ (None, False)。

    超时与其它失败一律 kill 并回退空串（与旧路径的失败语义一致）；超时单独标出，
    让 collect() 能把它写进 errors 并停止等待其余 nvidia-smi。"""
    if proc is None:
        return None, False
    try:
        return (proc.communicate(timeout=max(0.05, float(timeout)))[0]
                .decode("utf-8", "replace"), False)
    except subprocess.TimeoutExpired:
        _kill(proc)
        return "", True
    except Exception:
        _kill(proc)
        return "", False


def _kill(proc):
    try:
        proc.kill()
    except Exception:
        pass


def read_gpus(base="/proc", text=None):
    if text is None:
        text = _run_or_read(["nvidia-smi", "--query-gpu=" + GPU_QUERY,
                             "--format=csv,noheader,nounits"],
                            base + "/nvidia-smi-gpu.txt")
    out = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 11:
            continue
        idx = _num(parts[0])
        if idx is None:
            continue
        out.append({"index": int(idx), "name": parts[1], "uuid": parts[2],
                    "utilization": _num(parts[3]), "mem_utilization": _num(parts[4]),
                    "mem_used": _num(parts[5]), "mem_total": _num(parts[6]),
                    "temperature": _num(parts[7]), "power_draw": _num(parts[8]),
                    "power_limit": _num(parts[9]), "fan_speed": _num(parts[10])})
    return out


def _parse_pmon(text):
    """解析 `nvidia-smi pmon -c 1`：pid → (sm%, 显存带宽%)。
    行格式: gpu_idx pid type sm mem enc dec command...（# 开头为表头）。"""
    out = {}
    if not text:
        return out
    for line in text.strip().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 7)
        if len(parts) < 5 or not parts[1].isdigit():
            continue
        out[parts[1]] = (_num(parts[3]), _num(parts[4]))
    return out


def _proc_meta_from_proc(pids, base="/proc"):
    """直接读 /proc/<pid>/ 取进程元信息，替代 `ps -o ... -p <pids>`。

    高负载共享机上 procps 的 ps 即便带 -p 过滤也要 1.1~1.5s（它先扫一遍
    /proc 建缓存）；而占卡进程只有十几个，直读各自的 stat/status/cmdline
    是毫秒级。字段口径与 ps 保持一致：
      user  ← status:Uid → passwd（与 read_top 同源）
      etime ← stat:starttime 与 /proc/uptime 推算，格式 [[dd-]hh:]mm:ss
      pcpu  ← (utime+stime)/clk / 存活秒数 ×100（ps 的 %CPU 同为生命周期均值）
      rss   ← stat:rss × 页大小（KB）
      pmem  ← rss / MemTotal ×100
      args  ← cmdline
    读不到的 pid 不进结果（由调用方回退 ps 路径）。
    """
    passwd = {}
    for line in _read_first([base + "/passwd", "/etc/passwd"]).splitlines():
        f = line.split(":")
        if len(f) >= 7:
            passwd[f[2]] = f[0]
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        clk = 100
    try:
        page = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        page = 4096
    uptime = 0.0
    try:
        uptime = float(_read(base + "/uptime").split()[0])
    except (IOError, OSError, ValueError, IndexError):
        uptime = 0.0                  # 读不到则 alive<=0，全部 pid 落空 → 调用方回退 ps
    mem_total_kb = 0.0
    try:
        for line in _read(base + "/meminfo").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kb = float(line.split()[1])
                break
    except (IOError, OSError, ValueError, IndexError):
        mem_total_kb = 0.0            # 读不到则 pmem 置 None（显示 --），不影响其它字段

    def fmt_etime(sec):
        sec = int(max(sec, 0))
        d, rem = divmod(sec, 86400)
        h, rem = divmod(rem, 3600)
        m, s = divmod(rem, 60)
        return ("%d-%02d:%02d:%02d" % (d, h, m, s) if d else
                ("%02d:%02d:%02d" % (h, m, s) if h else "%02d:%02d" % (m, s)))

    meta = {}
    for pid in pids:
        d = base + "/" + pid + "/"
        try:
            stat = _read(d + "stat")
            head, rest = stat.split("(", 1)
            tail = rest[rest.rindex(")") + 2:].split()
            if head.strip() != pid:
                continue
            utime, stime, starttime = int(tail[11]), int(tail[12]), int(tail[19])
            rss_kb = int(tail[21]) * page // 1024
            alive = uptime - starttime / float(clk)
            if alive <= 0:
                continue
            cpu = ((utime + stime) / float(clk)) * 100.0 / alive
            uid = ""
            for line in _read(d + "status").splitlines():
                if line.startswith("Uid:"):
                    parts = line.split()
                    uid = parts[1] if len(parts) > 1 else ""
                    break
            cmd = _read(d + "cmdline").replace("\x00", " ").strip()
            pmem = (rss_kb / mem_total_kb * 100.0) if mem_total_kb else None
            meta[pid] = {
                "user": passwd.get(uid, uid or "?"),
                "elapsed": fmt_etime(alive),
                "cpu_pct": round(cpu, 1),
                "host_mem_pct": None if pmem is None else round(pmem, 1),
                "host_mem_kb": float(rss_kb),
                "command": cmd}
        except (IOError, OSError, IndexError, ValueError):
            continue                       # 进程已退出/无权限：交给调用方回退
    return meta


def read_gpu_processes(base="/proc", gpus=None, text=None, pmon_text=None, apps=None):
    """占卡进程。apps：NVML 路径给出的 [(gpu_uuid, pid, process_name, used_mb)]；
    为 None 时按 nvidia-smi compute-apps 的 CSV 文本（text）解析。pmon_text 为
    daemon 后台异步采样、经 argv 送来的最近一次输出（没有则为 None）。"""
    gpus = gpus or []
    if apps is None:
        if text is None:
            text = _run_or_read(
                ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
                 "--format=csv,noheader,nounits"], base + "/nvidia-smi-compute-apps.txt")
        rows = [[p.strip() for p in line.split(",")] for line in text.strip().splitlines()
                if line.strip()]
    else:
        rows = [[u, p, n, "" if mb is None else "%.0f" % mb] for u, p, n, mb in apps]
    if pmon_text is None:
        fb = base + "/nvidia-smi-pmon.txt"
        if os.path.exists(fb):
            pmon_text = _read(fb)          # fixture 优先；实机的 pmon 由 daemon 异步采样后传入
    pmon = _parse_pmon(pmon_text)
    if not rows:
        return []
    uuid_to_idx = {g["uuid"]: g["index"] for g in gpus}
    pids = [r[1] for r in rows if len(r) >= 4]

    # 元信息来源优先级：/proc 直读（毫秒级）→ ps 兜底。
    # fixture 模式（有 ps-gpu.txt）仍走 ps 文本，保证既有测试数据路径不变。
    meta = {}
    ps_file = base + "/ps-gpu.txt"
    if not os.path.exists(ps_file):
        meta = _proc_meta_from_proc(pids, base)
    missing = [p for p in pids if p not in meta]
    if missing:
        ps = _run_or_read(["ps", "-o", "pid=,user=,etime=,pcpu=,pmem=,rss=,args=",
                           "-p", ",".join(missing)], ps_file)
        for line in ps.strip().splitlines():
            parts = line.strip().split(None, 6)
            if (len(parts) >= 6 and _num(parts[3]) is not None
                    and _num(parts[4]) is not None and _num(parts[5]) is not None):
                # 新格式: pid user etime pcpu pmem rss args——第3-5位必为数值，
                # 以此与旧 4 字段 fixture（第3位起是命令行）消歧
                meta[parts[0]] = {"user": parts[1], "elapsed": parts[2],
                                  "cpu_pct": _num(parts[3]),
                                  "host_mem_pct": _num(parts[4]),
                                  "host_mem_kb": _num(parts[5]),
                                  "command": parts[6] if len(parts) == 7 else ""}
            elif len(parts) >= 4:                 # 旧 fixture: pid user etime args
                meta[parts[0]] = {"user": parts[1], "elapsed": parts[2],
                                  "cpu_pct": None, "host_mem_pct": None,
                                  "host_mem_kb": None, "command": " ".join(parts[3:])}
    out = []
    for r in rows:
        if len(r) < 4:
            continue
        m = meta.get(r[1]) or {}
        sm, bw = pmon.get(r[1], (None, None))
        out.append({"pid": int(r[1]), "user": m.get("user", "?"),
                    "command": m.get("command") or r[2],
                    "gpu_mem_mb": _num(r[3]), "gpu_index": uuid_to_idx.get(r[0]),
                    "elapsed": m.get("elapsed", "?"),
                    "cpu_pct": m.get("cpu_pct"), "host_mem_pct": m.get("host_mem_pct"),
                    "host_mem_kb": m.get("host_mem_kb"),
                    "sm_pct": sm, "mem_bw_pct": bw})
    return out


# ---------- TOP 进程 ----------
def read_top(base="/proc", n=10):
    passwd = {}
    for line in _read_first([base + "/passwd", "/etc/passwd"]).splitlines():
        f = line.split(":")
        if len(f) >= 7:
            passwd[f[2]] = f[0]
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        clk = 100
    try:
        page = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        page = 4096
    uptime = 0.0
    text = _read(base + "/uptime")
    if text:
        uptime = float(text.split()[0])
    procs = []
    try:
        entries = os.listdir(base)                    # 生产 base 即 /proc，pid 目录与其同层
    except (IOError, OSError):
        entries = []
    for name in entries:
        if not name.isdigit():
            continue
        try:
            stat = _read(base + "/" + name + "/stat")
            head, rest = stat.split("(", 1)
            comm, tail = rest[:rest.rindex(")")], rest[rest.rindex(")") + 2:].split()
            utime, stime, starttime = int(tail[11]), int(tail[12]), int(tail[19])
            rss_pages = int(tail[21])
            elapsed = uptime - starttime / float(clk)
            if elapsed <= 0:
                continue
            cpu = ((utime + stime) / float(clk)) * 100.0 / elapsed
            uid = ""
            status = _read(base + "/" + name + "/status")
            for line in status.splitlines():
                if line.startswith("Uid:"):
                    uid = line.split()[1]
                    break
            user = passwd.get(uid, uid or "?")
            cmd = _read(base + "/" + name + "/cmdline").replace("\x00", " ").strip()
            if not cmd:
                cmd = "[" + comm + "]"
            procs.append({"pid": int(head.strip()), "user": user,
                          "cpu": round(cpu, 1),
                          "mem": round(rss_pages * page / 1048576.0, 1),
                          "command": cmd[:120]})
        except (IOError, OSError, IndexError, ValueError):
            continue
    top_cpu = sorted(procs, key=lambda p: -p["cpu"])[:n]
    top_mem = sorted(procs, key=lambda p: -p["mem"])[:n]
    return top_cpu, top_mem


def pmon_has_data(text):
    """pmon 输出里是否存在任何数值型利用率列（驱动开了 accounting 才有）。"""
    if not text:
        return False
    for line in text.strip().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 7)
        if len(parts) >= 5 and parts[1].isdigit():
            if _num(parts[3]) is not None or _num(parts[4]) is not None:
                return True
    return False


# ---------- 组装 ----------
# nvidia-smi 退路里两路查询共用的收割预算（秒）。拥挤机器上它们争同一把驱动锁、常常
# 一起变慢：若各等 6s 串行最坏 12s，外层探针超时一到整份快照作废。预算用完就放弃
# GPU 部分，其余照常返回：errors 非空 → daemon 标 degraded。
NVIDIA_BUDGET_S = 4.0


def collect(base="/proc", interval=0.2, top_n=10, want_pmon=True, pmon_text=None):
    """采集一份快照。GPU 指标优先走 NVML（驱动库直调，8 卡约 0.1s），库不可用时退回
    nvidia-smi；逐进程利用率（pmon）由 daemon 后台异步采样后经 pmon_text 传入。"""
    errors = []

    def safe(fn, *a, **k):
        try:
            return fn(*a, **k)
        except Exception as e:                      # 单段失败不拖垮整份快照
            errors.append("%s: %s" % (getattr(fn, "__name__", "?"), e))
            return None

    fixture = os.path.exists(base + "/nvidia-smi-gpu.txt")
    lib = None if fixture else _nvml_load()
    if lib is not None:
        pg = pp = None                              # NVML 可用：不起 nvidia-smi
    else:
        pg, pp = _nvidia_launch(base, want_pmon)    # 先并行点火，与 /proc 读取重叠
    host = safe(read_host, base)
    # read_top 遍历全部 /proc/<pid>（高负载机上 0.5s）：放到线程里与 read_cpu 的采样
    # 窗口（0.2s）重叠，不再串行相加
    box = []
    top_th = threading.Thread(target=lambda: box.append(safe(read_top, base, top_n) or ([], [])),
                              daemon=True)
    top_th.start()
    cpu = safe(read_cpu, base, interval)
    mem = safe(read_mem, base)
    disks = safe(read_disks, base)
    net = safe(read_net, base)
    # 时间戳在网络计数器读完的这一刻打：原先在整个探针结束时打（nvidia-smi 可能又慢
    # 几秒），_net_rates 用相邻时间戳之差算速率，dt 偏大 → 速率系统性偏低
    ts = time.time()
    top_th.join()                               # read_top 比 0.2s 窗口慢时在这里等它：
    top = box[0] if box else ([], [])           # 不等就会把空的 TOP 进程表发给客户端
    if lib is not None:
        gpus = safe(nvml_gpus, lib) or []
        apps = safe(nvml_procs, lib, gpus) or []
        gprocs = safe(read_gpu_processes, base, gpus, None, pmon_text, apps=apps)
        source = "nvml"
    else:
        deadline = time.monotonic() + NVIDIA_BUDGET_S

        def harvest(proc, what):
            text, timed_out = _nvidia_collect(proc, deadline - time.monotonic())
            if timed_out:
                errors.append("nvidia-smi %s: timeout" % what)
            return text

        g_text, a_text = harvest(pg, "gpu"), harvest(pp, "apps")
        gpus = safe(read_gpus, base, g_text)
        gprocs = safe(read_gpu_processes, base, gpus or [], a_text, pmon_text)
        source = "nvidia-smi"
    return {"ts": ts, "errors": errors,
            "host": host or {}, "cpu": cpu or {}, "memory": mem or {},
            "disks": disks or [], "gpus": gpus or [], "gpu_processes": gprocs or [],
            "net": net or [], "top_cpu": top[0], "top_mem": top[1],
            # 供 daemon 判断 pmon 是否值得继续跑：本次是否拿到了输出 + 是否出了数据。
            # pmon 超时（daemon 没送来文本）不算"跑了但没数据"——那会被当成驱动未开
            # accounting 而停跑 6 小时
            "pmon_ran": pmon_text is not None,
            "pmon_ok": pmon_has_data(pmon_text),
            "gpu_source": source}


def worker_main():
    """常驻模式：stdin 每行一个 JSON 请求 {"top_n": 10, "pmon_b64": "-"}，每个请求回一行
    JSON 快照；stdin 关闭即退出。

    单次探针模式的固定开销——python 启动、nvmlInit（负载高时 0.8s）——每次采样都要付一遍，
    采样节奏被拖到 2s 以上；常驻进程只付一次，每次采样只剩 NVML 查询 + /proc 读取。"""
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            req = {}
        pmon_text = None
        b = req.get("pmon_b64")
        if b and b != "-":
            with contextlib.suppress(Exception):
                pmon_text = base64.b64decode(b).decode("utf-8", "replace")
        try:
            snap = collect(top_n=int(req.get("top_n", 10)), pmon_text=pmon_text)
        except Exception as e:                      # noqa: BLE001  单次失败不拖垮 worker
            snap = {"ts": time.time(), "errors": ["collect: %s" % e], "host": {}, "cpu": {},
                    "memory": {}, "disks": [], "gpus": [], "gpu_processes": [], "net": [],
                    "top_cpu": [], "top_mem": [], "pmon_ran": False, "pmon_ok": False}
        out.write(json.dumps(snap) + "\n")
        out.flush()


def main():
    # 执行参数（由 runner 在载荷尾部追加，见 runner.py）：
    #   worker          → 常驻模式（请求/快照按行走 stdin/stdout）
    #   sys.argv[1] = top_n
    #   sys.argv[2] = 最近一次 pmon 输出的 base64（daemon 后台异步采样）；"" / "-" / "0" 表示没有
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        worker_main()
        return
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    pmon_text = None
    if len(sys.argv) > 2 and sys.argv[2] not in ("", "-", "0"):
        pmon_text = base64.b64decode(sys.argv[2]).decode("utf-8", "replace")
    json.dump(collect(top_n=n, pmon_text=pmon_text), sys.stdout)


if __name__ == "__main__":
    main()
