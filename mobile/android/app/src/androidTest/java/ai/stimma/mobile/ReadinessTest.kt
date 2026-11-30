package ai.stimma.mobile

import android.content.Intent
import android.content.pm.ActivityInfo
import android.content.res.Configuration
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.WebView
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ActivityScenario
import androidx.test.platform.app.InstrumentationRegistry
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** A downloaded interface fixture exercises the real native bridge and WebView. */
class ReadinessTest {
    @Test fun liveDevFrontendMenuBridgeResumeAndDisconnect() {
        MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest) = MockResponse()
                    .addHeader("Content-Type", "text/html").setBody(html)
            }
            server.start()
            val context = InstrumentationRegistry.getInstrumentation().targetContext
            val intent = Intent(context, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
            ActivityScenario.launch<MainActivity>(intent).use { scenario ->
                eventually { evaluate(scenario, "Boolean(document.querySelector('[aria-label=\"Connection options\"]'))") == "true" }
                evaluate(scenario, "document.querySelector('[aria-label=\"Connection options\"]').click()")
                eventually { evaluate(scenario, "Array.from(document.querySelectorAll('[role=menuitem]')).some(e=>e.textContent==='Dev server')") == "true" }
                evaluate(scenario, "Array.from(document.querySelectorAll('[role=menuitem]')).find(e=>e.textContent==='Dev server').click()")
                eventually { evaluate(scenario, "Boolean(document.getElementById('dev-server-address'))") == "true" }
                evaluate(scenario, "(()=>{const input=document.getElementById('dev-server-address');input.value='127.0.0.1:${server.port}';input.dispatchEvent(new Event('input',{bubbles:true}));})()")
                evaluate(scenario, "document.getElementById('dev-server-panel').requestSubmit()")
                eventually { evaluate(scenario, "typeof window.native") == "\"function\"" }
                command(scenario, "getState")
                assertEquals("\"http://127.0.0.1:${server.port}\"", evaluate(scenario, "location.origin"))
                evaluate(scenario, "window.retainedDraft='kept'")
                scenario.moveToState(Lifecycle.State.CREATED)
                scenario.moveToState(Lifecycle.State.RESUMED)
                assertEquals("\"kept\"", evaluate(scenario, "retainedDraft"))
                evaluate(scenario, "native('disconnect')")
                eventually { evaluate(scenario, "Boolean(document.querySelector('[aria-label=\"Connection options\"]'))") == "true" }
            }
        }
    }

    private val html = """
        <!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
        <body>Phone readiness fixture<audio></audio><iframe src="/api/provider-manage/test/"></iframe><script>
        window.initialPreference=localStorage.getItem('readiness-test');
        window.replies={};let sequence=0;
        stimmaAndroid.onmessage=e=>{const r=JSON.parse(e.data);replies[r.id]=r};
        window.native=(method,args={})=>{const id=++sequence;stimmaAndroid.postMessage(JSON.stringify({id,method,args}));return id};
        window.events=[];
        for(const name of ['app-active','media-interruption','transport-resumed','transport-state'])
          window.addEventListener('stimma:'+name,e=>events.push([name,e.detail]));
        // An older UI package's resume handler: it asks getState and replaces its socket itself on "ready".
        window.addEventListener('stimma:app-active',e=>{if(!e.detail)return;const id=native('getState');const t=setInterval(()=>{const r=replies[id];if(!r)return;clearInterval(t);if(r.result&&r.result.connectionState==='ready')events.push(['transport-resumed','synthesized'])},5)});
        native('interfaceReady');
        </script></body>
    """.trimIndent()

    private fun fixture(work: (ActivityScenario<MainActivity>) -> Unit) {
        val panel = "<html><body>Provider controls<button>Manage</button></body></html>"
        val helpers = ProtocolTest()
        val archive = helpers.archive("index.html" to html)
        val manifest = helpers.manifest(archive, html.toByteArray().size)
        MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse = when {
                    request.path == "/api/mobile-ui/manifest" -> MockResponse().setBody(Buffer().write(manifest))
                    request.path?.startsWith("/api/mobile-ui/packages/") == true -> MockResponse().setBody(Buffer().write(archive))
                    request.path == "/api/provider-manage/test/" -> MockResponse().addHeader("Content-Type", "text/html").setBody(panel)
                    request.path == "/api/profiles" -> MockResponse().setBody("[]")
                    request.path == "/api/multi-device/health" -> MockResponse().setBody("{\"status\":\"ok\"}")
                    // Answers only after a pause, as a real upload of a phone photo does.
                    request.path == "/api/slow-upload" -> MockResponse().setBody("stored ${request.bodySize}").setHeadersDelay(3, TimeUnit.SECONDS)
                    else -> MockResponse().setResponseCode(404)
                }
            }
            server.start()
            val context = InstrumentationRegistry.getInstrumentation().targetContext
            val intent = Intent(context, MainActivity::class.java).putExtra("localBackendPort", server.port)
            ActivityScenario.launch<MainActivity>(intent).use { scenario ->
                eventually { evaluate(scenario, "typeof window.native") == "\"function\"" }
                work(scenario)
            }
        }
    }

    private fun views(view: View): List<WebView> = when (view) {
        is WebView -> listOf(view)
        is ViewGroup -> (0 until view.childCount).flatMap { views(view.getChildAt(it)) }
        else -> emptyList()
    }
    private fun evaluate(scenario: ActivityScenario<MainActivity>, script: String): String {
        val results = LinkedBlockingQueue<String>()
        scenario.onActivity { activity ->
            views(activity.window.decorView).first { it.visibility == View.VISIBLE }.evaluateJavascript(script) { results.offer(it) }
        }
        return results.poll(5, TimeUnit.SECONDS) ?: error("No script result")
    }
    private fun eventually(ready: () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(20)
        while (!ready()) { check(System.nanoTime() < deadline) { "Timed out waiting for phone state" }; Thread.sleep(100) }
    }
    private fun command(scenario: ActivityScenario<MainActivity>, method: String, args: String = "{}") {
        val id = evaluate(scenario, "native('$method',$args)")
        eventually { evaluate(scenario, "Boolean(replies[$id])") == "true" }
        assertEquals("null", evaluate(scenario, "replies[$id].error"))
    }

    @Test fun rotationSleepBackAndProviderFramesKeepTheMountedPage() = fixture { scenario ->
        var original: MainActivity? = null
        scenario.onActivity { original = it; assertEquals(android.media.AudioManager.STREAM_MUSIC, it.volumeControlStream); assertEquals(ActivityInfo.SCREEN_ORIENTATION_PORTRAIT, it.requestedOrientation) }
        evaluate(scenario, "history.pushState({},'', '/collection/test');window.draft='kept';window.drawer=true;window.addEventListener('keydown',e=>{if(e.key==='Escape'&&drawer){e.preventDefault();drawer=false}})")
        command(scenario, "setSlideshowActive", "{active:true}")
        command(scenario, "setKeepAwake", "{active:true}")
        scenario.onActivity {
            assertEquals(ActivityInfo.SCREEN_ORIENTATION_SENSOR, it.requestedOrientation)
            assertTrue(it.window.attributes.flags and WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON != 0)
            it.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE
        }
        eventually {
            var landscape = false
            scenario.onActivity { landscape = it.resources.configuration.orientation == Configuration.ORIENTATION_LANDSCAPE }
            landscape
        }
        scenario.onActivity { assertSame(original, it) }
        assertEquals("\"kept\"", evaluate(scenario, "draft"))
        assertEquals("\"/collection/test\"", evaluate(scenario, "location.pathname"))
        assertEquals("true", evaluate(scenario, "drawer"))
        eventually { evaluate(scenario, "Boolean(document.querySelector('iframe').contentDocument?.querySelector('button'))") == "true" }
        evaluate(scenario, "window.pauses=0;document.querySelector('audio').pause=()=>pauses++")
        scenario.moveToState(Lifecycle.State.CREATED)
        scenario.onActivity { assertEquals(0, it.window.attributes.flags and WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) }
        scenario.moveToState(Lifecycle.State.RESUMED)
        eventually { evaluate(scenario, "pauses>0 && events.some(e=>e[0]==='app-active'&&e[1]===false) && events.some(e=>e[0]==='app-active'&&e[1]===true)") == "true" }
        // One recovery generation: checked through the page's own path, then ready exactly once, and one
        // socket replacement in total from native transport-resumed and the older UI's own getState handler.
        val states = "events.filter(e=>e[0]==='transport-state').map(e=>e[1])"
        eventually { evaluate(scenario, "(()=>{const s=$states;const i=s.findLastIndex(x=>x.phase==='checking');return i>=0&&s.at(-1).phase==='ready'&&s.at(-1).generation===s[i].generation})()") == "true" }
        Thread.sleep(500)
        assertEquals("1", evaluate(scenario, "events.filter(e=>e[0]==='transport-resumed').length"))
        assertEquals("\"ready\"", evaluate(scenario, "$states.at(-1).phase"))
        assertEquals("\"kept\"", evaluate(scenario, "draft"))
        scenario.onActivity { it.onBackPressedDispatcher.onBackPressed() }
        eventually { evaluate(scenario, "drawer") == "false" }
        assertEquals("\"/collection/test\"", evaluate(scenario, "location.pathname"))
        command(scenario, "setKeepAwake", "{active:false}")
        scenario.onActivity { assertEquals(0, it.window.attributes.flags and WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) }
        command(scenario, "setSlideshowActive", "{active:false}")
        scenario.onActivity { assertEquals(ActivityInfo.SCREEN_ORIENTATION_PORTRAIT, it.requestedOrientation) }
        assertEquals("\"kept\"", evaluate(scenario, "draft"))
    }

    @Test fun privacyProtectionSetsFlagSecureAndHoldsNativeCoverUntilResumeConfirms() = fixture { scenario ->
        fun coverVisibility(activity: MainActivity): Int {
            val field = MainActivity::class.java.getDeclaredField("privacyCover").apply { isAccessible = true }
            return (field.get(activity) as View).visibility
        }
        scenario.onActivity {
            assertEquals(0, it.window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE)
            assertEquals(View.GONE, coverVisibility(it))
        }
        command(scenario, "setPrivacyProtection", "{enabled:true}")
        scenario.onActivity {
            assertTrue(it.window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE != 0)
            assertEquals(View.GONE, coverVisibility(it))
        }
        scenario.moveToState(Lifecycle.State.CREATED)
        scenario.onActivity {
            assertTrue(it.window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE != 0)
            assertEquals(View.VISIBLE, coverVisibility(it))
        }
        // Returning to foreground keeps the native cover up until JS confirms with the active token.
        scenario.moveToState(Lifecycle.State.RESUMED)
        scenario.onActivity { assertEquals(View.VISIBLE, coverVisibility(it)) }
        eventually { evaluate(scenario, "typeof window.__stimmaPrivacyToken === 'number'") == "true" }
        val token = evaluate(scenario, "window.__stimmaPrivacyToken")
        command(scenario, "privacyReady", "{token:${token.toLong() - 1}}")
        scenario.onActivity { assertEquals(View.VISIBLE, coverVisibility(it)) }
        command(scenario, "privacyReady", "{token:$token}")
        scenario.onActivity {
            assertEquals(View.GONE, coverVisibility(it))
            assertTrue(it.window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE != 0)
        }
        command(scenario, "setPrivacyProtection", "{enabled:false}")
        scenario.onActivity {
            assertEquals(0, it.window.attributes.flags and WindowManager.LayoutParams.FLAG_SECURE)
            assertEquals(View.GONE, coverVisibility(it))
        }
    }

    @Test fun cancellingShareDoesNotReportAnExportAndHeadphoneRemovalPausesMedia() = fixture { scenario ->
        evaluate(scenario, "window.pauses=0;document.querySelector('audio').pause=()=>pauses++")
        scenario.onActivity {
            // Android reserves this broadcast to the OS; exercise its registered
            // receiver directly without impersonating a hardware event.
            val field = MainActivity::class.java.getDeclaredField("events").apply { isAccessible = true }
            (field.get(it) as android.content.BroadcastReceiver).onReceive(it, Intent(android.media.AudioManager.ACTION_AUDIO_BECOMING_NOISY))
        }
        eventually { evaluate(scenario, "pauses>0 && events.some(e=>e[0]==='media-interruption')") == "true" }
        val id = evaluate(scenario, "native('share',{filename:'test.txt',bytes:[104,105]})")
        eventually { scenario.state != Lifecycle.State.RESUMED }
        InstrumentationRegistry.getInstrumentation().sendKeyDownUpSync(android.view.KeyEvent.KEYCODE_BACK)
        eventually { scenario.state == Lifecycle.State.RESUMED }
        eventually { evaluate(scenario, "Boolean(replies[$id])") == "true" }
        assertEquals("false", evaluate(scenario, "replies[$id].result"))
        assertEquals("null", evaluate(scenario, "replies[$id].error"))
    }

    @Test fun uploadsStartedBeforeASheetOpensFinishBehindIt() = fixture { scenario ->
        // Picking the next photo opens a system sheet over Stimma while the last one is still uploading.
        val before = evaluate(scenario, "events.length")
        evaluate(scenario, "fetch('/api/slow-upload',{method:'POST',body:'x'.repeat(200000)}).then(r=>r.text().then(t=>window.upload=r.status+' '+t),e=>window.upload='failed '+e)")
        val id = evaluate(scenario, "native('share',{filename:'next.txt',base64:'aGk='})")
        eventually { scenario.state != Lifecycle.State.RESUMED }
        Thread.sleep(1000)
        InstrumentationRegistry.getInstrumentation().sendKeyDownUpSync(android.view.KeyEvent.KEYCODE_BACK)
        eventually { scenario.state == Lifecycle.State.RESUMED }
        eventually { evaluate(scenario, "Boolean(replies[$id]) && typeof upload === 'string'") == "true" }
        assertEquals("\"200 stored 200000\"", evaluate(scenario, "upload"))
        // Nothing was suspended, so coming back runs no connection recovery.
        assertEquals("0", evaluate(scenario, "events.slice($before).filter(e=>e[0]==='transport-state'&&e[1].phase==='checking').length"))
    }

    @Test fun pdfOpensThePrintDialogAndAnswersWhenItCloses() = fixture { scenario ->
        val id = evaluate(scenario, "native('printFile',{filename:'cards.pdf',base64:'$PDF'})")
        eventually { scenario.state != Lifecycle.State.RESUMED }
        InstrumentationRegistry.getInstrumentation().sendKeyDownUpSync(android.view.KeyEvent.KEYCODE_BACK)
        eventually { scenario.state == Lifecycle.State.RESUMED }
        eventually { evaluate(scenario, "Boolean(replies[$id])") == "true" }
        assertEquals("null", evaluate(scenario, "replies[$id].error"))
        val refused = evaluate(scenario, "native('printFile',{filename:'notes.txt',base64:'aGk='})")
        eventually { evaluate(scenario, "Boolean(replies[$refused])") == "true" }
        assertEquals("\"Only PDFs print directly.\"", evaluate(scenario, "replies[$refused].error"))
    }

    @Test fun preferencesRestoreBeforePageScriptsAcrossNewPortsAndStayIsolated() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        LocalPreferences(context, "emulator", "emulator").save(org.json.JSONObject())
        fixture { scenario ->
            evaluate(scenario, "localStorage.setItem('readiness-test','saved')")
            eventually { LocalPreferences(context, "emulator", "emulator").load().optString("readiness-test") == "saved" }
            evaluate(scenario, "location.reload()")
            eventually { evaluate(scenario, "window.initialPreference") == "\"saved\"" }
        }
        fixture { scenario -> assertEquals("\"saved\"", evaluate(scenario, "window.initialPreference")) }
        assertFalse(LocalPreferences(context, "another-account", "emulator").load().has("readiness-test"))
        assertFalse(LocalPreferences(context, "emulator", "another-server").load().has("readiness-test"))
        LocalPreferences(context, "emulator", "emulator").save(org.json.JSONObject())
    }

    private companion object {
        /** A one-page, blank US Letter PDF. */
        const val PDF = "JVBERi0xLjQKMSAwIG9iago8PCAvVHlwZSAvQ2F0YWxvZyAvUGFnZXMgMiAwIFIgPj4KZW5kb2JqCjIgMCBvYmoKPDwgL1R5cGUgL1BhZ2VzIC9LaWRzIFszIDAgUl0gL0NvdW50IDEgPj4KZW5kb2JqCjMgMCBvYmoKPDwgL1R5cGUgL1BhZ2UgL1BhcmVudCAyIDAgUiAvTWVkaWFCb3ggWzAgMCA2MTIgNzkyXSA+PgplbmRvYmoKeHJlZgowIDQKMDAwMDAwMDAwMCA2NTUzNSBmIAowMDAwMDAwMDA5IDAwMDAwIG4gCjAwMDAwMDAwNTggMDAwMDAgbiAKMDAwMDAwMDExNSAwMDAwMCBuIAp0cmFpbGVyCjw8IC9TaXplIDQgL1Jvb3QgMSAwIFIgPj4Kc3RhcnR4cmVmCjE4NgolJUVPRgo="
    }
}
