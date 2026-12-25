package com.agentluo.probe

import java.io.IOException
import java.io.InputStream
import java.io.OutputStream

internal class DocumentRejected(message: String) : IOException(message)

/** 提供方可能不知道长度，文件也可能在选择后发生变化。复制时始终按实际字节数核对。 */
internal class DocumentCopy(
    private val image: Boolean,
    private val declaredBytes: Long?,
    private val availableBytes: () -> Long,
) {
    private val limit = if (image) 32L * 1024 * 1024 else 1024L * 1024 * 1024

    init {
        if (declaredBytes != null) {
            checkLimit(declaredBytes)
            checkRoom(declaredBytes)
        }
    }

    private fun checkLimit(total: Long) {
        if (total > limit) {
            throw DocumentRejected(if (image) "图片超过 32 MiB" else "归档文件超过 1 GiB，请选择较小的备份")
        }
    }

    private fun checkRoom(next: Long): Long {
        val free = availableBytes()
        if (next >= free) throw DocumentRejected("本机可用空间不足，请释放空间后重新选择文件")
        return free
    }

    fun copy(input: InputStream, out: OutputStream) {
        val buffer = ByteArray(64 * 1024)
        var total = 0L
        var budget = 0L
        while (true) {
            val count = input.read(buffer)
            if (count < 0) break
            total += count
            checkLimit(total)
            if (declaredBytes != null && total > declaredBytes) throw changed()
            // 每写入 1 MiB 或消耗一半可用空间就重新检查，避免每个小读块都查询文件系统。
            if (count > budget) budget = minOf(1024L * 1024, checkRoom(count.toLong()) / 2)
            out.write(buffer, 0, count)
            budget -= count
        }
        if (declaredBytes != null && total != declaredBytes) throw changed()
    }

    private fun changed() = DocumentRejected("文件大小已变化，请重新选择文件")
}

/** 仅供预览展示，绝不作为本地文件名。 */
internal fun archiveDisplayName(value: String?): String {
    if (value == null || value.contains("://") || value.contains("%2F", true) || value.contains("%5C", true)) return ""
    val name = value.substringAfterLast('/').substringAfterLast('\\')
        .filterNot { it.isISOControl() || it.category == CharCategory.FORMAT || it in "\u2028\u2029" }
        .trim()
    return if (name == "." || name == ".." || ':' in name || name.length > 255) "" else name
}
