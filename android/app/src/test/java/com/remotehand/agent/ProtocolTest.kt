package com.remotehand.agent

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ProtocolTest {
    // Exactly what the server sends for flows/settings_display.yaml (trimmed).
    private val runFlow = """
        {"type":"run_flow","run_id":"ab12cd34","flow":{"name":"settings_display","steps":[
          {"action":"launch","params":{"package":"com.android.settings","fresh":true},"timeout_ms":10000,"retries":1,"optional":false},
          {"action":"scroll","params":{"direction":"down","until":{"text":"Display","index":0},"max_swipes":8},"timeout_ms":10000,"retries":1,"optional":true},
          {"action":"click","params":{"text":"Display","index":0},"timeout_ms":10000,"retries":1,"optional":false},
          {"action":"tap","params":{"x":0.5,"y":900},"timeout_ms":10000,"retries":1,"optional":false},
          {"action":"confirm","params":{"message":"Pay?"},"timeout_ms":120000,"retries":0,"optional":false,"future":1}
        ]}}
    """.trimIndent()

    @Test fun parsesRunFlow() {
        val msg = Protocol.parse(runFlow)!!
        assertEquals("run_flow", msg.type)
        val flow = Protocol.json.decodeFromJsonElement(FlowSpec.serializer(), msg["flow"]!!.jsonObject)
        assertEquals("settings_display", flow.name)
        assertEquals(5, flow.steps.size)
        val launch = flow.steps[0]
        assertEquals("launch", launch.action)
        assertEquals("com.android.settings", launch.params.str("package"))
        assertTrue(launch.params.bool("fresh"))
        assertEquals(10_000L, launch.timeoutMs)
        assertTrue(flow.steps[1].optional)
        assertEquals(Selector(text = "Display"), Selector.from(flow.steps[1].params.obj("until")))
        assertEquals(8, flow.steps[1].params.int("max_swipes", 10))
        assertEquals(120_000L, flow.steps[4].timeoutMs)
    }

    @Test fun selectorFromParamsIgnoresOtherKeys() {
        val p = JsonObject(mapOf("textContains" to JsonPrimitive("Check"), "value" to JsonPrimitive("x"),
            "index" to JsonPrimitive(2)))
        assertEquals(Selector(textContains = "Check", index = 2), Selector.from(p))
        assertNull(Selector.from(JsonObject(mapOf("gone" to JsonPrimitive(true)))))
    }

    @Test fun coordinatesFractionOrPixels() {
        val p = JsonObject(mapOf(
            "x" to JsonPrimitive(0.5), "y" to JsonPrimitive(900), "z" to JsonPrimitive(1.0),
            "w" to JsonPrimitive(250.5),
        ))
        assertEquals(600f, p.coord("x", 1200)!!, 0.01f)
        assertEquals(900f, p.coord("y", 1920)!!, 0.01f)
        assertEquals(1920f, p.coord("z", 1920)!!, 0.01f)
        assertEquals(250.5f, p.coord("w", 1920)!!, 0.01f)
        assertNull(p.coord("missing", 100))
    }

    @Test fun buildsMessagesTheServerAccepts() {
        val hello = Protocol.hello("tablet", "tok", "0.1.0", 34)
        assertEquals("hello", hello.type)
        assertEquals(JsonPrimitive(34), hello["android_sdk"])
        val step = Protocol.stepResult("r", 2, false, "click", "not found", skipped = false, durationMs = 5)
        assertEquals(JsonPrimitive("not found"), step["error"])
        assertNull(step["screenshot_b64"])
        val res = Protocol.flowResult("r", true, null, null, null)
        assertNull(res["failed_index"])
        assertEquals(JsonPrimitive(false), res["aborted"])
    }

    @Test fun garbageIsNull() {
        assertNull(Protocol.parse("{nope"))
        assertNull(Protocol.parse("[1,2]"))
    }
}
