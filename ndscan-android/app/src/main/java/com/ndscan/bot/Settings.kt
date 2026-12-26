package com.ndscan.bot

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** Змінні оточення ndscan, які можна міняти в застосунку (дефолти — як у скрипті). */
val ENV_FIELDS = listOf(
    "MIN_USD" to "30000",
    "MIN_MCAP" to "15000000",
    "TARGET_PCT" to "5",
    "STOP_PCT" to "3",
    "EVAL_H" to "24",
    "POLL_SEC" to "4",
)

const val NFP_DATES_DEFAULT = "2026-12-04, 2027-01-08, 2027-02-05, 2027-03-05"

const val DEFAULT_LADDER = "100, 140, 200, 280, 400, 560, 800, 1100, 1500, 2100, 3000, 4200, 6000, 8000, 10000"

val SIGNAL_TYPES = listOf("CEX_IN", "CEX_OUT", "FRESH_BUY", "WATCH_OUT")

/** Файли з assets/seed, які копіюються у filesDir при першому запуску (стан з ПК). */
private val SEED_IF_ABSENT = listOf("universe.json", "open_signals.json", "signals.csv")

object Settings {
    @Volatile private var secure: SharedPreferences? = null

    /** Ключі й налаштування — зашифровано; у filesDir пишуться лише перед стартом бота. */
    fun secure(ctx: Context): SharedPreferences = secure ?: synchronized(this) {
        secure ?: run {
            val key = MasterKey.Builder(ctx.applicationContext).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build()
            EncryptedSharedPreferences.create(
                ctx.applicationContext, "secure_settings", key,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
            ).also { secure = it }
        }
    }

    /** Робочий стан сервісу (не секретний): увімкнено, heartbeat. */
    fun runtime(ctx: Context): SharedPreferences =
        ctx.applicationContext.getSharedPreferences("runtime", Context.MODE_PRIVATE)

    fun isEnabled(ctx: Context) = runtime(ctx).getBoolean("enabled", false)
    fun setEnabled(ctx: Context, v: Boolean) = runtime(ctx).edit().putBoolean("enabled", v).apply()

    fun okxMode(ctx: Context): String {
        val p = secure(ctx)
        if (p.getString("bx_key", "").isNullOrBlank() || !p.getBoolean("bx_enabled", false)) return "вимкнено"
        return if (p.getBoolean("bx_demo", true)) "ДЕМО" else "РЕАЛ"
    }

    fun envJson(ctx: Context): String {
        val p = secure(ctx)
        val o = JSONObject()
        for ((k, def) in ENV_FIELDS)
            o.put(k, p.getString("env_$k", def)?.replace(" ", "")?.trim().takeUnless { it.isNullOrEmpty() } ?: def)
        return o.toString()
    }

    fun seed(ctx: Context) {
        if (BuildConfig.FUNDING) return
        val dir = ctx.filesDir
        for (name in SEED_IF_ABSENT) {
            val f = File(dir, name)
            if (!f.exists()) ctx.assets.open("seed/$name").use { i -> f.outputStream().use { i.copyTo(it) } }
        }
        // Список гаманців бірж — конфіг, а не вивчений стан: оновлюється разом із застосунком.
        ctx.assets.open("seed/cex_wallets.json").use { i -> File(dir, "cex_wallets.json").outputStream().use { i.copyTo(it) } }
    }

    /** nfp_gold.json — секція налаштувань стратегії NFP Gold (решта параметрів — дефолти в nfp_gold.py). */
    fun writeNfp(ctx: Context) {
        val p = secure(ctx)
        fun num(k: String, d: Double) = p.getString(k, null)?.trim()?.toDoubleOrNull() ?: d
        val dates = JSONArray()
        p.getString("nfp_dates", NFP_DATES_DEFAULT)!!.split(',', ' ', ';').map { it.trim() }
            .filter { Regex("\\d{4}-\\d{2}-\\d{2}").matches(it) }.forEach { dates.put(it) }
        File(ctx.filesDir, "nfp_gold.json").writeText(JSONObject()
            .put("enabled", p.getBoolean("nfp_on", true))
            .put("dry_run", p.getBoolean("nfp_dry_run", true))
            .put("sizing", if (p.getBoolean("nfp_ladder", true)) "ladder" else "risk")
            .put("margin_pct", num("nfp_margin_pct", 0.45))
            .put("ladder_steps", JSONArray().apply {
                val st = p.getString("nfp_ladder_steps", DEFAULT_LADDER)!!.split(',', ' ', ';').mapNotNull { it.trim().toDoubleOrNull() }
                (st.ifEmpty { DEFAULT_LADDER.split(',').map { it.trim().toDouble() } }).forEach { put(it) }
            })
            .put("step_down_dd_pct", num("nfp_ladder_dd", 20.0))
            .put("risk_pct", num("nfp_risk_pct", 3.0)).put("risk_per_oz_usd", num("nfp_risk_oz", 27.0))
            .put("max_qty", num("nfp_max_qty", 2.0)).put("leverage", num("nfp_leverage", 20.0).toInt())
            .put("threshold_usd", num("nfp_threshold", 3.0)).put("emergency_sl_usd", num("nfp_sl_usd", 25.0))
            .put("nfp_dates", dates).toString(1))
    }

