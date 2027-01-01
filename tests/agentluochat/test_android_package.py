"""主应用通过签名与原生库对齐检查后仍须自带离线入口，且不能混入验证版。"""

import io
import struct
import zipfile

import pytest

from scripts.check_android_probe import check_apk


def _archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


def _sample_library(machine=183):
    # 仅含一个加载段的对齐检查样本，不执行原生代码。
    header = bytearray(120)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", header, 18, machine)
    struct.pack_into("<Q", header, 32, 64)
    struct.pack_into("<HH", header, 54, 56, 1)
    struct.pack_into("<IIQQQQQQ", header, 64, 1, 0, 0, 0, 0, 120, 120, 16384)
    return header


def test_alignment_alone_is_enough_only_for_probe(tmp_path):
    apk = tmp_path / "probe.apk"
    apk.write_bytes(_archive({"lib/arm64-v8a/libexample.so": _sample_library()}))
    check_apk(apk)
    with pytest.raises(ValueError, match="缺少文件"):
        check_apk(apk, main=True)


@pytest.mark.parametrize("case", ["arm32", "unknown_arch", "magic_only", "short_header", "short_program_headers"])
def test_probe_rejects_unsupported_or_truncated_elf(tmp_path, case):
    library, message = {
        "arm32": (_sample_library(40), "不支持的 ELF 架构"),
        "unknown_arch": (_sample_library(999), "不支持的 ELF 架构"),
        "magic_only": (_sample_library()[:6], "ELF 头被截断"),
        "short_header": (_sample_library()[:40], "ELF 头被截断"),
        "short_program_headers": (_sample_library()[:100], "程序头被截断"),
    }[case]
    apk = tmp_path / "invalid.apk"
    apk.write_bytes(_archive({"lib/arm64-v8a/libexample.so": library}))
    with pytest.raises(ValueError, match=message):
        check_apk(apk)


@pytest.mark.parametrize("case", [
    "ok", "no_bundle", "no_model", "no_host", "probe", "desktop", "key", "db", "x86",
    "gradle_path", "nested_path", "arm32", "truncated",
])
def test_offline_main_apk(tmp_path, case):
    files = {f"assets/public/live2d/{name}": b"sample" for name in (
        "live2d.html", "js/pixi.min.js", "js/cubism4.min.js", "js/live2dcubismcore.min.js",
        "models/luo/model.model3.json", "models/luo/Moc.moc3", "models/luo/Textures_.png",
    )}
    app = {f"agentluo_lite/resources/{name}": b"sample" for name in (
        "persona/persona.json", "prompts/reply_agentluo.json", "live2d/interface_config.json",
        "tts/flash_lively.wav", "song_pack/catalog.json",
    )}
    for name in ("mobile_host.pyc", "mobile_audio.py", "agentluo_lite/runtime/core.pyc",
                 "agentluo_lite/infrastructure/storage/upstream_json.pyc"):
        app[name] = b"module"
    files["assets/index.android.bundle"] = b"bundle"
    files["lib/arm64-v8a/libexample.so"] = _sample_library()
    if case == "no_bundle":
        files["assets/index.android.bundle"] = b""
    elif case == "no_model":
        del files["assets/public/live2d/models/luo/Moc.moc3"]
    elif case == "no_host":
        del app["mobile_host.pyc"]
    elif case == "probe":
        app["lite_host.pyc"] = b"probe"
    elif case == "desktop":
        app["agentluo_lite/desktop/audio.py"] = b"desktop"
    elif case == "key":
        files["assets/release.p12"] = b"private"
    elif case == "db":
        app["data/chat.sqlite"] = b"private"
    elif case == "x86":
        files["assets/chaquopy/requirements-x86_64.imy"] = _archive({"lib.so": _sample_library(62)})
    elif case == "gradle_path":
        files["lib/arm64-v8a/libexample.so"] += b"\0C:/Users/build-account/.gradle/cache/propsConversions.h\0"
    elif case == "nested_path":
        app["lib.so"] = _sample_library() + b"d:\\USERS\\build-account\\source\\example.cpp\0"
    elif case == "arm32":
        files["lib/arm64-v8a/libexample.so"] = _sample_library(40)
    elif case == "truncated":
        files["lib/arm64-v8a/libexample.so"] = _sample_library()[:100]
    files["assets/chaquopy/app.imy"] = _archive(app)
    apk = tmp_path / "main.apk"
    apk.write_bytes(_archive(files))
    if case == "ok":
        check_apk(apk, main=True)
    elif case in ("gradle_path", "nested_path"):
        with pytest.raises(ValueError, match="用户目录") as error:
            check_apk(apk, main=True)
        assert "build-account" not in str(error.value)
    elif case == "x86":
        with pytest.raises(ValueError, match="仅支持 ARM64"):
            check_apk(apk, main=True)
    elif case == "arm32":
        with pytest.raises(ValueError, match="不支持的 ELF 架构"):
            check_apk(apk, main=True)
    elif case == "truncated":
        with pytest.raises(ValueError, match="程序头被截断"):
            check_apk(apk, main=True)
    else:
        with pytest.raises(ValueError):
            check_apk(apk, main=True)
