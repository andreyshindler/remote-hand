package com.remotehand.agent

import android.app.Activity
import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.view.WindowManager
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Turns the screen on before a flow runs and keeps it on until [release].
 * Assumes the tablet has no secure lock screen (swipe/none); fails fast otherwise.
 */
class ScreenWaker(private val context: Context) {
    private val pm = context.getSystemService(PowerManager::class.java)
    private val km = context.getSystemService(KeyguardManager::class.java)
    private var lock: PowerManager.WakeLock? = null

    val isSecureLocked: Boolean get() = km.isKeyguardLocked && km.isKeyguardSecure
    val hasSecureLock: Boolean get() = km.isDeviceSecure

    /**
     * Wake the screen and dismiss a non-secure keyguard.
     * Throws [ActionException] when a secure lock screen is showing.
     */
    suspend fun wake(hand: HandService?, holdMs: Long = 15 * 60_000L) {
        acquire(holdMs)
        if (!pm.isInteractive || km.isKeyguardLocked) {
            if (isSecureLocked) {
                throw ActionException(
                    "a secure lock screen (PIN/pattern/password) is active; remove it in " +
                        "Settings → Security so the tablet can be automated"
                )
            }
            // A transparent activity with turnScreenOn/showWhenLocked wakes the screen and
            // dismisses the swipe keyguard. Start it from the accessibility service context,
            // which is allowed to start activities from the background.
            val starter: Context = hand ?: context
            try {
                starter.startActivity(
                    Intent(context, WakeActivity::class.java).addFlags(
                        Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION or
                            Intent.FLAG_ACTIVITY_EXCLUDE_FROM_RECENTS
                    )
                )
            } catch (e: Exception) {
                Log.w(TAG, "could not start WakeActivity", e)
            }
            withTimeoutOrNull(4000) {
                while (!pm.isInteractive || km.isKeyguardLocked) delay(100)
            }
            if (isSecureLocked) {
                throw ActionException("the lock screen is secure (PIN/pattern/password); remove it to allow automation")
            }
            if (!pm.isInteractive) throw ActionException("could not turn the screen on")
            delay(500)
        }
    }

    @Suppress("DEPRECATION")
    private fun acquire(holdMs: Long) {
        release()
        // SCREEN_BRIGHT + ACQUIRE_CAUSES_WAKEUP is deprecated but still the only way for a
        // service to turn the screen on and keep it on.
        lock = pm.newWakeLock(
            PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP or
                PowerManager.ON_AFTER_RELEASE,
            "RemoteHand:flow"
        ).apply {
            setReferenceCounted(false)
            acquire(holdMs)
        }
    }

    fun release() {
        lock?.let { if (it.isHeld) it.release() }
        lock = null
    }

    companion object {
        private const val TAG = "RH.Waker"
    }
}

/** Invisible activity that turns the screen on and dismisses a non-secure keyguard, then finishes. */
class WakeActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= 27) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        } else {
            @Suppress("DEPRECATION")
            window.addFlags(
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                    WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON or
                    WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD
            )
        }
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val km = getSystemService(KeyguardManager::class.java)
        if (km.isKeyguardLocked && !km.isKeyguardSecure) {
            km.requestDismissKeyguard(this, object : KeyguardManager.KeyguardDismissCallback() {
                override fun onDismissSucceeded() = finishSoon()
                override fun onDismissCancelled() = finishSoon()
                override fun onDismissError() = finishSoon()
            })
        }
        finishSoon(1500)
    }

    private fun finishSoon(delayMs: Long = 300) {
        Handler(Looper.getMainLooper()).postDelayed({ if (!isFinishing) finish() }, delayMs)
    }

    override fun finish() {
        super.finish()
        @Suppress("DEPRECATION")
        overridePendingTransition(0, 0)
    }
}
