"""验证当前解释器或 Windows 单目录包内的依赖，不打开用户档案。"""

from __future__ import annotations

import json
import platform
import sqlite3
import sys
import tempfile
import wave
from contextlib import closing
from pathlib import Path


def _check_index(directory: Path) -> None:
    from agentluo_lite.infrastructure.storage.vector_index import ChromaVectorIndex

    with closing(ChromaVectorIndex(directory)) as index:
        name = index.reset("memory_0000000000000000")
        index.upsert(name, ["first", "second"], [[1.0, 0.0], [0.0, 1.0]])
    with closing(ChromaVectorIndex(directory)) as index:
        if index.count(name) != 2 or index.query(name, [0.0, 1.0], 1) != ["second"]:
            raise RuntimeError("重新打开本地向量索引后查询不一致")


def _check_sqlite(directory: Path) -> None:
    path = directory / "测试 #1 %20.sqlite"
    with closing(sqlite3.connect(":memory:")) as db, closing(sqlite3.connect(path)) as snapshot:
        db.execute("CREATE TABLE sample AS SELECT '备份' AS value")
        db.commit()
        db.backup(snapshot)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as restored:
        if restored.execute("SELECT value FROM sample").fetchone() != ("备份",):
            raise RuntimeError("数据库快照内容不一致")


def _check_audio(directory: Path) -> None:
    from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
    from PySide6.QtMultimedia import QAudioDecoder

    path = directory / "silence.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(3200))

    # 只解码静音样本，不创建扬声器输出或修改系统音量。
    app = QCoreApplication.instance() or QCoreApplication([])
    loop = QEventLoop()
    decoder = QAudioDecoder()
    decoder.setSource(QUrl.fromLocalFile(str(path)))
    frames = 0
    completed = False

    def consume() -> None:
        nonlocal frames
        frames += decoder.read().frameCount()

    def finish() -> None:
        nonlocal completed
        completed = True
        loop.quit()

    decoder.bufferReady.connect(consume)
    decoder.finished.connect(finish)
    decoder.error.connect(loop.quit)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(10000)
    QTimer.singleShot(0, decoder.start)
    loop.exec()
    timer.stop()
    decoder.stop()
    app.processEvents()
    if not completed or frames != 1600:
        raise RuntimeError("静音样本未完整解码")


def check_runtime(report: Path) -> int:
    results = {}
    for name, check in (("sqlite", _check_sqlite), ("audio", _check_audio), ("chroma", _check_index)):
        try:
            with tempfile.TemporaryDirectory(prefix="agentluo-check-") as folder:
                check(Path(folder).resolve())
        except Exception as exc:
            # 报告可随候选包交付，不记录本机路径和私有异常内容。
            results[name] = {"ok": False, "error": type(exc).__name__}
            if isinstance(exc, ModuleNotFoundError):
                results[name]["module"] = exc.name
        else:
            results[name] = {"ok": True}
    ok = all(item["ok"] for item in results.values())
    payload = {
        "ok": ok, "python": platform.python_version(), "sqlite_version": sqlite3.sqlite_version,
        "frozen": bool(getattr(sys, "frozen", False)), "checks": results,
    }
    try:
        with report.open("x", encoding="utf-8") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
    except OSError:
        return 2
    return 0 if ok else 1
