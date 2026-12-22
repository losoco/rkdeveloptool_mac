#!/usr/bin/env python3
"""RK3588 macOS 升级脚本。

解析 Rockchip RKFW update.img，提取其中的分区镜像，通过配套的
rkdeveloptool 在 Loader 模式下写入盒子并重启。
"""

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

NUM_PARTS_OFFSET = 0x88
ENTRY_OFFSET = 0x8C
ENTRY_SIZE = 0x70
RKAF_SCAN_LIMIT = 64 * 1024 * 1024
SECTOR_SIZE = 512
GPT_ENTRY_SIZE = 128
GPT_MAX_ENTRIES = 128
SPARSE_HEADER_MAGIC = 0xED26FF3A
SPARSE_CHUNK_RAW = 0xCAC1
SPARSE_CHUNK_FILL = 0xCAC2
SPARSE_CHUNK_DONT_CARE = 0xCAC3
SPARSE_CHUNK_CRC32 = 0xCAC4

CONFIG_ENTRIES = {"package-file"}
# 当前 H30/RK3588 盒子与镜像分区表一致，跳过 parameter，避免重写 GPT。
SKIP_PARTITIONS = {"parameter"}
SAFE_ENTRY_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class FlashError(RuntimeError):
    pass


def tool_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "rkdeveloptool")


def find_rkaf(f):
    f.seek(0)
    offset = 0
    tail = b""
    while offset < RKAF_SCAN_LIMIT:
        chunk = f.read(2 * 1024 * 1024)
        if not chunk:
            break
        buf = tail + chunk
        idx = buf.find(b"RKAF")
        if idx >= 0:
            return offset - len(tail) + idx
        tail = buf[-3:]
        offset += len(chunk)
    raise FlashError("未在镜像中找到 RKAF 固件头")


def parse_rkfw(path):
    if not os.path.isfile(path):
        raise FlashError("镜像不存在: %s" % path)
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic != b"RKFW":
            raise FlashError("不是 RKFW 镜像（文件头 %r）" % magic)
        rkaf_offset = find_rkaf(f)
        f.seek(rkaf_offset + NUM_PARTS_OFFSET)
        num_parts = struct.unpack("<I", f.read(4))[0]
        if not (1 <= num_parts <= 64):
            raise FlashError("RKAF 分区条目数异常: %d" % num_parts)
        f.seek(rkaf_offset + ENTRY_OFFSET)
        raw = f.read(num_parts * ENTRY_SIZE)
        if len(raw) != num_parts * ENTRY_SIZE:
            raise FlashError("RKAF 分区表不完整")

    entries = []
    for i in range(num_parts):
        e = raw[i * ENTRY_SIZE:(i + 1) * ENTRY_SIZE]
        name = e[:0x20].split(b"\0", 1)[0].decode("ascii", "replace")
        file_field = e[0x20:0x60].split(b"\0", 1)[0].decode("ascii", "replace")
        pos, lba, pad_blocks, size = struct.unpack_from("<4I", e, 0x60)
        if not SAFE_ENTRY_NAME.match(name) or name in (".", ".."):
            raise FlashError("RKAF 分区名异常: %r" % name)
        if rkaf_offset + pos + size > file_size:
            raise FlashError("分区 %s 数据超出镜像范围" % name)
        entries.append({
            "name": name,
            "file": file_field,
            "pos": pos,
            "lba": lba,
            "size": size,
        })

    return {
        "path": path,
        "size": file_size,
        "rkaf_offset": rkaf_offset,
        "entries": entries,
    }


def extract_entry(image, entry, out_path):
    left = entry["size"]
    with open(image["path"], "rb") as src, open(out_path, "wb") as dst:
        src.seek(image["rkaf_offset"] + entry["pos"])
        while left > 0:
            chunk = src.read(min(4 * 1024 * 1024, left))
            if not chunk:
                raise FlashError("读取分区 %s 数据时提前结束" % entry["name"])
            dst.write(chunk)
            left -= len(chunk)


def run(cmd, check=True):
    print("+", " ".join(cmd), flush=True)
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if check and p.returncode != 0:
        raise FlashError("命令失败 (rc=%d): %s\n%s" %
                         (p.returncode, " ".join(cmd), p.stdout))
    return p


