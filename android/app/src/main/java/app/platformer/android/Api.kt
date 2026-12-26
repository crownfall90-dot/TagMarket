package app.platformer.android

import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/** Сервер Platformer: адрес API считается от адреса Mini App так же, как в web/app.js ('../api'). */
object Api {
    class HttpError(val status: Int, message: String) : IOException(message)

    /** Событие из колокольчика приложения. */
    class Event(val id: Long, val title: String, val body: String, val read: Boolean)

    val configured: Boolean
        get() = runCatching {
            val u = URL(BuildConfig.BASE_URL)
            u.protocol == "https" && !u.host.isNullOrBlank()
        }.getOrDefault(false)

    private fun endpoint(path: String): URL {
        val base = if (BuildConfig.BASE_URL.endsWith("/")) BuildConfig.BASE_URL else BuildConfig.BASE_URL + "/"
        val url = URL(URL(base), "../api$path")
        require(url.protocol == "https") { "HTTPS required" }
        return url
    }

    /** Обменять код из бота (/app) на токен устройства. */
    fun pair(code: String, deviceName: String): String {
        val body = JSONObject().put("code", code).put("name", deviceName)
        val token = post("/device/pair", body, token = null).optString("token").trim()
        require(token.isNotBlank()) { "Пустой токен устройства" }
        return token
    }

    /** Шаги, сон и пульс по дням: [{day, steps, sleep, pulse, hr_avg, hr_max}] → /api/activity/sync. */
    fun sendSteps(token: String, days: List<Pair<String, Long>>, extra: Map<String, Steps.DayHealth> = emptyMap()) {
        val byDay = sortedMapOf<String, JSONObject>()
        days.forEach { (day, steps) -> byDay.getOrPut(day) { JSONObject().put("day", day) }.put("steps", steps) }
        extra.forEach { (day, h) ->
            val item = byDay.getOrPut(day) { JSONObject().put("day", day) }
            h.sleepHours?.let { item.put("sleep", it) }
            h.pulse?.let { item.put("pulse", it) }
            h.hrAvg?.let { item.put("hr_avg", it) }
            h.hrMax?.let { item.put("hr_max", it) }
        }
        if (byDay.isEmpty()) return
        post("/activity/sync", JSONObject().put("days", JSONArray(byDay.values)), token)
    }

    /** FCM-токен телефона → сервер: на него приходят мгновенные уведомления. */
    fun registerPush(token: String, pushToken: String) {
        post("/device/push", JSONObject().put("token", pushToken), token)
    }

    /** Последние события пользователя (как колокольчик в приложении). */
    fun notifications(token: String): List<Event> {
        val items = request("GET", "/notifications", null, token).optJSONArray("items") ?: return emptyList()
        return (0 until items.length()).mapNotNull { i ->
            val item = items.optJSONObject(i) ?: return@mapNotNull null
            Event(
                item.optLong("id"), item.optString("title").ifBlank { "Platformer" },
                item.optString("body"), !item.isNull("read_at"),
            )
        }.filter { it.id > 0 }
    }

    private fun post(path: String, body: JSONObject, token: String?): JSONObject = request("POST", path, body, token)

    private fun request(method: String, path: String, body: JSONObject?, token: String?): JSONObject {
        val connection = endpoint(path).openConnection() as HttpURLConnection
        try {
            connection.requestMethod = method
            connection.connectTimeout = 15_000
            connection.readTimeout = 20_000
            connection.instanceFollowRedirects = false
            if (token != null) connection.setRequestProperty("Authorization", "Bearer $token")
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(body.toString().toByteArray()) }
            }
            val status = connection.responseCode
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.use { input ->
                val out = java.io.ByteArrayOutputStream()
                val buf = ByteArray(8 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    if (out.size() > MAX_RESPONSE_BYTES) throw IOException("Ответ сервера слишком большой")
                }
                out.toString(Charsets.UTF_8.name())
            }.orEmpty()
            val json = runCatching { JSONObject(text) }.getOrElse { JSONObject() }
            if (status !in 200..299) {
                throw HttpError(status, json.optString("error").ifBlank { "Сервер ответил $status" })
            }
            return json
        } finally {
            connection.disconnect()
        }
    }

    private const val MAX_RESPONSE_BYTES = 1024 * 1024
}
