package com.remotehand.agent

import android.content.Context
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.ConcurrentHashMap

/**
 * Runs one flow at a time: sends a step_result after every step and a
 * flow_result (with a final screenshot) at the end. ``confirm`` steps pause
 * until the server answers with confirm_response.
 */
class FlowEngine(
    private val context: Context,
    private val scope: CoroutineScope,
    private val connection: AgentConnection,
) {
    private val waker = ScreenWaker(context)
    private val confirmations = ConcurrentHashMap<String, CompletableDeferred<Boolean>>()

    @Volatile private var job: Job? = null
    @Volatile var currentRunId: String? = null
        private set

    val busy: Boolean get() = job?.isActive == true

    private class Aborted(message: String) : CancellationException(message)

    fun start(runId: String, flow: FlowSpec) {
        val running = currentRunId
        if (busy && running != null) {
            connection.send(
                Protocol.flowResult(runId, ok = false, failedIndex = null,
                    error = "device is busy with run $running", screenshotB64 = null),
                buffer = true,
            )
            return
        }
        currentRunId = runId
        job = scope.launch { run(runId, flow) }
    }

    fun abort(runId: String?) {
        val j = job ?: return
        if (runId != null && runId != currentRunId) return
        Log.i(TAG, "abort requested for ${currentRunId}")
        j.cancel(Aborted("aborted by server"))
    }

    fun onConfirmResponse(runId: String, approved: Boolean) {
        confirmations[runId]?.complete(approved)
    }

    private suspend fun run(runId: String, flow: FlowSpec) {
        Log.i(TAG, "run $runId: ${flow.name} (${flow.steps.size} steps)")
        var index = -1
        try {
            val hand = HandService.instance
                ?: return finish(runId, false, null,
                    "Accessibility service is not enabled on the device (Settings → Accessibility → RemoteHand)",
                    withScreenshot = false)
            try {
                waker.wake(hand)
            } catch (e: ActionException) {
                return finish(runId, false, null, e.message, withScreenshot = false)
            }
            val actions = Actions(hand)
            for ((i, step) in flow.steps.withIndex()) {
                index = i
                val started = System.currentTimeMillis()
                val outcome = if (step.action == "confirm") confirm(runId, i, step, hand)
                else runStep(step, actions)
                val took = System.currentTimeMillis() - started
                val skipped = !outcome.ok && step.optional
                connection.send(
                    Protocol.stepResult(runId, i, outcome.ok, step.action, outcome.error, skipped,
                        took, outcome.screenshotB64),
                    buffer = true,
                )
                if (!outcome.ok && !step.optional) {
                    val declined = step.action == "confirm"
                    return finish(runId, false, i, outcome.error ?: "step failed", aborted = declined)
                }
            }
            finish(runId, true, null, null)
        } catch (e: CancellationException) {
            withContext(NonCancellable) {
                finish(runId, false, index.takeIf { it >= 0 }, e.message ?: "aborted", aborted = true)
            }
            if (e !is Aborted) throw e
        } catch (e: Exception) {
            Log.e(TAG, "run $runId crashed", e)
            finish(runId, false, index.takeIf { it >= 0 }, "agent error: ${e.message ?: e.javaClass.simpleName}")
        } finally {
            waker.release()
            confirmations.remove(runId)
            if (currentRunId == runId) currentRunId = null
        }
    }

    /** Runs a step with its timeout and retries. */
    private suspend fun runStep(step: StepSpec, actions: Actions): StepOutcome {
        val timeout = if (step.action == "sleep") maxOf(step.timeoutMs, (step.params.long("ms") ?: 0) + 5_000)
        else step.timeoutMs
        var last: StepOutcome = StepOutcome.fail("not run")
        for (attempt in 0..step.retries) {
            if (attempt > 0) delay(RETRY_DELAY_MS)
            last = try {
                withTimeoutOrNull(timeout) { actions.execute(step) }
                    ?: StepOutcome.fail("timed out after ${timeout} ms: ${actions.hint ?: step.action}")
            } catch (e: ActionException) {
                StepOutcome.fail(e.message ?: "failed")
            }
            if (last.ok) return last
            Log.i(TAG, "step ${step.action} attempt ${attempt + 1} failed: ${last.error}")
        }
        return last
    }

    private suspend fun confirm(runId: String, index: Int, step: StepSpec, hand: HandService): StepOutcome {
        val message = step.params.str("message") ?: "Continue?"
        val shot = try {
            hand.screenshotB64(maxDim = 1280)
        } catch (e: Exception) {
            null
        }
        val answer = CompletableDeferred<Boolean>()
        confirmations[runId] = answer
        connection.send(Protocol.confirmRequest(runId, index, message, shot, step.timeoutMs), buffer = true)
        val approved = withTimeoutOrNull(step.timeoutMs) { answer.await() }
        confirmations.remove(runId)
        return when (approved) {
            true -> StepOutcome.OK
            false -> StepOutcome.fail("confirmation declined")
            null -> StepOutcome.fail("confirmation timed out after ${step.timeoutMs / 1000} s")
        }
    }

    private suspend fun finish(
        runId: String, ok: Boolean, failedIndex: Int?, error: String?,
        aborted: Boolean = false, withScreenshot: Boolean = true,
    ) {
        val shot = if (withScreenshot) {
            try {
                HandService.instance?.screenshotB64()
            } catch (e: Exception) {
                null
            }
        } else null
        Log.i(TAG, "run $runId finished ok=$ok error=$error")
        connection.send(Protocol.flowResult(runId, ok, failedIndex, error, shot, aborted), buffer = true)
    }

    companion object {
        private const val TAG = "RH.Engine"
        private const val RETRY_DELAY_MS = 700L
    }
}
