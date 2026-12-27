package com.remotehand.agent

import android.graphics.Rect
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/** Lightweight, testable view of a node's properties. */
data class NodeProps(
    val text: String?,
    val desc: String?,
    val resourceId: String?,
    val className: String?,
)

/**
 * Selector matching rules (all given criteria must match):
 *  - text:         visible text equals (case-insensitive, trimmed); if the node has no
 *                  text, its accessibility label (content description) is used instead
 *  - textContains: visible text (or label, if no text) contains (case-insensitive)
 *  - resourceId:   full id "com.app:id/name", or just "name"
 *  - contentDesc:  content description equals (case-insensitive, trimmed)
 *  - descContains: content description contains (case-insensitive)
 *  - className:    full class name, or the simple name ("Button")
 */
object SelectorMatcher {
    fun matches(sel: Selector, n: NodeProps): Boolean {
        val text = n.text?.trim()?.takeIf { it.isNotEmpty() }
        val desc = n.desc?.trim()?.takeIf { it.isNotEmpty() }
        val label = text ?: desc
        sel.text?.let { if (label == null || !label.equals(it.trim(), ignoreCase = true)) return false }
        sel.textContains?.let { if (label == null || !label.contains(it, ignoreCase = true)) return false }
        sel.contentDesc?.let { if (desc == null || !desc.equals(it.trim(), ignoreCase = true)) return false }
        sel.descContains?.let { if (desc == null || !desc.contains(it, ignoreCase = true)) return false }
        sel.resourceId?.let { want ->
            val id = n.resourceId ?: return false
            val ok = if (want.contains(':')) id == want else id.endsWith(":id/$want") || id == want
            if (!ok) return false
        }
        sel.className?.let { want ->
            val cls = n.className ?: return false
            if (cls != want && cls.substringAfterLast('.') != want) return false
        }
        return true
    }
}

fun AccessibilityNodeInfo.props() = NodeProps(
    text = text?.toString(),
    desc = contentDescription?.toString(),
    resourceId = viewIdResourceName,
    className = className?.toString(),
)

fun AccessibilityNodeInfo.bounds(): Rect = Rect().also { getBoundsInScreen(it) }

object UiFinder {
    private const val MAX_NODES = 8000

    /** Depth-first search through [roots], returning visible matches in screen order. */
    fun findAll(roots: List<AccessibilityNodeInfo>, sel: Selector): List<AccessibilityNodeInfo> {
        val out = ArrayList<AccessibilityNodeInfo>()
        var visited = 0
        fun walk(n: AccessibilityNodeInfo?) {
            if (n == null || visited++ > MAX_NODES) return
            if (!n.isVisibleToUser) return
            if (SelectorMatcher.matches(sel, n.props())) out.add(n)
            for (i in 0 until n.childCount) walk(n.getChild(i))
        }
        roots.forEach { walk(it) }
        return out
    }

    fun find(roots: List<AccessibilityNodeInfo>, sel: Selector): AccessibilityNodeInfo? =
        findAll(roots, sel).getOrNull(sel.index)

    /** The scrollable container to use: [container] if given, else the largest visible scrollable node. */
    fun findScrollable(roots: List<AccessibilityNodeInfo>, container: Selector?): AccessibilityNodeInfo? {
        if (container != null) {
            val c = find(roots, container) ?: return null
            var n: AccessibilityNodeInfo? = c
            while (n != null && !n.isScrollable) n = n.parent
            return n ?: c
        }
        var best: AccessibilityNodeInfo? = null
        var bestArea = 0
        fun walk(n: AccessibilityNodeInfo?, depth: Int) {
            if (n == null || depth > 80 || !n.isVisibleToUser) return
            if (n.isScrollable) {
                val r = n.bounds()
                val area = r.width() * r.height()
                if (area > bestArea) {
                    best = n; bestArea = area
                }
            }
            for (i in 0 until n.childCount) walk(n.getChild(i), depth + 1)
        }
        roots.forEach { walk(it, 0) }
        return best
    }