def adb_devices():
    if shutil.which("adb") is None:
        raise FlashError("未找到 adb，请先安装 Android platform-tools")
    p = run(["adb", "devices"], check=False)
    result = []
    for line in p.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            result.append((parts[0], parts[1]))
    return result


def select_adb_serial(explicit):
    if explicit:
        return explicit
    devices = adb_devices()
    ready = [s for s, state in devices if state == "device"]
    if len(ready) == 1:
        return ready[0]
    if len(ready) > 1:
        raise FlashError("检测到多个 adb 设备，请用 --serial 指定: %s" % ", ".join(ready))
    return None


def rk_ld_lines():
    tool = tool_path()
    p = run([tool, "ld"], check=False)
    return [line.strip() for line in (p.stdout or "").splitlines() if "DevNo=" in line]


def mode_from_line(line):
    if "Maskrom" in line:
        return "Maskrom"
    if "Loader" in line:
        return "Loader"
    return None


def single_rockusb_mode():
    lines = rk_ld_lines()
    if len(lines) > 1:
        raise FlashError("检测到多个 Rockchip USB 设备，请断开其它设备后重试:\n%s" % "\n".join(lines))
    if len(lines) == 1:
        return mode_from_line(lines[0])
    return None


def wait_rockusb(timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        mode = single_rockusb_mode()
        if mode:
            return mode
        time.sleep(1)
    return None


def enter_loader(serial):
    if serial:
        devices = adb_devices()
        state = dict(devices).get(serial)
        if state == "device":
            print("正在重启设备 %s 进入 Loader 模式..." % serial)
            run(["adb", "-s", serial, "reboot", "loader"], check=False)
            mode = wait_rockusb(30)
            if not mode:
                raise FlashError("等待设备 %s 进入 Loader 模式超时" % serial)
            print("设备已进入 %s 模式" % mode)
            return mode
        mode = single_rockusb_mode()
        if mode:
            print("设备已在 %s 模式" % mode)
            return mode
        raise FlashError("adb 设备 %s 未在线，且未检测到单个 Rockchip Loader/Maskrom 设备" % serial)

    mode = single_rockusb_mode()
    if mode:
        print("设备已在 %s 模式" % mode)
        return mode
    raise FlashError("未检测到 adb 设备，也未检测到 Rockchip Loader/Maskrom 设备")


def read_gpt():
    tool = tool_path()
    fd, gpt_path = tempfile.mkstemp(prefix="rk3588_gpt_", suffix=".bin")
    os.close(fd)
    try:
        run([tool, "rl", "0", "34", gpt_path])
        with open(gpt_path, "rb") as f:
            data = f.read(34 * SECTOR_SIZE)
    finally:
        try:
            os.unlink(gpt_path)
        except OSError:
            pass
    if len(data) != 34 * SECTOR_SIZE:
        raise FlashError("读取设备分区表失败")
    hdr = data[SECTOR_SIZE:2 * SECTOR_SIZE]
    if hdr[:8] != b"EFI PART":
        raise FlashError("设备 GPT 头无效")
    num_entries, entry_size = struct.unpack_from("<II", hdr, 80)
    if entry_size != GPT_ENTRY_SIZE or not (1 <= num_entries <= GPT_MAX_ENTRIES):
        raise FlashError("设备 GPT 条目信息异常")
    gpt = {}
    for i in range(num_entries):
        off = 2 * SECTOR_SIZE + i * GPT_ENTRY_SIZE
        entry = data[off:off + GPT_ENTRY_SIZE]
        if len(entry) != GPT_ENTRY_SIZE:
            raise FlashError("设备 GPT 分区表不完整")
        if not any(entry):
            break
        name = entry[56:128].decode("utf-16-le", "replace").split("\x00", 1)[0]
        first, last = struct.unpack_from("<QQ", entry, 32)
        if not name or last < first:
            raise FlashError("设备 GPT 分区条目异常")
        gpt[name] = (first, last)
    if not gpt:
        raise FlashError("读取设备分区表失败")
    return gpt


def check_image_fits(name, path, capacity_bytes):
    if not os.path.isfile(path):
        raise FlashError("分区 %s 镜像文件不存在: %s" % (name, path))
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(28)
    if len(head) == 28 and struct.unpack_from("<I", head, 0)[0] == SPARSE_HEADER_MAGIC:
        _, _, _, file_hdr_sz, chunk_hdr_sz, blk_sz, total_blks, total_chunks, _ = \
            struct.unpack("<IHHHHIIII", head)
        if file_hdr_sz != 28 or chunk_hdr_sz != 12 or blk_sz == 0 or blk_sz % 4 != 0:
            raise FlashError("分区 %s 的 sparse 镜像头异常" % name)
        if total_blks == 0 or total_chunks == 0 or file_hdr_sz > file_size:
            raise FlashError("分区 %s 的 sparse 镜像头异常" % name)
        expanded = total_blks * blk_sz
        if expanded > capacity_bytes:
            raise FlashError(
                "分区 %s 的 sparse 镜像展开大小 %.1f MB 超过分区容量 %.1f MB" %
                (name, expanded / 1048576.0, capacity_bytes / 1048576.0))
        blocks = 0
        offset = file_hdr_sz
        chunk_hdr_fmt = "<HHII"
        with open(path, "rb") as f:
            for _ in range(total_chunks):
                if offset + chunk_hdr_sz > file_size:
                    raise FlashError("分区 %s 的 sparse 镜像不完整" % name)
                f.seek(offset)
                chunk = f.read(12)
                if len(chunk) != 12:
                    raise FlashError("分区 %s 的 sparse 镜像不完整" % name)
                ctype, _, chunk_blks, total_sz = struct.unpack(chunk_hdr_fmt, chunk)
                if total_sz < chunk_hdr_sz or offset + total_sz > file_size:
                    raise FlashError("分区 %s 的 sparse 块数据超出文件范围" % name)
                if ctype == SPARSE_CHUNK_RAW:
                    if total_sz != chunk_hdr_sz + chunk_blks * blk_sz:
                        raise FlashError("分区 %s 的 sparse RAW 块大小异常" % name)
                elif ctype == SPARSE_CHUNK_FILL:
                    if total_sz != chunk_hdr_sz + 4:
                        raise FlashError("分区 %s 的 sparse FILL 块大小异常" % name)
                elif ctype == SPARSE_CHUNK_DONT_CARE:
                    if total_sz != chunk_hdr_sz:
                        raise FlashError("分区 %s 的 sparse DONT_CARE 块大小异常" % name)
                elif ctype == SPARSE_CHUNK_CRC32:
                    if total_sz != chunk_hdr_sz + 4:
                        raise FlashError("分区 %s 的 sparse CRC32 块大小异常" % name)
                else:
                    raise FlashError("分区 %s 包含不支持的 sparse 块类型 0x%x" % (name, ctype))
                blocks += chunk_blks
                if blocks > total_blks:
                    raise FlashError("分区 %s 的 sparse 块数量超出头部声明" % name)
                offset += total_sz
        if blocks != total_blks:
            raise FlashError("分区 %s 的 sparse 块数量不足" % name)
        return
    if file_size > capacity_bytes:
        raise FlashError(
            "分区 %s 镜像大小 %.1f MB 超过分区容量 %.1f MB" %
            (name, file_size / 1048576.0, capacity_bytes / 1048576.0))


def check_partitions(entries, extracted):
    gpt = read_gpt()
    for e in entries:
        name = e["name"]
        if name in CONFIG_ENTRIES or name in SKIP_PARTITIONS or name == "bootloader":
            continue
        if name not in gpt:
            raise FlashError("设备分区表中不存在分区: %s" % name)
        if e["lba"] != 0xFFFFFFFF and gpt[name][0] != e["lba"]:
            raise FlashError(
                "分区 %s 起始扇区不一致（镜像 0x%x，设备 0x%x），"
                "请勿继续写入，先核对 parameter 分区表" %
                (name, e["lba"], gpt[name][0]))
        first, last = gpt[name]
        capacity_bytes = (last - first + 1) * SECTOR_SIZE
        check_image_fits(name, extracted[name], capacity_bytes)
    print("设备分区表与镜像一致，分区容量校验通过")


def write_partition(name, path):
    tool = tool_path()
    p = run([tool, "wlx", name, path], check=False)
    if p.returncode != 0:
        raise FlashError("写入分区 %s 失败:\n%s" % (name, p.stdout))
    print("  写入 %s 完成 (%s)" % (name, os.path.basename(path)))


def upgrade_loader(path):
    tool = tool_path()
    p = run([tool, "ul", path], check=False)
    if p.returncode != 0:
        raise FlashError("更新 loader 失败:\n%s" % p.stdout)
    print("  更新 loader IDB 完成")


def reset_device():
    tool = tool_path()
    run([tool, "rd"])


def wait_for_android(timeout):
    print("等待设备重启（镜像 misc.img 会触发 recovery 清数据，首次启动可能需要几分钟）...")
    deadline = time.time() + timeout
    recovery_logged = False
    while time.time() < deadline:
        for serial, state in adb_devices():
            if state == "recovery":
                if not recovery_logged:
                    print("设备进入 recovery，正在清空数据...")
                    recovery_logged = True
            elif state == "device":
                print("设备已进入系统: %s" % serial)
                return serial
        time.sleep(3)
    print("等待 adb 超时；设备可能仍在重启或清数据，请稍后执行 adb devices 检查")
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="通过 USB 将 RKFW update.img 升级到 RK3588 盒子")
    parser.add_argument("image", help="RKFW 镜像路径，如 H30_RK3588_xxx_update.img")
    parser.add_argument("--serial", help="adb 设备序列号（默认自动选择唯一 adb 设备）")
    parser.add_argument("--dry-run", action="store_true", help="只解析并列出镜像分区，不操作设备")
    parser.add_argument("--keep-tmp", action="store_true", help="保留解包出的临时分区镜像")
    parser.add_argument("--no-reset", action="store_true", help="写入完成后不自动复位设备")
    parser.add_argument("--wait-timeout", type=int, default=180,
                        help="复位后等待 adb 设备重新上线的秒数，默认 180")
    args = parser.parse_args(argv)

    image = parse_rkfw(args.image)
    print("镜像: %s (%.1f MB)" % (image["path"], image["size"] / 1048576.0))
    print("RKAF 固件头偏移: 0x%x" % image["rkaf_offset"])
    print("%-16s %10s %12s  %s" % ("分区/条目", "起始扇区", "大小", "说明"))
    for e in image["entries"]:
        if e["name"] in CONFIG_ENTRIES:
            note = "配置项"
        elif e["name"] == "bootloader":
            note = "写 loader IDB (ul)"
        elif e["name"] in SKIP_PARTITIONS:
            note = "跳过（分区表一致）"
        else:
            note = "写入分区 (wlx)"
        lba = "-" if e["lba"] == 0xFFFFFFFF else "0x%x" % e["lba"]
        print("%-16s %10s %10.1fMB  %s" %
              (e["name"], lba, e["size"] / 1048576.0, note))

    if args.dry_run:
        return 0

    tool = tool_path()
    if not os.access(tool, os.X_OK):
        raise FlashError("rkdeveloptool 不存在或不可执行: %s" % tool)

    serial = select_adb_serial(args.serial)
    mode = enter_loader(serial)

    tmpdir = tempfile.mkdtemp(prefix="rk3588_flash_")
    try:
        extracted = {}
        for e in image["entries"]:
            if e["name"] in CONFIG_ENTRIES:
                continue
            out_name = "loader.bin" if e["name"] == "bootloader" else e["name"] + ".img"
            out_path = os.path.join(tmpdir, out_name)
            print("解包 %s -> %s" % (e["name"], out_name))
            extract_entry(image, e, out_path)
            extracted[e["name"]] = out_path

        if mode == "Maskrom":
            loader = extracted.get("bootloader")
            if not loader:
                raise FlashError("镜像中没有 bootloader，无法从 Maskrom 模式启动 loader")
            run([tool, "db", loader])
            mode = wait_rockusb(10) or "Loader"

        check_partitions(image["entries"], extracted)

        for e in image["entries"]:
            name = e["name"]
            if name in CONFIG_ENTRIES or name in SKIP_PARTITIONS or name == "bootloader":
                continue
            write_partition(name, extracted[name])

        if "bootloader" in extracted:
            upgrade_loader(extracted["bootloader"])

        if args.no_reset:
            print("已写入完成，按 --no-reset 未复位；可执行: %s rd" % tool)
        else:
            reset_device()
            wait_for_android(args.wait_timeout)
    finally:
        if args.keep_tmp:
            print("临时文件保留在: %s" % tmpdir)
        else:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FlashError as exc:
        print("错误: %s" % exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        sys.exit(130)
