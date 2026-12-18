package com.remotehand.agent

import android.Manifest
import android.annotation.SuppressLint
import android.app.KeyguardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.LocalActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

class MainActivity : ComponentActivity() {
    /** Bumped on every resume so status rows re-read system settings. */
    private val resumeTick = mutableIntStateOf(0)

    private val notificationPermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { resumeTick.intValue++ }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        val prefs = Prefs(this)
        if (prefs.enabled) AgentService.start(this)
        setContent {
            val dark = isSystemInDarkTheme()
            MaterialTheme(colorScheme = if (dark) darkColorScheme() else lightColorScheme()) {
                Surface(Modifier.fillMaxSize()) {
                    SettingsScreen(prefs, resumeTick.intValue)
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        resumeTick.intValue++
    }

    // -- system helpers --------------------------------------------------------

    fun openAccessibilitySettings() =
        startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))

    fun openAppInfo() = startActivity(
        Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName"))
    )

    @SuppressLint("BatteryLife") // the whole point of this app is to stay connected
    fun requestIgnoreBatteryOptimization() {
        try {
            startActivity(
                Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
            )
        } catch (e: Exception) {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }
    }

    fun requestNotifications() {
        if (Build.VERSION.SDK_INT >= 33) notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    fun isIgnoringBatteryOptimizations(): Boolean =
        getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(packageName)

    fun notificationsAllowed(): Boolean = Build.VERSION.SDK_INT < 33 ||
        ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
        PackageManager.PERMISSION_GRANTED

    fun hasSecureLock(): Boolean = getSystemService(KeyguardManager::class.java).isDeviceSecure
}

@Composable
private fun SettingsScreen(prefs: Prefs, tick: Int) {
    val activity = LocalActivity.current as MainActivity
    val agent = remember { Agent.get(activity) }
    val link by agent.connection.state.collectAsState()
    val handRunning by HandService.running.collectAsState()
    val scope = rememberCoroutineScope()

    var url by remember { mutableStateOf(prefs.serverUrl) }
    var name by remember { mutableStateOf(prefs.deviceName) }
    var token by remember { mutableStateOf(prefs.token) }
    var showToken by remember { mutableStateOf(false) }
    var message by remember { mutableStateOf<String?>(null) }
    var testing by remember { mutableStateOf(false) }

    // Re-evaluated whenever the activity resumes (tick changes).
    val accessibilityOn = remember(tick, handRunning) { Agent.isAccessibilityEnabled(activity) }
    val batteryIgnored = remember(tick) { activity.isIgnoringBatteryOptimizations() }
    val notificationsOk = remember(tick) { activity.notificationsAllowed() }
    val secureLock = remember(tick) { activity.hasSecureLock() }

    Box(Modifier.fillMaxSize().safeDrawingPadding(), contentAlignment = Alignment.TopCenter) {
        Column(
            Modifier.widthIn(max = 720.dp).fillMaxWidth().verticalScroll(rememberScrollState()).padding(20.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Text("RemoteHand agent", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)
            Text(
                "Keeps an outbound connection to your server and performs UI actions in other apps.",
                style = MaterialTheme.typography.bodyMedium,
            )

            // -- status ---------------------------------------------------------
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("Status", style = MaterialTheme.typography.titleMedium)
                    val (linkOk, linkText) = when (link.status) {
                        LinkStatus.CONNECTED -> true to "Connected"
                        LinkStatus.CONNECTING -> null to "Connecting…"
                        LinkStatus.AUTH_FAILED -> false to "Rejected: wrong device name or token"
                        LinkStatus.NOT_CONFIGURED -> false to "Not configured"
                        LinkStatus.DISCONNECTED -> false to ("Disconnected" + (link.detail?.let { ": $it" } ?: ""))
                    }
                    StatusRow("Server connection", linkOk, linkText)
                    StatusRow(
                        "Accessibility service", accessibilityOn,
                        if (accessibilityOn) (if (handRunning) "Enabled" else "Enabled (starting…)") else "Disabled",
                    )
                    StatusRow(
                        "Battery optimization", batteryIgnored,
                        if (batteryIgnored) "Ignored (good)" else "Active – the agent may be killed",
                    )
                    if (Build.VERSION.SDK_INT >= 33) {
                        StatusRow("Notifications", notificationsOk, if (notificationsOk) "Allowed" else "Not allowed")
                    }
                    StatusRow(
                        "Lock screen", !secureLock,
                        if (secureLock) "Secure lock set – flows can't unlock it" else "No secure lock (good)",
                    )
                }
            }

            // -- settings ---------------------------------------------------------
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("Server", style = MaterialTheme.typography.titleMedium)
                    OutlinedTextField(
                        value = url, onValueChange = { url = it }, singleLine = true,
                        label = { Text("Server URL") },
                        placeholder = { Text("wss://hand.example.com/ws/device") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    OutlinedTextField(
                        value = name, onValueChange = { name = it }, singleLine = true,
                        label = { Text("Device name") }, modifier = Modifier.fillMaxWidth(),
                    )
                    OutlinedTextField(
                        value = token, onValueChange = { token = it }, singleLine = true,
                        label = { Text("Device token") },
                        visualTransformation = if (showToken) VisualTransformation.None else PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                        trailingIcon = {
                            TextButton(onClick = { showToken = !showToken }) { Text(if (showToken) "Hide" else "Show") }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        Button(
                            enabled = !testing,
                            onClick = {
                                val err = prefs.validateUrl(url) ?: when {
                                    name.isBlank() -> "Device name is required"
                                    token.isBlank() -> "Device token is required"
                                    else -> null
                                }
                                if (err != null) {
                                    message = "⚠️ $err"
                                    return@Button
                                }
                                prefs.serverUrl = url
                                prefs.deviceName = name
                                prefs.token = token
                                prefs.enabled = true
                                testing = true
                                message = "Connecting…"
                                val before = agent.connection.state.value.attempt
                                AgentService.start(activity)
                                agent.connection.reconnectNow()
                                scope.launch {
                                    // Outcome of the next connection attempt (not the one being closed).
                                    val final = withTimeoutOrNull(15_000) {
                                        agent.connection.state.first {
                                            it.attempt > before && it.status != LinkStatus.CONNECTING
                                        }
                                    }
                                    message = when (final?.status) {
                                        LinkStatus.CONNECTED -> "✅ Connected and authenticated"
                                        LinkStatus.AUTH_FAILED -> "❌ Server rejected the device name or token"
                                        LinkStatus.DISCONNECTED -> "❌ Could not connect: ${final.detail}"
                                        else -> "⌛ No answer from the server yet (still retrying)"
                                    }
                                    testing = false
                                }
                            },
                        ) { Text("Save & test connection") }
                        if (prefs.enabled) {
                            OutlinedButton(onClick = {
                                prefs.enabled = false
                                AgentService.stop(activity)
                                message = "Agent stopped"
                            }) { Text("Stop agent") }
                        }
                    }
                    message?.let { Text(it, style = MaterialTheme.typography.bodyMedium) }
                }
            }

            // -- permissions ------------------------------------------------------
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("Permissions", style = MaterialTheme.typography.titleMedium)
                    OutlinedButton(onClick = { activity.openAccessibilitySettings() }, modifier = Modifier.fillMaxWidth()) {
                        Text("Open Accessibility settings")
                    }
                    OutlinedButton(onClick = { activity.requestIgnoreBatteryOptimization() }, modifier = Modifier.fillMaxWidth()) {
                        Text("Request ignore battery optimization")
                    }
                    if (Build.VERSION.SDK_INT >= 33 && !notificationsOk) {
                        OutlinedButton(onClick = { activity.requestNotifications() }, modifier = Modifier.fillMaxWidth()) {
                            Text("Allow notifications")
                        }
                    }
                }
            }

            if (Build.VERSION.SDK_INT >= 33 && !accessibilityOn) {
                Card(
                    Modifier.fillMaxWidth(),
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.tertiaryContainer),
                ) {
                    Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Text("Android 13+: allow restricted settings first", fontWeight = FontWeight.SemiBold)
                        Text(
                            "Apps installed from an APK can't be enabled in Accessibility until you allow it:\n" +
                                "1. Open App info (button below)\n" +
                                "2. Tap ⋮ (top right) → \"Allow restricted settings\" and confirm\n" +
                                "3. Come back and tap \"Open Accessibility settings\" → RemoteHand → On\n" +
                                "If the ⋮ menu has no such item, first try to enable RemoteHand in " +
                                "Accessibility once (it will be blocked), then check App info again.",
                            style = MaterialTheme.typography.bodyMedium,
                        )
                        TextButton(onClick = { activity.openAppInfo() }) { Text("Open App info") }
                    }
                }
            }

            Text(
                "Version ${AgentConnection.appVersion(activity)} · Android ${Build.VERSION.RELEASE} (API ${Build.VERSION.SDK_INT})",
                style = MaterialTheme.typography.bodySmall,
            )
            Spacer(Modifier.size(12.dp))
        }
    }
}

@Composable
private fun StatusRow(label: String, ok: Boolean?, value: String) {
    val color = when (ok) {
        true -> Color(0xFF2E7D32)
        false -> Color(0xFFC62828)
        null -> Color(0xFFF9A825)
    }
    Row(verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.size(12.dp).background(color, CircleShape))
        Spacer(Modifier.width(10.dp))
        Column {
            Text(label, style = MaterialTheme.typography.labelLarge)
            Text(value, style = MaterialTheme.typography.bodySmall)
        }
    }
}