    /** Every visible scrollable node, largest first. */
    fun findScrollables(roots: List<AccessibilityNodeInfo>): List<AccessibilityNodeInfo> {
        val out = mutableListOf<Pair<AccessibilityNodeInfo, Int>>()
        fun walk(n: AccessibilityNodeInfo?, depth: Int) {
            if (n == null || depth > 80 || !n.isVisibleToUser) return
            if (n.isScrollable) {
                val r = n.bounds()
                if (!r.isEmpty) out += n to r.width() * r.height()
            }
            for (i in 0 until n.childCount) walk(n.getChild(i), depth + 1)
        }
        roots.forEach { walk(it, 0) }
        return out.sortedByDescending { it.second }.map { it.first }
    }

    // -- dump -------------------------------------------------------------------

    fun dumpWindows(
        windows: List<AccessibilityWindowInfo>,
        fallbackRoot: AccessibilityNodeInfo?,
        screen: Pair<Int, Int>,
    ): JsonObject {
        var budget = MAX_NODES
        val ws = buildJsonArray {
            if (windows.isEmpty() && fallbackRoot != null) {
                add(buildJsonObject {
                    put("package", fallbackRoot.packageName?.toString())
                    put("active", true)
                    put("root", dumpNode(fallbackRoot, 0) { budget-- > 0 } ?: JsonObject(emptyMap()))
                })
            }
            for (w in windows) {
                val root = w.root ?: continue
                add(buildJsonObject {
                    put("package", root.packageName?.toString())
                    w.title?.let { put("title", it.toString()) }
                    put("type", windowType(w.type))
                    put("layer", w.layer)
                    if (w.isActive) put("active", true)
                    if (w.isFocused) put("focused", true)
                    put("root", dumpNode(root, 0) { budget-- > 0 } ?: JsonObject(emptyMap()))
                })
            }
        }
        return buildJsonObject {
            put("screen", buildJsonArray { add(JsonPrimitive(screen.first)); add(JsonPrimitive(screen.second)) })
            put("windows", ws)
            if (budget <= 0) put("truncated", true)
        }
    }

    private fun dumpNode(n: AccessibilityNodeInfo, depth: Int, take: () -> Boolean): JsonObject? {
        if (!n.isVisibleToUser || depth > 100 || !take()) return null
        val r = n.bounds()
        val children = ArrayList<JsonObject>()
        for (i in 0 until n.childCount) {
            val c = n.getChild(i) ?: continue
            dumpNode(c, depth + 1, take)?.let { children.add(it) }
        }
        return buildJsonObject {
            put("class", n.className?.toString())
            n.text?.toString()?.takeIf { it.isNotEmpty() }?.let { put("text", it) }
            n.contentDescription?.toString()?.takeIf { it.isNotEmpty() }?.let { put("desc", it) }
            n.viewIdResourceName?.let { put("resourceId", it) }
            n.hintText?.toString()?.takeIf { it.isNotEmpty() }?.let { put("hint", it) }
            put("bounds", buildJsonArray {
                add(JsonPrimitive(r.left)); add(JsonPrimitive(r.top))
                add(JsonPrimitive(r.right)); add(JsonPrimitive(r.bottom))
            })
            if (n.isClickable) put("clickable", true)
            if (n.isLongClickable) put("longClickable", true)
            if (n.isScrollable) put("scrollable", true)
            if (n.isEditable) put("editable", true)
            @Suppress("DEPRECATION") // isChecked is fine for checkable nodes on all API levels
            if (n.isCheckable) put("checked", n.isChecked)
            if (n.isSelected) put("selected", true)
            if (n.isFocused) put("focused", true)
            if (!n.isEnabled) put("enabled", false)
            if (children.isNotEmpty()) put("children", JsonArray(children))
        }
    }

    private fun windowType(t: Int) = when (t) {
        AccessibilityWindowInfo.TYPE_APPLICATION -> "application"
        AccessibilityWindowInfo.TYPE_INPUT_METHOD -> "input_method"
        AccessibilityWindowInfo.TYPE_SYSTEM -> "system"
        AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY -> "accessibility_overlay"
        AccessibilityWindowInfo.TYPE_SPLIT_SCREEN_DIVIDER -> "split_screen_divider"
        else -> "other($t)"
    }
}
