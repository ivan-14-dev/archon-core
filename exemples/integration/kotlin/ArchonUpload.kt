// ARCHON sur Android (Kotlin, OkHttp 4, kotlinx.serialization, Media3 ExoPlayer).
//
//   implementation("com.squareup.okhttp3:okhttp:4.12.0")
//   implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")
//   implementation("androidx.media3:media3-exoplayer:1.4.1")
//   plugins { kotlin("plugin.serialization") }   // pour @Serializable
//
// Le jeton (atk_...) vient de VOTRE backend (route /api/archon-token) : jamais de clé d'API dans l'app.
// Côté serveur (Spring, Ktor), la création du jeton est identique à ../java/ArchonExample.java.
package com.example.archon

import android.net.Uri
import androidx.media3.common.MediaItem
import androidx.media3.exoplayer.ExoPlayer
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okio.BufferedSink
import okio.source
import java.io.InputStream

@Serializable data class ArchonFile(val name: String, val size: Long, val stored_size: Long)
@Serializable data class ArchonJob(val id: String, val status: String, val progress: Double = 0.0,
                                   val result: ArchonFile? = null)

class Archon(private val server: String, var token: String, private val http: OkHttpClient = OkHttpClient()) {
    private val json = Json { ignoreUnknownKeys = true }

    private fun call(request: Request.Builder): Pair<Int, String> =
        http.newCall(request.header("Authorization", "Bearer $token").build()).execute().use { response ->
            val body = response.body?.string().orEmpty()
            check(response.isSuccessful) { "HTTP ${response.code} $body" }
            response.code to body
        }

    /** Envoi en flux (contentResolver.openInputStream(uri)) avec progression, puis suivi de la compression. */
    suspend fun upload(input: () -> InputStream, length: Long, name: String,
                       onProgress: (Float) -> Unit = {}): ArchonFile = withContext(Dispatchers.IO) {
        val body = object : RequestBody() {
            override fun contentType() = "application/octet-stream".toMediaType()
            override fun contentLength() = length
            override fun writeTo(sink: BufferedSink) {
                input().source().use { source ->
                    var sent = 0L
                    while (true) {
                        val read = source.read(sink.buffer, 256L * 1024)
                        if (read == -1L) break
                        sink.emit()
                        sent += read
                        onProgress(sent.toFloat() / length)
                    }
                }
            }
        }
        val (status, text) = call(Request.Builder().url("$server/v1/files/${Uri.encode(name)}?background=1")
            .header("Prefer", "respond-async").put(body))
        if (status != 202) return@withContext json.decodeFromString<ArchonFile>(text)
        var job = json.decodeFromString<ArchonJob>(text)
        while (job.status != "done") {
            check(job.status != "failed" && job.status != "cancelled") { "tâche ${job.status}" }
            delay(500)
            job = json.decodeFromString(call(Request.Builder().url("$server/v1/jobs/${job.id}")).second)
        }
        job.result!!
    }

    /** ExoPlayer lit l'URL directement (plages HTTP) : le jeton passe en paramètre ?token=. */
    fun play(player: ExoPlayer, name: String) {
        player.setMediaItem(MediaItem.fromUri("$server/v1/files/${Uri.encode(name)}?token=${Uri.encode(token)}"))
        player.prepare()
        player.play()
    }
}
