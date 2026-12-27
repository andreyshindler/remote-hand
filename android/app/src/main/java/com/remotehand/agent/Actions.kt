package com.remotehand.agent

import android.accessibilityservice.AccessibilityService
import android.content.ComponentName
import android.content.Intent
import android.os.Bundle
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityNodeInfo.AccessibilityAction
import kotlinx.coroutines.delay

/** Result of one attempt at a step. */
data class StepOutcome(val ok: Boolean, val error: String? = null, val screenshotB64: String? = null) {
    companion object {
        val OK = StepOutcome(true)
        fun fail(error: String) = StepOutcome(false, error)
    }
}

/**
 * Executes individual flow actions through [HandService]. Every action is a
 * suspending function that is cancelled by the engine when the step times out;
 * [hint] records what the action was waiting for so the timeout error is useful.
 */
class Actions(private val hand: HandService) {
    @Volatile var hint: String? = null
        private set

    private val pollMs = 250L

    suspend fun execute(step: StepSpec): StepOutcome {
        hint = null
        val p = step.params
        return when (step.action) {
            "launch" -> launch(p.str("package")!!, p.str("activity"), p.bool("fresh"))
            "wait_for" -> waitFor(selector(step), gone = p.bool("gone"))
            "click" -> click(selector(step), long = false)
            "long_click" -> click(selector(step), long = true)
            "set_text" -> setText(selector(step), p.str("value") ?: "")
            "scroll" -> scroll(
                p.str("direction") ?: "down",
                Selector.from(p.obj("until")),
                Selector.from(p.obj("container")),
                p.int("max_swipes", 10),
            )
            "swipe" -> swipe(step)
            "tap" -> tap(step)
            "back" -> global(AccessibilityService.GLOBAL_ACTION_BACK, "back")
            "home" -> global(AccessibilityService.GLOBAL_ACTION_HOME, "home")
            "sleep" -> {
                delay(p.long("ms") ?: 0); StepOutcome.OK
            }
            "screenshot" -> StepOutcome(true, screenshotB64 = hand.screenshotB64())
            else -> StepOutcome.fail("unsupported action '${step.action}' (update the app?)")
        }
    }

    private fun selector(step: StepSpec): Selector =
        Selector.from(step.params) ?: throw ActionException("${step.action}: no selector given")

    // -- finding ------------------------------------------------------------------

    /** Poll until a visible element matches (cancelled by the step timeout). */
    suspend fun await(sel: Selector): AccessibilityNodeInfo {
        hint = "element not found: $sel"
        while (true) {
            UiFinder.find(hand.roots(), sel)?.let { return it }
            delay(pollMs)
        }
    }

    private suspend fun waitFor(sel: Selector, gone: Boolean): StepOutcome {
        if (!gone) {
            await(sel)
            return StepOutcome.OK
        }
        hint = "element still visible: $sel"
        while (UiFinder.find(hand.roots(), sel) != null) delay(pollMs)
        return StepOutcome.OK
    }

    // -- actions --------------------------------------------------------------------

