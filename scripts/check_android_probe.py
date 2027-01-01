"""检查 Android 和 Chaquopy 两层原生库，以及主应用的离线资源与入口。"""
import argparse
import io
import re
import struct
import zipfile
from pathlib import Path

_WINDOWS_USER_PATH = re.compile(rb"[a-z]:[\\/]users[\\/][^\\/\x00]+[\\/]", re.IGNORECASE)
_ELF_MACHINES = (183, 62)  # ELF 的 ARM64 和 x86_64 机器编号
_ELF_HEADER_SIZE = 64
_ELF_PROGRAM_HEADER_SIZE = 56


def native_libraries(archive, prefix=""):
    for name in archive.namelist():
        if name.endswith(".imy"):
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
                yield from native_libraries(inner, name + "/")
        elif name.endswith(".so"):
            yield prefix + name, archive.read(name)


def _check_files(archive, required):
    files = {item.filename for item in archive.infolist() if item.file_size}
    missing = set(required) - files
    if missing:
        raise ValueError(f"安装包缺少文件或内容为空：{min(missing)}")
    for name in files:
        if name.lower().endswith((".p12", ".keystore", ".jks", ".dpapi", ".sqlite")):
            raise ValueError(f"安装包不应含本机签名材料或用户数据库：{name}")
    return files


def _check_main(archive):
    _check_files(archive, (
        "assets/index.android.bundle", "assets/chaquopy/app.imy",
        "assets/public/live2d/live2d.html", "assets/public/live2d/js/pixi.min.js",
        "assets/public/live2d/js/cubism4.min.js", "assets/public/live2d/js/live2dcubismcore.min.js",
        "assets/public/live2d/models/luo/model.model3.json", "assets/public/live2d/models/luo/Moc.moc3",
        "assets/public/live2d/models/luo/Textures_.png",
    ))
    with zipfile.ZipFile(io.BytesIO(archive.read("assets/chaquopy/app.imy"))) as app:
        files = _check_files(app, (
            "agentluo_lite/resources/persona/persona.json",
            "agentluo_lite/resources/prompts/reply_agentluo.json",
            "agentluo_lite/resources/live2d/interface_config.json",
            "agentluo_lite/resources/tts/flash_lively.wav",
            "agentluo_lite/resources/song_pack/catalog.json",
        ))
        modules = {name.rsplit(".", 1)[0] for name in files if name.endswith((".py", ".pyc"))}
        for name in ("mobile_host", "mobile_audio", "agentluo_lite/runtime/core",
                     "agentluo_lite/infrastructure/storage/upstream_json"):
            if name not in modules:
                raise ValueError(f"安装包缺少 Python 模块：{name}")
        for name in modules:
            if name in {"lite_host", "agentluo_lite/__main__", "agentluo_lite/runtime/single_instance"} or (
                name.startswith("agentluo_lite/desktop/")
            ):
                raise ValueError(f"主应用误含技术验证或桌面模块：{name}")
    print("主应用离线入口、角色资源和 Python 模块检查通过")


def _check_native_library(name, data, *, main):
    if data[:6] != b"\x7fELF\x02\x01":
        raise ValueError(f"非预期的原生库格式 {name}")
    if main and _WINDOWS_USER_PATH.search(data):
        raise ValueError(f"原生库含 Windows 用户目录，请核对编译路径映射：{name}")
    if len(data) < _ELF_HEADER_SIZE:
        raise ValueError(f"原生库 ELF 头被截断或格式错误：{name}")
    machine = struct.unpack_from("<H", data, 18)[0]
    if machine not in _ELF_MACHINES:
        raise ValueError(f"原生库使用不支持的 ELF 架构（machine={machine}）：{name}")
    if main and machine != 183:
        raise ValueError(f"主应用仅支持 ARM64 原生库：{name}")
    offset = struct.unpack_from("<Q", data, 32)[0]
    stride, count = struct.unpack_from("<HH", data, 54)
    if count and (stride < _ELF_PROGRAM_HEADER_SIZE or offset + stride * count > len(data)):
        raise ValueError(f"原生库 ELF 程序头被截断或格式错误：{name}")
    for index in range(count):
        header = struct.unpack_from("<IIQQQQQQ", data, offset + index * stride)
        if header[0] != 1:  # 只看 PT_LOAD 可加载段
            continue
        if header[-1] < 16384 or (header[2] - header[3]) % 16384:
            if machine == 183:
                raise ValueError(f"ARM64 加载段不满足 16 KB 对齐 {name}")
            print(f"仅供 4 KB 模拟器测试 {name}")
            break
    return machine


def check_apk(apk, *, main=False):
    counts = {machine: 0 for machine in _ELF_MACHINES}
    with zipfile.ZipFile(apk) as archive:
        if main:
            _check_main(archive)
        for name, data in native_libraries(archive):
            machine = _check_native_library(name, data, main=main)
            counts[machine] += 1
        for directory, machine in (("arm64-v8a", 183), ("x86_64", 62)):
            if any(n.startswith(f"lib/{directory}/") for n in archive.namelist()) and not counts[machine]:
                raise ValueError(f"未找到 {directory} 原生库")
    if not sum(counts.values()):
        raise ValueError("验证包不含原生库")
    if main and (not counts[183] or counts[62]):
        raise ValueError("主应用应仅包含 ARM64 原生库")
    print(f"已检查 ARM64 {counts[183]} 个库，x86_64 {counts[62]} 个库")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--main", action="store_true", help="检查可独立运行的 ARM64 主应用")
    args = parser.parse_args()
    check_apk(args.apk, main=args.main)
