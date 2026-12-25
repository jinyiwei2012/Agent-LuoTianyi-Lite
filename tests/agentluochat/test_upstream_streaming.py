"""原项目 v2 的大归档预览与实际写入使用同一套校验规则。"""

import hashlib
import json
import sys
import tracemalloc
import zipfile
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.storage.archive import ArchiveError, inspect_upstream_v2, import_upstream_into_profile
from tests.agentluochat.test_archive import make_v2_payload, package_v2


@pytest.mark.parametrize("as_dir", [False, True])
def test_preview_keeps_records_without_retaining_the_expanded_archive(tmp_path, as_dir):
    payload, files = make_v2_payload()
    text = "星" * 500 + "😀"
    sample = payload["conversations"][0]
    payload["conversations"].extend(dict(sample, uuid=f"m{i}", content=text) for i in range(2000))
    for i in range(3):
        name = f"media/large{i}/content.bin"
        files[name] = bytes([i]) * (4 * 1024**2)
        payload["media"].append(dict(payload["media"][0], id=f"large{i}", path=name,
                                     sha256=hashlib.sha256(files[name]).hexdigest()))
    path = package_v2(tmp_path / "input", payload, files, as_dir=as_dir)
    # 即使只看这 12 MiB 媒体，全部常驻也会超过此样本所需的解析内存。
    own_trace = not tracemalloc.is_tracing()
    if own_trace:
        tracemalloc.start()
    try:
        start = tracemalloc.get_traced_memory()[0]
        result = inspect_upstream_v2(path)
        peak = tracemalloc.get_traced_memory()[1] - start
    finally:
        if own_trace:
            tracemalloc.stop()
    assert result["data"]["conversations"][-1]["content"] == text
    assert result["counts"]["media"] == len(payload["media"])
    if own_trace:
        assert peak < 12 * 1024**2


@pytest.mark.parametrize("as_dir", [False, True])
def test_changed_media_cannot_be_copied_after_validation(paths, tmp_path, as_dir):
    payload, files = make_v2_payload()
    path = package_v2(tmp_path / "source", payload, files, as_dir=as_dir)
    archive = inspect_upstream_v2(path)
    name = "media/media-img/content.bin"
    if as_dir:
        (path / name).write_bytes(b"changed")
    else:
        package_v2(path, payload, {**files, name: b"changed"})
    candidate = paths.create_profile(activate=False)
    with pytest.raises(ArchiveError):
        import_upstream_into_profile(archive, candidate, base_settings={})
    assert not list((candidate.directory / "media").rglob("content.*"))


def test_staging_io_error_leaves_no_partial_media(paths, tmp_path, monkeypatch):
    payload, files = make_v2_payload()
    archive = inspect_upstream_v2(package_v2(tmp_path / "source.zip", payload, files))
    candidate = paths.create_profile(activate=False)
    original = Path.open
    staged = []

    def open_with_shortage(path, mode="r", *args, **kwargs):
        if mode == "xb" and candidate.directory in path.parents:
            if staged:
                raise OSError("磁盘空间不足")
            staged.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_shortage)
    with pytest.raises(ArchiveError, match="空间"):
        import_upstream_into_profile(archive, candidate, base_settings={})
    assert staged and not staged[0].parent.exists()
    assert not list((candidate.directory / "media").rglob("content.*"))


def _package_raw(path, raw):
    payload, files = make_v2_payload()
    files["data.json"] = raw
    manifest = {k: payload[k] for k in ("format", "version", "scope", "warnings")}
    manifest["files"] = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, data in files.items():
            package.writestr(name, data)
        package.writestr("manifest.json", json.dumps(manifest))
    return path


def test_utf8_bom_escapes_and_large_record_with_trailing_manifest(tmp_path):
    payload, _ = make_v2_payload()
    text = ('行内 ", ] } [ { \\ \n星🌙' * 30000) + "结束"
    payload["conversations"][0]["content"] = text
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8-sig")
    loaded = inspect_upstream_v2(_package_raw(tmp_path / "split.zip", raw))
    assert loaded["data"] == payload


def test_all_json_tokens_can_span_reads():
    from agentluo_lite.infrastructure.storage.upstream_json import read_upstream_data

    raw = (
        ' \r\n{"表":[null, false, true, -1.02e+32, 12, {"k": "🌙\\uD83C\\uDF19\\n"}], '
        '"文字":"\\"[]}", "n":-1.234e-10}\t\n'
    ).encode("utf-8-sig")
    assert read_upstream_data(raw[i:i+1] for i in range(len(raw))) == json.loads(raw)


def test_split_before_exponent_preserves_number_and_integer_guard():
    from agentluo_lite.infrastructure.storage.upstream_json import read_upstream_data

    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("本解释器未限制整数位数")
    start = b'{"items":[{"n":1' + b"0" * limit
    end = f"e-{limit}".encode() + b"}]}"
    assert read_upstream_data([start, end]) == json.loads(start + end)
    with pytest.raises(ArchiveError):
        read_upstream_data([start, b"}]}"])


def test_invalid_token_does_not_require_reading_the_rest_of_a_large_file():
    from agentluo_lite.infrastructure.storage.upstream_json import read_upstream_data

    def blocks():
        yield b'{"conversations":[?,"more input"'
        pytest.fail("读取了已确认损坏的归档后续内容")

    with pytest.raises(ArchiveError, match="JSON"):
        read_upstream_data(blocks())


@pytest.mark.parametrize("invalid", [
    b'{"version":2,', b'{"unknown":NaN,', b'{"unknown":1e500,', b'{"unknown":[1,],',
    b'{"unknown":{"k":1,"k":2},', b'{"unknown":"\xff",',
])
def test_reject_invalid_json_when_checksums_match(tmp_path, invalid):
    payload, _ = make_v2_payload()
    raw = json.dumps(payload).encode()
    with pytest.raises(ArchiveError, match="JSON"):
        inspect_upstream_v2(_package_raw(tmp_path / "bad.zip", invalid + raw[1:]))


def test_reject_second_json_document_even_with_valid_checksum(tmp_path):
    payload, _ = make_v2_payload()
    raw = json.dumps(payload).encode() + b"\r\n {}"
    with pytest.raises(ArchiveError, match="JSON"):
        inspect_upstream_v2(_package_raw(tmp_path / "tail.zip", raw))
