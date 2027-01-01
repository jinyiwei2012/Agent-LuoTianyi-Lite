package com.agentluo.probe

import android.content.Context
import android.content.BroadcastReceiver
import android.content.Intent
import android.content.IntentFilter
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import expo.modules.kotlin.Promise
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import java.util.UUID
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.Executors

class Completion(private val promise: Promise) {
    fun complete(result: String) = promise.resolve(result)
    fun fail(message: String) = promise.reject("LITE_ERROR", message, null)
}

internal object Engine {
    private val dispatch = Executors.newSingleThreadExecutor()
    private var host: PyObject? = null
    private val nextClientEpoch = AtomicLong(0)
    fun allocateClientEpoch(): String = "${nextClientEpoch.incrementAndGet()}:${UUID.randomUUID()}"
    @Volatile private var device: Device? = null
    @Synchronized fun bind(context: Context): Device {
        return device ?: Device(context.applicationContext).also { device = it }
    }
    fun submit(context: Context, channel: String, json: String, promise: Promise) {
        val app = context.applicationContext
        dispatch.execute {
            try {
                val runtime = host ?: run {
                    if (!Python.isStarted()) Python.start(AndroidPlatform(app))
                    Python.getInstance().getModule("mobile_host")
                        .callAttr("Host", app.filesDir.absolutePath, bind(app))
                        .also { host = it }
                }
                runtime.callAttr("submit", channel, json, Completion(promise))
            } catch (e: Exception) {
                android.util.Log.e("LiteRuntime", "启动失败 " + e.javaClass.simpleName)
                promise.reject("LITE_INIT", "本机运行时未能初始化", null)
            }
        }
    }
    fun signal(id: String, state: String, position: Long, level: Double) {
        dispatch.execute { host?.callAttr("audio", id, state, position, level) }
    }
    fun visibility(enabled: Boolean) {
        device?.foreground(enabled)
        dispatch.execute { host?.callAttr("visibility", enabled) }
    }
}

class RuntimeModule : Module() {
    private val context get() = requireNotNull(appContext.reactContext)
    private val listener: (String) -> Unit = { sendEvent("onEvent", mapOf("json" to it)) }
    private lateinit var device: Device
    private var resumed = false
    private val screen = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            Engine.visibility(resumed && intent.action != Intent.ACTION_SCREEN_OFF)
        }
    }

    override fun definition() = ModuleDefinition {
        Name("LiteHost")
        Events("onEvent")
        OnCreate {
            device = Engine.bind(context)
            device.events = listener
            resumed = (appContext.currentActivity as? LifecycleOwner)?.lifecycle?.currentState == Lifecycle.State.RESUMED
            ContextCompat.registerReceiver(context.applicationContext, screen, IntentFilter().apply {
                addAction(Intent.ACTION_SCREEN_OFF)
                addAction(Intent.ACTION_SCREEN_ON)
                addAction(Intent.ACTION_USER_PRESENT)
            }, ContextCompat.RECEIVER_NOT_EXPORTED)
            Engine.visibility(resumed)
        }
        OnActivityEntersForeground { resumed = true; Engine.visibility(true) }
        OnActivityEntersBackground { resumed = false; Engine.visibility(false) }
        OnDestroy {
            device.unregister(screen)
            if (device.events === listener) {
                device.events = null
                Engine.visibility(false)
            }
        }
        AsyncFunction("pick") { kind: String, token: String, promise: Promise ->
            val activity = requireNotNull(appContext.currentActivity)
            activity.runOnUiThread { device.documents.pick(activity, kind, token, promise) }
        }
        OnActivityResult { _, result ->
            device.documents.result(result.requestCode, result.resultCode, result.data?.data)
        }
        Function("theme") { device.theme() }
        Function("setTheme") { dark: Boolean -> device.setTheme(dark) }
        // Called synchronously once by each JS module evaluation. The process-wide
        // sequence orders old and new JS contexts even when attach calls are delayed.
        Function("newClientEpoch") { Engine.allocateClientEpoch() }
        AsyncFunction("attach") { clientEpoch: String, promise: Promise ->
            Engine.submit(context, "attach", clientEpoch, promise)
        }
        AsyncFunction("invoke") { json: String, promise: Promise -> Engine.submit(context, "invoke", json, promise) }
        AsyncFunction("configure") { json: String, promise: Promise -> Engine.submit(context, "configure", json, promise) }
    }
}
