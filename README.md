# RK3588 macOS 升级工具

用于在 macOS 上把 Rockchip RKFW 固件（`*_update.img`）通过 USB 升级到 RK3588 盒子（H30 等）。

## 目录内容

- `rk3588_flash.py`：一键升级脚本。解析 `update.img`，自动进入 Loader 模式，写入各分区并更新 loader。
- `rkdeveloptool`：macOS arm64 版 Rockchip 烧录工具，包含 `ul` 命令的 Loader 模式兼容修改（允许在 Loader 模式下更新 loader IDB），已通过 rpath 指向本目录的 libusb。
- `lib/libusb-1.0.0.dylib`：随工具打包的 libusb 动态库，无需额外安装。
- `patches/allow-loader-mode-ul.patch`：允许 Loader 模式执行 `ul` 的补丁文件。
- `src/`：`rkdeveloptool` 源码（已包含上述兼容补丁），可按需重新编译。

## 依赖

- macOS（当前打包的 `rkdeveloptool` 为 Apple Silicon arm64；Intel Mac 请用 `src/` 重新编译）
- Python 3
- `adb`（Android platform-tools）：用于发现设备并执行 `adb reboot loader`

如果本机还没有 adb：

```sh
brew install android-platform-tools
```

## 使用方式

### 1. 连接盒子

用 USB 连接盒子，确认能看到设备：

```sh
adb devices
```

正常会看到类似：

```
List of devices attached
48260509008092	device
```

### 2. 先干跑确认镜像内容（可选）

```sh
cd /Users/ryan/workspace/ARS45/xrany/rk3588_mac
python3 rk3588_flash.py --dry-run \
  /Users/ryan/Downloads/H30_RK3588_326d73f7f4_20261127111925_update.img
```

脚本会列出镜像中的分区、起始扇区与处理方式，不操作设备。

### 3. 执行完整升级

```sh
cd /Users/ryan/workspace/ARS45/xrany/rk3588_mac
python3 rk3588_flash.py \
  /Users/ryan/Downloads/H30_RK3588_326d73f7f4_20261127111925_update.img
```

脚本会自动完成：

1. 解析 RKFW 镜像并提取其中的分区镜像到临时目录；
2. 执行 `adb reboot loader` 让盒子进入 Loader 模式（若已在 Loader/Maskrom 模式会直接复用）；
3. 读取设备 GPT，校验镜像中目标分区的起始扇区与设备一致；
4. 使用 `rkdeveloptool wlx` 写入 `uboot`、`misc`、`dtbo`、`vbmeta`、`boot`、`recovery`、`baseparameter`、`super`（`super` 为 Android sparse 镜像，`wlx` 会自动处理）；
5. 使用 `rkdeveloptool ul` 更新 loader IDB；
6. 执行 `rkdeveloptool rd` 复位设备；
7. 等待设备重新进入 recovery/Android，并打印 `adb` 重新上线的序列号。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--dry-run` | 只解析并打印镜像分区，不操作设备 |
| `--serial <SN>` | 指定 adb 设备序列号；默认自动选择唯一 adb 设备 |
| `--keep-tmp` | 保留解包出的临时分区镜像（默认结束后删除） |
| `--no-reset` | 写入完成并更新 loader 后不自动复位，可稍后手动执行 `rkdeveloptool rd` |
| `--wait-timeout <秒>` | 复位后等待 adb 上线的超时，默认 180 秒 |

## 重要注意事项

- **升级会清空用户数据**：这类 `update.img` 中的 `misc.img` 通常包含 `recovery --wipe_all` 命令，设备复位后会先进入 recovery 清空 `/data`、`/sdcard`，已安装的第三方应用和 `/sdcard` 文件都会丢失，然后才进入新系统。升级前请自行备份需要保留的数据。
- **分区表必须一致**：脚本会读取设备 GPT 并校验分区名和起始扇区，不一致时会中止。脚本默认跳过镜像中的 `parameter` 条目，不重写 GPT；如果遇到分区表有变化的镜像，需要先手动处理 `parameter`/GPT。
- **Loader 模式更新 loader**：上游 `rkdeveloptool` 只允许在 Maskrom 模式执行 `ul`，本目录的二进制和源码已放开为 `RKUSB_LOADER | RKUSB_MASKROM`，因此在 `adb reboot loader` 之后也可以更新 loader IDB。
- **升级过程中不要断开 USB 或断电**。如果写入失败，可重新让盒子进入 Loader/Maskrom 模式后重试。

## 手动命令参考

```sh
cd /Users/ryan/workspace/ARS45/xrany/rk3588_mac

# 查看 Rockchip USB 设备
./rkdeveloptool ld

# 查看设备分区表
./rkdeveloptool ppt

# 写入单个分区（按 GPT 分区名）
./rkdeveloptool wlx boot /tmp/h30_flash/boot.img

# 更新 loader IDB
./rkdeveloptool ul /tmp/h30_flash/loader.bin

# 复位设备
./rkdeveloptool rd
```

## 重新编译 rkdeveloptool

依赖：`brew install libusb autoconf automake pkg-config`

```sh
cd src
./autogen.sh
./configure
make -j4 CXXFLAGS="-g -O2 -Wno-error=vla-cxx-extension"
```

编译产物为 `src/rkdeveloptool`。注意 `src/main.cpp` 中已包含允许 Loader 模式执行 `ul` 的补丁：

```c
if (!check_device_type(dev, RKUSB_LOADER | RKUSB_MASKROM))
    return false;
```

若需要移动到其他 Mac，请同时拷贝对应架构的 `libusb` 并调整动态库路径，或直接使用 Homebrew 的 libusb 重新编译。