    private suspend fun launch(pkg: String, activity: String?, fresh: Boolean): StepOutcome {
        val pm = hand.packageManager
        val intent = if (activity != null) {
            val cls = if (activity.startsWith(".")) pkg + activity else activity
            Intent(Intent.ACTION_MAIN).setComponent(ComponentName(pkg, cls))
        } else {
            pm.getLaunchIntentForPackage(pkg)
                ?: return StepOutcome.fail("app $pkg is not installed (or has no launcher activity)")
        }
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (fresh) intent.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TASK)
        else intent.addFlags(Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED)
        try {
            hand.startActivity(intent)
        } catch (e: Exception) {
            return StepOutcome.fail("could not start $pkg: ${e.message}")
        }
        hint = "$pkg did not come to the foreground"
        while (hand.activePackage() != pkg) delay(pollMs)
        delay(300) // let the first frame settle
        return StepOutcome.OK
    }

    private suspend fun click(sel: Selector, long: Boolean): StepOutcome {
        val node = await(sel)
        val action = if (long) AccessibilityNodeInfo.ACTION_LONG_CLICK else AccessibilityNodeInfo.ACTION_CLICK
        // Walk up to the nearest clickable ancestor (texts are often inside a clickable row).
        var n: AccessibilityNodeInfo? = node
        while (n != null) {
            val can = if (long) n.isLongClickable else n.isClickable
            if (can && n.isEnabled) {
                if (n.performAction(action)) {
                    delay(250)
                    return StepOutcome.OK
                }
                break
            }
            n = n.parent
        }
        // Fallback: a real tap gesture at the element's centre.
        val r = node.bounds()
        if (r.isEmpty) return StepOutcome.fail("element $sel has no on-screen bounds")
        val ok = hand.tap(r.exactCenterX(), r.exactCenterY(), if (long) 800 else 60)
        delay(250)
        return if (ok) StepOutcome.OK else StepOutcome.fail("tap gesture on $sel was cancelled")
    }

    private suspend fun setText(sel: Selector, value: String): StepOutcome {
        val node = await(sel)
        var target: AccessibilityNodeInfo = node
        if (!node.isEditable) {
            // The selector may point at a label/container: use the first editable descendant.
            findEditable(node)?.let { target = it }
        }
        target.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, value)
        }
        if (target.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) return StepOutcome.OK
        // Some apps only accept text once the field is focused via a click.
        target.performAction(AccessibilityNodeInfo.ACTION_CLICK)
        delay(300)
        val focused = hand.rootInActiveWindow?.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
        if (focused != null && focused.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
            return StepOutcome.OK
        }
        return StepOutcome.fail("could not set text on $sel (is it an editable field?)")
    }

    private fun findEditable(n: AccessibilityNodeInfo, depth: Int = 0): AccessibilityNodeInfo? {
        if (depth > 20) return null
        if (n.isEditable) return n
        for (i in 0 until n.childCount) {
            n.getChild(i)?.let { c -> findEditable(c, depth + 1)?.let { return it } }
        }
        return null
    }

    private suspend fun scroll(direction: String, until: Selector?, container: Selector?, maxSwipes: Int): StepOutcome {
        if (until != null) return scrollUntil(direction, until, container, maxSwipes)
        return if (scrollOnce(direction, container)) {
            delay(450); StepOutcome.OK
        } else StepOutcome.fail("could not scroll $direction")
    }

    /**
     * Scroll until [until] is on screen. Without an explicit [container], every visible
     * scrollable is tried (largest first) — tablets often show two panes side by side, and the
     * list we need is not always the biggest one. Each list is scrolled in [direction] until
     * its end, then back the other way, because apps like Settings reopen where you left them.
     */
    private suspend fun scrollUntil(direction: String, until: Selector, container: Selector?, maxSwipes: Int): StepOutcome {
        fun found() = UiFinder.find(hand.roots(), until) != null
        if (found()) return StepOutcome.OK
        val lists = if (container != null) listOfNotNull(UiFinder.findScrollable(hand.roots(), container))
        else UiFinder.findScrollables(hand.roots())
        if (lists.isEmpty()) {
            // Nothing exposes scroll actions: fall back to swipe gestures across the screen.
            for (i in 1..maxSwipes) {
                hint = "swiping $direction: $until not found yet ($i/$maxSwipes)"
                scrollOnce(direction, container)
                delay(450)
                if (found()) return StepOutcome.OK
            }
            return StepOutcome.fail("$until not found after $maxSwipes swipes $direction")
        }
        for ((li, list) in lists.withIndex()) {
            for (dir in listOf(direction, opposite(direction))) {
                for (i in 1..maxSwipes) {
                    hint = "list ${li + 1}/${lists.size}, scrolling $dir: $until not found yet ($i/$maxSwipes)"
                    if (!scrollNode(list, dir)) break   // reached the end of this list
                    delay(450)
                    if (found()) return StepOutcome.OK
                }
            }
        }
        return StepOutcome.fail("$until not found after scrolling ${lists.size} list(s) both ways")
    }

    private fun opposite(d: String) = when (d) {
        "down" -> "up"; "up" -> "down"; "left" -> "right"; else -> "left"
    }

    /** One scroll step on [node] via accessibility actions; false when it can't scroll that way. */
    private fun scrollNode(node: AccessibilityNodeInfo, direction: String): Boolean {
        node.refresh()
        val specific = when (direction) {
            "down" -> AccessibilityAction.ACTION_SCROLL_DOWN
            "up" -> AccessibilityAction.ACTION_SCROLL_UP
            "left" -> AccessibilityAction.ACTION_SCROLL_LEFT
            else -> AccessibilityAction.ACTION_SCROLL_RIGHT
        }
        if (node.actionList.any { it.id == specific.id }) return node.performAction(specific.id)
        val generic = if (direction == "down" || direction == "right")
            AccessibilityNodeInfo.ACTION_SCROLL_FORWARD else AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD
        if (node.actionList.any { it.id == generic }) return node.performAction(generic)
        return false
    }

    private suspend fun scrollOnce(direction: String, container: Selector?): Boolean {
        val node = UiFinder.findScrollable(hand.roots(), container)
        if (node != null) {
            val specific = when (direction) {
                "down" -> AccessibilityAction.ACTION_SCROLL_DOWN
                "up" -> AccessibilityAction.ACTION_SCROLL_UP
                "left" -> AccessibilityAction.ACTION_SCROLL_LEFT
                else -> AccessibilityAction.ACTION_SCROLL_RIGHT
            }
            if (node.actionList.any { it.id == specific.id } && node.performAction(specific.id)) return true
            val generic = if (direction == "down" || direction == "right")
                AccessibilityNodeInfo.ACTION_SCROLL_FORWARD else AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD
            if (node.performAction(generic)) return true
        }
        // Fallback: swipe gesture across the container (or the screen).
        val (w, h) = hand.screenSize()
        val r = node?.bounds()?.takeIf { !it.isEmpty } ?: android.graphics.Rect(0, 0, w, h)
        val cx = r.exactCenterX()
        val cy = r.exactCenterY()
        val dy = r.height() * 0.3f
        val dx = r.width() * 0.3f
        return when (direction) {
            "down" -> hand.swipe(cx, cy + dy, cx, cy - dy, 350)
            "up" -> hand.swipe(cx, cy - dy, cx, cy + dy, 350)
            "right" -> hand.swipe(cx + dx, cy, cx - dx, cy, 350)
            else -> hand.swipe(cx - dx, cy, cx + dx, cy, 350)
        }
    }

    private suspend fun tap(step: StepSpec): StepOutcome {
        val (w, h) = hand.screenSize()
        val x = step.params.coord("x", w) ?: return StepOutcome.fail("tap: x is required")
        val y = step.params.coord("y", h) ?: return StepOutcome.fail("tap: y is required")
        val ok = hand.tap(x, y)
        delay(250)
        return if (ok) StepOutcome.OK else StepOutcome.fail("tap at ($x, $y) was cancelled")
    }

    private suspend fun swipe(step: StepSpec): StepOutcome {
        val (w, h) = hand.screenSize()
        val p = step.params
        val x1 = p.coord("x1", w); val y1 = p.coord("y1", h)
        val x2 = p.coord("x2", w); val y2 = p.coord("y2", h)
        if (x1 == null || y1 == null || x2 == null || y2 == null) return StepOutcome.fail("swipe: x1, y1, x2, y2 are required")
        val ok = hand.swipe(x1, y1, x2, y2, p.long("duration_ms") ?: 300)
        delay(300)
        return if (ok) StepOutcome.OK else StepOutcome.fail("swipe gesture was cancelled")
    }

    private suspend fun global(action: Int, name: String): StepOutcome {
        val ok = hand.performGlobalAction(action)
        delay(400)
        return if (ok) StepOutcome.OK else StepOutcome.fail("$name action was refused by the system")
    }
}