    /** Режим ndscan: AUTO / NDSCAN / PAUSE (strategy.json, діє одразу). «Funding» зі старої версії = нових угод ndscan немає. */
    fun mode(ctx: Context): String = if (BuildConfig.FUNDING) "FUNDING" else (secure(ctx).getString("strat_mode", "AUTO") ?: "AUTO").let { if (it == "FUNDING") "PAUSE" else it }
    fun setMode(ctx: Context, m: String) { secure(ctx).edit().putString("strat_mode", m).commit(); writeFunding(ctx) }
    fun byMarket(ctx: Context): Boolean = secure(ctx).getBoolean("strat_market", true)
    fun setByMarket(ctx: Context, v: Boolean) { secure(ctx).edit().putBoolean("strat_market", v).commit(); writeFunding(ctx) }
    // ---- окремий застосунок Funding ----

    /** DRY — без ордерів, DEMO — ордери на демо-рахунку, LIVE — реальні. */
    fun botMode(ctx: Context): String {
        val p = secure(ctx)
        return if (p.getBoolean("fd_dry_run", true)) "DRY" else if (p.getBoolean("bx_demo", true)) "DEMO" else "LIVE"
    }
    fun botModeLabel(ctx: Context) = when (botMode(ctx)) { "DRY" -> "без угод"; "DEMO" -> "демо"; else -> "РЕАЛ" }

    /** Повертає текст відмови або null. Діє одразу, без перезапуску бота. */
    fun setBotMode(ctx: Context, m: String): String? {
        val p = secure(ctx)
        if (m != "DRY" && (p.getString("bx_key", "").isNullOrBlank() || p.getString("bx_secret", "").isNullOrBlank()))
            return "Спочатку введіть ключі BingX у «Налаштуваннях»"
        // Незакритий шорт бот дозакриває на тому рахунку, де відкрив, тож рахунок міняти не можна.
        val open = runCatching { JSONObject(File(ctx.filesDir, "funding_open.json").readText()).length() }.getOrDefault(0)
        if (open > 0 && m != "DRY" && p.getBoolean("bx_demo", true) != (m == "DEMO"))
            return "Є відкрита угода. Дочекайтеся, поки бот її закриє"
        p.edit().putBoolean("fd_dry_run", m == "DRY").apply { if (m != "DRY") putBoolean("bx_demo", m == "DEMO") }.commit()
        writeBotFiles(ctx)
        return null
    }

    const val FD_NOTIONAL = "30"
    const val FD_EXIT = "120"
    const val FD_MAX_N = "1"

    /** strategy.json, а в застосунку Funding ще й funding.json (перечитується щосекунди, без перезапуску бота). */
    fun writeFunding(ctx: Context) {
        val p = secure(ctx)
        fun num(k: String, d: Double) = p.getString(k, null)?.trim()?.replace(" ", "")?.toDoubleOrNull() ?: d
        File(ctx.filesDir, "strategy.json").writeText(JSONObject().put("mode", mode(ctx)).put("market", byMarket(ctx)).toString())
        if (!BuildConfig.FUNDING) return
        File(ctx.filesDir, "funding.json").writeText(JSONObject()
            .put("record", p.getBoolean("fd_record", true))
            .put("dry_run", p.getBoolean("fd_dry_run", true))
            .put("notional_usdt", num("fd_notional", FD_NOTIONAL.toDouble()))
            .put("leverage", num("fd_leverage", 5.0).toInt())
            .put("threshold_pct", num("fd2_threshold", 0.3))
            .put("min_interval_h", num("fd2_interval", 4.0))
            .put("min_turnover", num("fd2_turnover", 5000.0))
            .put("stop_pct", num("fd2_stop", 5.0))
            .put("enter_sec", num("fd2_enter_sec", 300.0))
            .put("exit_sec", num("fd2_exit_sec", FD_EXIT.toDouble()))
            .put("max_per_funding", num("fd_max_n", FD_MAX_N.toDouble()).toInt())
            .toString(1))
    }

