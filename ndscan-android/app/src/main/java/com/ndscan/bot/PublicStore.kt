package com.ndscan.bot

import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import java.io.File
import java.io.OutputStream
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

/**
 * Постійні логи й журнали в Download/ndscan/ (MediaStore на Android 10+), щоб вони переживали
 * перезапуск, оновлення і видалення застосунку. Лише дописування в кінець, flush після кожного запису.
 * Будь-яка помилка запису НЕ зупиняє бота: показується в UI один раз (BotState.storageError).
 */
object PublicStore {
    const val DIR = BuildConfig.STORE_DIR      // ndscan або fundbot
    const val LOG = DIR + "_log.txt"
    private const val MAX_LOG_BYTES = 20L * 1024 * 1024
    private const val KEEP_OLD_LOGS = 10
    // Старі Android знають лише «Europe/Kiev»
    private val KYIV: ZoneId = try { ZoneId.of("Europe/Kyiv") } catch (e: Exception) { ZoneId.of("Europe/Kiev") }
    private val TS = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")
    private val REL = Environment.DIRECTORY_DOWNLOADS + "/" + DIR + "/"

    private lateinit var app: Context
    private val uris = HashMap<String, Uri>()
    private var logSize = -1L
    private val lock = Any()

    fun init(ctx: Context) { app = ctx.applicationContext }

    fun kyivNow(): String = ZonedDateTime.now(KYIV).format(TS)

    // ------------------------- запис -------------------------

    /** Рядок логу: «РРРР-ММ-ДД ГГ:ХХ:СС (Київ) текст». Час ГГ:ХХ:СС від Python на початку прибирається. */
    fun log(line: String) {
        val text = line.replace(Regex("^\\d{2}:\\d{2}:\\d{2} "), "")
        append(LOG, "${kyivNow()} $text\n")
    }

    /** CSV: шапка — лише якщо файл новий/порожній. */
    private val headerOk = HashMap<String, String>()

    fun csv(name: String, header: String, row: String) = guard(name) {
        synchronized(lock) {
            val h = header.trimEnd()
            // Файл зі старим заголовком -> name_old.csv, новий файл з повним заголовком (раз на запуск для кожного заголовка)
            if (headerOk[name] != h) {
                val first = if (size(name) > 0L) input(name)?.bufferedReader()?.use { it.readLine() }?.trimEnd()?.removePrefix("\uFEFF") else null
                if (first != null && first != h) {
                    var old = name.removeSuffix(".csv") + "_old.csv"
                    if (exists(old)) old = name.removeSuffix(".csv") + "_old_" + System.currentTimeMillis() / 1000 + ".csv"
                    rename(name, old)
                    log("$name: старий заголовок — файл перейменовано в $old, новий з повним заголовком")
                }
                headerOk[name] = h
            }
            val body = (if (size(name) <= 0L) h + "\n" else "") + row.trimEnd() + "\n"
            write(name, body)
        }
    }

    fun append(name: String, text: String) = guard(name) {
        synchronized(lock) {
            if (name == LOG) rotateIfNeeded()
            write(name, text)
            if (name == LOG && logSize >= 0) logSize += text.toByteArray().size
        }
    }

    private fun write(name: String, text: String) {
        open(name).use { it.write(text.toByteArray()); it.flush() }
    }

    private inline fun guard(name: String, f: () -> Unit) {
        try { f() } catch (e: Throwable) {
            android.util.Log.e("PublicStore", "write $name", e)
            uris.remove(name)
            BotState.reportStorageError("Не вдалося записати Download/$DIR/$name: ${e.message ?: e.javaClass.simpleName}. Бот працює далі.")
        }
    }

    // ------------------------- ротація логу -------------------------

    private fun rotateIfNeeded() {
        if (logSize < 0) logSize = size(LOG)
        if (logSize <= MAX_LOG_BYTES) return
        val date = ZonedDateTime.now(KYIV).toLocalDate().toString()
        var newName = "${DIR}_log_$date.txt"
        if (exists(newName)) newName = "${DIR}_log_${date}_${ZonedDateTime.now(KYIV).format(DateTimeFormatter.ofPattern("HHmmss"))}.txt"
        rename(LOG, newName)
        uris.remove(LOG); logSize = 0
        val old = listNames().filter { it.startsWith(DIR + "_log_") && it.endsWith(".txt") }.sorted()
        old.dropLast(KEEP_OLD_LOGS).forEach { delete(it) }
    }

