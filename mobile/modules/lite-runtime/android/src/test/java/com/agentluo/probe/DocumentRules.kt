package com.agentluo.probe

import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream

/** 和 PlaybackRules 一样在 JVM 独立运行。只统计通过的字节数，不创建大文件或填满设备。 */
fun main() {
    val limit = 1024L * 1024 * 1024
    val chunk = 64L * 1024
    var written = 0L
    val sink = object : OutputStream() {
        override fun write(b: Int) = error("应按块写入")
        override fun write(buf: ByteArray, off: Int, len: Int) { written += len }
    }
    fun source(bytes: Long) = object : InputStream() {
        private var remaining = bytes
        override fun read(): Int = error("应按块读取")
        override fun read(buf: ByteArray, off: Int, len: Int): Int {
            if (remaining == 0L) return -1
            val count = minOf(remaining, len.toLong()).toInt()
            remaining -= count
            return count
        }
    }
    fun rejected(reason: String, expectedWritten: Long, action: () -> Unit) {
        written = 0
        val failure = runCatching { action() }.exceptionOrNull()
        check(failure is DocumentRejected && failure.message.orEmpty().contains(reason))
        check(written == expectedWritten)
    }
    rejected("1 GiB", 0L) { DocumentCopy(false, limit + 1) { Long.MAX_VALUE } }
    rejected("空间不足", 0L) { DocumentCopy(false, 4 * chunk) { 2 * chunk } }
    rejected("空间不足", chunk) {
        DocumentCopy(false, null) { 2 * chunk - written }.copy(source(4 * chunk), sink)
    }
    rejected("空间不足", 0L) {
        var checks = 0
        DocumentCopy(false, chunk) { if (++checks == 1) limit else 0L }.copy(source(chunk), sink)
    }
    rejected("1 GiB", limit) {
        DocumentCopy(false, null) { Long.MAX_VALUE }.copy(source(limit + 1), sink)
    }
    rejected("32 MiB", limit / 32) {
        DocumentCopy(true, null) { Long.MAX_VALUE }.copy(source(limit / 32 + 1), sink)
    }
    rejected("大小已变化", chunk) {
        DocumentCopy(false, chunk) { limit }.copy(source(chunk + 1), sink)
    }
    rejected("大小已变化", chunk - 1) {
        DocumentCopy(false, chunk) { limit }.copy(source(chunk - 1), sink)
    }
    written = 0
    DocumentCopy(false, limit) { Long.MAX_VALUE }.copy(source(limit), sink)
    check(written == limit)
    val data = ByteArray(123456) { it.toByte() }
    val out = ByteArrayOutputStream()
    DocumentCopy(false, null) { limit }.copy(data.inputStream(), out)
    check(out.toByteArray().contentEquals(data))
    check(archiveDisplayName("D:\\用户\\目录\\日记备份.zip") == "日记备份.zip")
    check(archiveDisplayName("/private/path/日记\n\u202e备份.zip") == "日记备份.zip")
    for (name in listOf(null, "..", "content://private/123", "private%2Fdata.zip", "x".repeat(256))) {
        check(archiveDisplayName(name).isEmpty())
    }
    println("Document rules OK")
}