    /** Рядок стану NFP Gold для головного екрана: режим і найближча дата релізу. */
    fun nfpLabel(ctx: Context): String {
        val p = secure(ctx)
        if (!p.getBoolean("nfp_on", true)) return "вимкнено"
        val today = java.time.LocalDate.now().toString()
        val next = p.getString("nfp_dates", NFP_DATES_DEFAULT)!!.split(',', ' ', ';').map { it.trim() }
            .filter { Regex("\\d{4}-\\d{2}-\\d{2}").matches(it) && it >= today }.minOrNull() ?: "дат немає"
        val how = if (p.getBoolean("nfp_dry_run", true)) "без угод" else if (p.getBoolean("bx_demo", true)) "демо" else "РЕАЛ"
        return "$how · $next"
    }

    /** Кнопка «Тест NFP»: потік NFP Gold підхоплює файл і запускає dry-run з релізом через 60 с. */
    fun requestNfpTest(ctx: Context) {
        writeNfp(ctx)
        File(ctx.filesDir, "nfp_test_request").writeText(System.currentTimeMillis().toString())
    }

    /** tg.json і bingx_keys.json у filesDir — безпосередньо перед стартом Python. */
    fun writeBotFiles(ctx: Context) {
        val p = secure(ctx)
        val dir = ctx.filesDir
        val token = p.getString("tg_token", "")!!.trim()
        val chat = p.getString("tg_chat", "")!!.trim()
        val tg = File(dir, "tg.json")
        if (token.isNotEmpty() && chat.isNotEmpty()) tg.writeText(JSONObject().put("token", token).put("chat", chat).toString())
        else tg.delete()

        File(dir, "okx_keys.json").delete()   // від старої версії на OKX
        val okx = File(dir, "bingx_keys.json")
        val key = p.getString("bx_key", "")!!.trim()
        fun num(k: String, d: Double) = p.getString(k, null)?.trim()?.toDoubleOrNull() ?: d
        writeNfp(ctx)
        writeFunding(ctx)
        if (key.isEmpty()) { okx.delete(); return }
        val types = JSONArray()
        SIGNAL_TYPES.filter { p.getBoolean("bx_type_$it", true) }.forEach { types.put(it) }
        okx.writeText(JSONObject()
            .put("key", key)
            .put("secret", p.getString("bx_secret", "")!!.trim())
            .put("demo", p.getBoolean("bx_demo", true))
            .put("enabled", p.getBoolean("bx_enabled", false))
            .put("trade_usd", p.getString("bx_trade_usd", "50")!!.toDoubleOrNull() ?: 50.0)
            .put("lever", p.getString("bx_lever", "3")!!.toIntOrNull() ?: 3)
            .put("max_pos", p.getString("bx_max_pos", "3")!!.toIntOrNull() ?: 3)
            .put("max_spread_pct", p.getString("bx_max_spread", "1.0")!!.toDoubleOrNull() ?: 1.0)
            .put("pattern_confirm", p.getBoolean("bx_pattern", true))
            .put("types", types)
            .put("auto_ladder", p.getBoolean("bx_auto_ladder", true))
            .put("margin_pct", p.getString("bx_margin_pct", "0.45")!!.toDoubleOrNull() ?: 0.45)
            .put("ladder_steps", JSONArray().apply {
                val steps = p.getString("bx_ladder_steps", DEFAULT_LADDER)!!.split(',', ' ', ';').mapNotNull { it.trim().toDoubleOrNull() }
                (steps.ifEmpty { DEFAULT_LADDER.split(',').map { it.trim().toDouble() } }).forEach { put(it) }
            })
            .put("step_down_dd_pct", p.getString("bx_step_down_dd", "20")!!.toDoubleOrNull() ?: 20.0)
            .toString(1))
    }
}