    // ------------------------- читання / поділитися -------------------------

    /** Останні n рядків файлу (читаємо лише хвіст, щоб не тягнути 20 МБ). */
    fun tail(name: String, n: Int): List<String> = try {
        synchronized(lock) {
            val len = size(name)
            if (len <= 0) emptyList() else {
                val skip = maxOf(0L, len - 256 * 1024)
                input(name)?.use { s ->
                    var left = skip; while (left > 0) { val k = s.skip(left); if (k <= 0) break; left -= k }
                    s.readBytes().toString(Charsets.UTF_8).lines().filter { it.isNotEmpty() }
                        .let { if (skip > 0) it.drop(1) else it }.takeLast(n)
                } ?: emptyList()
            }
        }
    } catch (e: Throwable) { emptyList() }

    fun uriFor(name: String): Uri? = try {
        synchronized(lock) {
            if (Build.VERSION.SDK_INT >= 29) find(name)
            else legacy(name).takeIf { it.exists() }?.let {
                androidx.core.content.FileProvider.getUriForFile(app, "${app.packageName}.files", it)
            }
        }
    } catch (e: Throwable) { null }

    // ------------------------- MediaStore / legacy -------------------------

    private fun collection(): Uri = MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)

    private fun find(name: String): Uri? {
        uris[name]?.let { return it }
        app.contentResolver.query(collection(), arrayOf(MediaStore.MediaColumns._ID),
            "${MediaStore.MediaColumns.RELATIVE_PATH}=? AND ${MediaStore.MediaColumns.DISPLAY_NAME}=?",
            arrayOf(REL, name), null)?.use { c ->
            if (c.moveToFirst()) return ContentUris.withAppendedId(collection(), c.getLong(0)).also { uris[name] = it }
        }
        return null
    }

    private fun legacy(name: String) = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), DIR).let {
        it.mkdirs(); File(it, name)
    }

    private fun open(name: String): OutputStream {
        if (Build.VERSION.SDK_INT < 29) return java.io.FileOutputStream(legacy(name), true)
        val uri = find(name) ?: app.contentResolver.insert(collection(), ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, name)
            put(MediaStore.MediaColumns.MIME_TYPE, if (name.endsWith(".csv")) "text/csv" else "text/plain")
            put(MediaStore.MediaColumns.RELATIVE_PATH, REL)
        })?.also { uris[name] = it } ?: error("MediaStore не створив файл")
        return app.contentResolver.openOutputStream(uri, "wa") ?: error("немає доступу до файлу")
    }

    private fun input(name: String) =
        if (Build.VERSION.SDK_INT < 29) legacy(name).takeIf { it.exists() }?.inputStream()
        else find(name)?.let { app.contentResolver.openInputStream(it) }

    private fun size(name: String): Long {
        if (Build.VERSION.SDK_INT < 29) return legacy(name).let { if (it.exists()) it.length() else -1L }
        val uri = find(name) ?: return -1L
        // SIZE у MediaStore оновлюється із запізненням — рахуємо за дескриптором
        return app.contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize } ?: -1L
    }

    private fun exists(name: String) = size(name) >= 0

    private fun rename(from: String, to: String) {
        if (Build.VERSION.SDK_INT < 29) { legacy(from).renameTo(legacy(to)); return }
        val uri = find(from) ?: return
        app.contentResolver.update(uri, ContentValues().apply { put(MediaStore.MediaColumns.DISPLAY_NAME, to) }, null, null)
        uris.remove(from)
    }

    private fun delete(name: String) {
        if (Build.VERSION.SDK_INT < 29) { legacy(name).delete(); return }
        find(name)?.let { app.contentResolver.delete(it, null, null) }
        uris.remove(name)
    }

    private fun listNames(): List<String> {
        if (Build.VERSION.SDK_INT < 29) return legacy("x").parentFile?.list()?.toList() ?: emptyList()
        val out = ArrayList<String>()
        app.contentResolver.query(collection(), arrayOf(MediaStore.MediaColumns.DISPLAY_NAME),
            "${MediaStore.MediaColumns.RELATIVE_PATH}=?", arrayOf(REL), null)?.use { c ->
            while (c.moveToNext()) out.add(c.getString(0))
        }
        return out
    }
}
