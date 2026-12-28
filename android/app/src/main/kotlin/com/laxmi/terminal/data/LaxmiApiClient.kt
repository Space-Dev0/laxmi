package com.laxmi.terminal.data

import com.laxmi.terminal.model.AuthActionResponse
import com.laxmi.terminal.model.ChartBundle
import com.laxmi.terminal.model.ConfigUpdateResponse
import com.laxmi.terminal.model.EditableConfig
import com.laxmi.terminal.model.EventsResponse
import com.laxmi.terminal.model.LaxmiHealth
import com.laxmi.terminal.model.StrategyActionResponse
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.sse.EventSource
import okhttp3.sse.EventSourceListener
import okhttp3.sse.EventSources
import java.io.IOException
import java.util.concurrent.TimeUnit

class LaxmiApiClient(
    private val httpClient: OkHttpClient = defaultHttpClient(),
) {
    val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        coerceInputValues = true
    }

    private fun buildRequest(baseUrl: String, path: String, token: String): Request.Builder {
        val cleanBase = baseUrl.trim().trimEnd('/')
        val b = Request.Builder().url("$cleanBase$path")
        if (token.isNotBlank()) {
            b.header("Authorization", "Bearer ${token.trim()}")
        }
        return b
    }

    private suspend inline fun <reified T> executeJson(req: Request): Result<T> =
        withContext(Dispatchers.IO) {
            try {
                httpClient.newCall(req).execute().use { resp ->
                    val body = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        val errMsg = extractError(body, resp.code)
                        return@withContext Result.failure(IOException(errMsg))
                    }
                    Result.success(json.decodeFromString<T>(body))
                }
            } catch (e: Exception) {
                Result.failure(e)
            }
        }

    private fun extractError(body: String, code: Int): String {
        return try {
            val obj = json.decodeFromString<JsonObject>(body)
            val err = (obj["error"] as? JsonPrimitive)?.content
                ?: (obj["message"] as? JsonPrimitive)?.content
            err ?: "HTTP $code"
        } catch (_: Exception) {
            "HTTP $code"
        }
    }

    suspend fun getHealth(baseUrl: String, token: String): Result<LaxmiHealth> =
        executeJson(buildRequest(baseUrl, "/api/opencharts/health", token).get().build())

    suspend fun getChartBundle(
        baseUrl: String,
        token: String,
        symbol: String,
        timeframe: String = "5m",
        limit: Int = 180,
    ): Result<ChartBundle> {
        val url = "${baseUrl.trim().trimEnd('/')}/api/opencharts/chart-bundle".toHttpUrlOrNull()
            ?.newBuilder()
            ?.addQueryParameter("symbol", symbol)
            ?.addQueryParameter("timeframe", timeframe)
            ?.addQueryParameter("limit", limit.toString())
            ?.build()
            ?: return Result.failure(IllegalArgumentException("Invalid server URL"))
        val req = Request.Builder().url(url).apply {
            if (token.isNotBlank()) header("Authorization", "Bearer ${token.trim()}")
        }.get().build()
        return executeJson(req)
    }

    suspend fun getConfig(baseUrl: String, token: String): Result<EditableConfig> =
        executeJson(buildRequest(baseUrl, "/api/opencharts/config", token).get().build())

    suspend fun updateConfig(baseUrl: String, token: String, cfg: EditableConfig): Result<ConfigUpdateResponse> {
        val payload = json.encodeToString(cfg).toRequestBody(JSON_MEDIA)
        return executeJson(buildRequest(baseUrl, "/api/opencharts/config", token).post(payload).build())
    }

    suspend fun getEventsSince(baseUrl: String, token: String, sinceId: Long): Result<EventsResponse> =
        executeJson(buildRequest(baseUrl, "/api/opencharts/events?since_id=$sinceId", token).get().build())

    suspend fun postStrategyAction(
        baseUrl: String,
        token: String,
        payloadObj: JsonObject,
    ): Result<StrategyActionResponse> {
        val body = payloadObj.toString().toRequestBody(JSON_MEDIA)
        return executeJson(buildRequest(baseUrl, "/api/opencharts/strategy-action", token).post(body).build())
    }

    suspend fun toggleStrategy(baseUrl: String, token: String, target: String, enable: Boolean): Result<StrategyActionResponse> =
        postStrategyAction(
            baseUrl,
            token,
            buildJsonObject {
                put("action", if (enable) "enable" else "disable")
                put("target", target)
            },
        )

    suspend fun runScan(baseUrl: String, token: String): Result<StrategyActionResponse> =
        postStrategyAction(baseUrl, token, buildJsonObject { put("action", "scan") })

    suspend fun runS3Scan(baseUrl: String, token: String): Result<StrategyActionResponse> =
        postStrategyAction(baseUrl, token, buildJsonObject { put("action", "scan3") })

    fun closeConnections() {
        runCatching { httpClient.dispatcher.cancelAll() }
        runCatching { httpClient.connectionPool.evictAll() }
    }

    suspend fun setPaused(baseUrl: String, token: String, paused: Boolean): Result<StrategyActionResponse> =
        postStrategyAction(baseUrl, token, buildJsonObject { put("action", if (paused) "pause" else "resume") })

    suspend fun setPaperMode(baseUrl: String, token: String, paper: Boolean): Result<StrategyActionResponse> =
        postStrategyAction(
            baseUrl,
            token,
            buildJsonObject {
                put("action", "paper")
                put("enabled", paper)
            },
        )

    suspend fun exitAll(baseUrl: String, token: String): Result<StrategyActionResponse> =
        postStrategyAction(baseUrl, token, buildJsonObject { put("action", "exit_all") })

    suspend fun launchStrategyEntry(
        baseUrl: String,
        token: String,
        command: String,
        symbol: String,
        lots: Int? = null,
    ): Result<StrategyActionResponse> =
        postStrategyAction(
            baseUrl,
            token,
            buildJsonObject {
                put("action", "quick_trade")
                put("command", command)
                put("symbol", symbol.trim().uppercase())
                if (lots != null && lots > 0) put("lots", lots)
            },
        )

    suspend fun closePosition(baseUrl: String, token: String, posId: String): Result<StrategyActionResponse> {
        val encoded = java.net.URLEncoder.encode(posId, "UTF-8")
        return executeJson(
            buildRequest(baseUrl, "/api/opencharts/positions/$encoded", token).delete().build(),
        )
    }

    suspend fun requestOtp(baseUrl: String, token: String): Result<AuthActionResponse> =
        executeJson(
            buildRequest(baseUrl, "/api/opencharts/auth/request-otp", token)
                .post("{}".toRequestBody(JSON_MEDIA))
                .build(),
        )

    suspend fun verifyOtp(baseUrl: String, token: String, otp: String, mode: String = "otp"): Result<AuthActionResponse> {
        val body = buildJsonObject {
            put("otp", otp.trim())
            put("mode", mode)
        }.toString().toRequestBody(JSON_MEDIA)
        return executeJson(buildRequest(baseUrl, "/api/opencharts/auth/verify-otp", token).post(body).build())
    }

    suspend fun updateChartinkCookie(baseUrl: String, token: String, cookie: String): Result<AuthActionResponse> {
        val body = buildJsonObject { put("ci_session", cookie.trim()) }.toString().toRequestBody(JSON_MEDIA)
        return executeJson(buildRequest(baseUrl, "/api/opencharts/auth/chartink-cookie", token).post(body).build())
    }

    fun openSseStream(
        baseUrl: String,
        token: String,
        symbols: List<String>,
        onEvent: (dataJson: String, id: String?) -> Unit,
        onStateChange: (connected: Boolean, error: String?) -> Unit,
    ): EventSource {
        val symParam = symbols.ifEmpty { listOf("NIFTY") }.joinToString(",")
        val req = buildRequest(baseUrl, "/api/opencharts/stream?symbols=$symParam", token)
            .header("Accept", "text/event-stream")
            .build()
        val sseClient = httpClient.newBuilder()
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
        return EventSources.createFactory(sseClient).newEventSource(
            req,
            object : EventSourceListener() {
                override fun onOpen(eventSource: EventSource, response: Response) {
                    onStateChange(true, null)
                }

                override fun onEvent(eventSource: EventSource, id: String?, type: String?, data: String) {
                    onEvent(data, id)
                }

                override fun onClosed(eventSource: EventSource) {
                    onStateChange(false, null)
                }

                override fun onFailure(eventSource: EventSource, t: Throwable?, response: Response?) {
                    onStateChange(false, t?.message ?: response?.message ?: "SSE disconnected")
                }
            },
        )
    }

    companion object {
        private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()

        fun defaultHttpClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .pingInterval(25, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .build()
    }
}
