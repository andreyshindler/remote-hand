package com.remotehand.agent

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put

/** JSON messages exchanged with the server. See docs/protocol.md. */
object Protocol {
    val json = Json {
        ignoreUnknownKeys = true
        explicitNulls = false
        encodeDefaults = true
    }

    const val CLOSE_AUTH_FAILED = 4401
    const val CLOSE_PROTOCOL_ERROR = 4400
    const val CLOSE_REPLACED = 4409

    fun parse(text: String): JsonObject? =
        try {
            json.parseToJsonElement(text) as? JsonObject
        } catch (e: Exception) {
            null
        }

    fun hello(device: String, token: String, appVersion: String, sdk: Int) = buildJsonObject {
        put("type", "hello")
        put("device", device)
        put("token", token)
        put("app_version", appVersion)
        put("android_sdk", sdk)
    }

    fun pong() = buildJsonObject { put("type", "pong") }

    fun stepResult(
        runId: String, index: Int, ok: Boolean, action: String, error: String?,
        skipped: Boolean, durationMs: Long, screenshotB64: String? = null,
    ) = buildJsonObject {
        put("type", "step_result")
        put("run_id", runId)
        put("index", index)
        put("ok", ok)
        put("action", action)
        if (error != null) put("error", error)
        put("skipped", skipped)
        put("duration_ms", durationMs)
        if (screenshotB64 != null) put("screenshot_b64", screenshotB64)
    }

    fun flowResult(
        runId: String, ok: Boolean, failedIndex: Int?, error: String?,
        screenshotB64: String?, aborted: Boolean = false,
    ) = buildJsonObject {
        put("type", "flow_result")
        put("run_id", runId)
        put("ok", ok)
        if (failedIndex != null) put("failed_index", failedIndex)
        if (error != null) put("error", error)
        if (screenshotB64 != null) put("screenshot_b64", screenshotB64)
        put("aborted", aborted)
    }

    fun confirmRequest(runId: String, index: Int, message: String, screenshotB64: String?, timeoutMs: Long) =
        buildJsonObject {
            put("type", "confirm_request")
            put("run_id", runId)
            put("index", index)
            put("message", message)
            if (screenshotB64 != null) put("screenshot_b64", screenshotB64)
            put("timeout_ms", timeoutMs)
        }

    fun screenshot(reqId: String, b64: String?, error: String?) = buildJsonObject {
        put("type", "screenshot")
        put("req_id", reqId)
        if (b64 != null) put("b64", b64)
        if (error != null) put("error", error)
    }

    fun uiDump(reqId: String, tree: JsonElement?, error: String?) = buildJsonObject {
        put("type", "ui_dump")
        put("req_id", reqId)
        put("tree", tree ?: JsonNull)
        if (error != null) put("error", error)
    }

    fun status(accessibility: Boolean, battery: Int?, charging: Boolean?, busy: Boolean) = buildJsonObject {
        put("type", "status")
        put("accessibility", accessibility)
        if (battery != null) put("battery", battery)
        if (charging != null) put("charging", charging)
        put("busy", busy)
    }
}

// ---------------------------------------------------------------------------
// Flow definitions as sent by the server (already validated there).
// ---------------------------------------------------------------------------

@Serializable
data class FlowSpec(
    val name: String = "",
    val steps: List<StepSpec> = emptyList(),
)

@Serializable
data class StepSpec(
    val action: String,
    val params: JsonObject = JsonObject(emptyMap()),
    @SerialName("timeout_ms") val timeoutMs: Long = 10_000,
    val retries: Int = 1,
    val optional: Boolean = false,
)

@Serializable
data class Selector(
    val text: String? = null,
    val textContains: String? = null,
    val resourceId: String? = null,
    val contentDesc: String? = null,
    val descContains: String? = null,
    val className: String? = null,
    val index: Int = 0,
) {
    val isEmpty: Boolean
        get() = text == null && textContains == null && resourceId == null &&
            contentDesc == null && descContains == null && className == null

    override fun toString(): String = buildList {
        text?.let { add("text='$it'") }
        textContains?.let { add("textContains='$it'") }
        resourceId?.let { add("resourceId='$it'") }
        contentDesc?.let { add("contentDesc='$it'") }
        descContains?.let { add("descContains='$it'") }
        className?.let { add("className='$it'") }
        if (index > 0) add("index=$index")
    }.joinToString(", ")

    companion object {
        fun from(obj: JsonObject?): Selector? =
            obj?.let { Protocol.json.decodeFromJsonElement(serializer(), it) }?.takeIf { !it.isEmpty }
    }
}

// Small helpers for reading step parameters.
fun JsonObject.str(key: String): String? = (this[key] as? JsonPrimitive)?.contentOrNull
fun JsonObject.bool(key: String, default: Boolean = false): Boolean =
    (this[key] as? JsonPrimitive)?.booleanOrNull ?: default
fun JsonObject.long(key: String): Long? = (this[key] as? JsonPrimitive)?.longOrNull
fun JsonObject.int(key: String, default: Int): Int = long(key)?.toInt() ?: default
fun JsonObject.obj(key: String): JsonObject? = this[key] as? JsonObject
val JsonObject.type: String? get() = this["type"]?.jsonPrimitive?.contentOrNull

/**
 * A coordinate from a flow: integers are pixels, decimals in [0, 1] are a
 * fraction of the screen size (``0.5`` = middle).
 */
fun JsonObject.coord(key: String, screenSize: Int): Float? {
    val p = this[key] as? JsonPrimitive ?: return null
    val d = p.doubleOrNull ?: return null
    val isFraction = p.content.contains('.') && d in 0.0..1.0
    return if (isFraction) (d * screenSize).toFloat() else d.toFloat()
}
