package com.remotehand.agent

import android.content.Context
import android.content.SharedPreferences

/** Agent settings, stored in the app's private SharedPreferences. */
class Prefs(context: Context) {
    private val sp: SharedPreferences =
        context.applicationContext.getSharedPreferences("remotehand", Context.MODE_PRIVATE)

    var serverUrl: String
        get() = sp.getString(KEY_URL, "") ?: ""
        set(v) = sp.edit().putString(KEY_URL, v.trim()).apply()

    var deviceName: String
        get() = sp.getString(KEY_NAME, "tablet") ?: "tablet"
        set(v) = sp.edit().putString(KEY_NAME, v.trim()).apply()

    var token: String
        get() = sp.getString(KEY_TOKEN, "") ?: ""
        set(v) = sp.edit().putString(KEY_TOKEN, v.trim()).apply()

    /** Whether the agent should run (set when the user saves settings). */
    var enabled: Boolean
        get() = sp.getBoolean(KEY_ENABLED, false)
        set(v) = sp.edit().putBoolean(KEY_ENABLED, v).apply()

    val isConfigured: Boolean
        get() = serverUrl.isNotBlank() && token.isNotBlank() && deviceName.isNotBlank()

    /** Returns an error message, or null if the URL is acceptable. */
    fun validateUrl(url: String): String? {
        val u = url.trim()
        if (u.isEmpty()) return "Server URL is required"
        if (!u.startsWith("wss://")) return "Server URL must start with wss:// (TLS is required)"
        if (!u.substringAfter("wss://").contains('/')) return "Add the path, e.g. wss://host/ws/device"
        return null
    }

    companion object {
        private const val KEY_URL = "server_url"
        private const val KEY_NAME = "device_name"
        private const val KEY_TOKEN = "device_token"
        private const val KEY_ENABLED = "enabled"
    }
}
