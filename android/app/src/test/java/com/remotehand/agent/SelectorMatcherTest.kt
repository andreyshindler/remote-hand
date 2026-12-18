package com.remotehand.agent

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SelectorMatcherTest {
    private val payButton = NodeProps(text = " Pay ", desc = null, resourceId = "com.coffee:id/pay_button",
        className = "android.widget.Button")
    private val iconOnly = NodeProps(text = null, desc = "Shopping cart", resourceId = null,
        className = "android.widget.ImageView")

    private fun m(sel: Selector, n: NodeProps) = SelectorMatcher.matches(sel, n)

    @Test fun textIsTrimmedAndCaseInsensitive() {
        assertTrue(m(Selector(text = "pay"), payButton))
        assertFalse(m(Selector(text = "Pa"), payButton))
    }

    @Test fun textFallsBackToContentDescription() {
        assertTrue(m(Selector(text = "shopping cart"), iconOnly))
        assertTrue(m(Selector(textContains = "cart"), iconOnly))
    }

    @Test fun textContains() {
        assertTrue(m(Selector(textContains = "PA"), payButton))
        assertFalse(m(Selector(textContains = "checkout"), payButton))
    }

    @Test fun contentDescOnlyMatchesDescription() {
        assertTrue(m(Selector(contentDesc = "Shopping cart"), iconOnly))
        assertFalse(m(Selector(contentDesc = "Pay"), payButton))
        assertTrue(m(Selector(descContains = "shop"), iconOnly))
    }

    @Test fun resourceIdFullOrShort() {
        assertTrue(m(Selector(resourceId = "com.coffee:id/pay_button"), payButton))
        assertTrue(m(Selector(resourceId = "pay_button"), payButton))
        assertFalse(m(Selector(resourceId = "button"), payButton))
        assertFalse(m(Selector(resourceId = "com.other:id/pay_button"), payButton))
        assertFalse(m(Selector(resourceId = "pay_button"), iconOnly))
    }

    @Test fun classNameFullOrSimple() {
        assertTrue(m(Selector(className = "Button"), payButton))
        assertTrue(m(Selector(className = "android.widget.Button"), payButton))
        assertFalse(m(Selector(className = "TextView"), payButton))
    }

    @Test fun allCriteriaMustMatch() {
        assertTrue(m(Selector(text = "Pay", className = "Button"), payButton))
        assertFalse(m(Selector(text = "Pay", className = "TextView"), payButton))
    }
}
