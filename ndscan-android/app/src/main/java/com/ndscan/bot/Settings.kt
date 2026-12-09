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

const val DEFAULT_RPCS = "https://bsc-dataseed.bnbchain.org,https://bsc-dataseed1.defibit.io,https://bsc-rpc.publicnode.com,https://rpc.ankr.com/bsc,https://binance.llamarpc.com"

const val NFP_DATES_DEFAULT = "2026-12-04, 2027-01-08, 2027-02-05, 2027-03-05"

const val DEFAULT_LADDER = "100, 140, 200, 280, 400, 560, 800, 1100, 1500, 2100, 3000, 4200, 6000, 8000, 10000"

/** Інституційні гаманці (фонди, маркет-мейкери): рядок = "адреса власник". */
const val INST_WALLETS_DEFAULT = "0xDBF5E9c5206d0dB70a90108bf936DA60221dC080 Wintermute\n0x0000006daea1723962647b7e189d311d757fb793 Wintermute\n0xddAcAd3B1edee8E2F5b2e84f658202534fcb0374 DWF Labs\n0xd4b69e8d62c880e9dd55d419d5e07435c3538342 DWF Labs\n0xf584F8728B874a6a5c7A8d4d387C9aae9172D621 Jump Trading\n0x6c73b1cA08bBC3F44340603b1Fb9E331C2ABaCa7 GSR Markets\n0x27ff78b98A8f0D3bc8735D9aD3a4AeC75dA1DA55 Flow Traders\n0x011d19410fc79f140c08ffa8301e4153f17f4e27 Amber Group\n0x0a293614cadc1b899ceb460d5d05a4afd881a9b5 Amber Group\n0x0ca23fa8804ec591cbb17c8b18b6e14c8be85088 Amber Group\n0x12b5c9191e186658841f2431943c47278f68e075 Amber Group\n0xa03d3cd7c02417893e144161a71654eedc578000 Amber Group\n0xb63c5883ebdb56dbf1381dbeb7b7ad8b7e40759d Amber Group\n0xcba0074a77a3ad623a80492bb1d8d932c62a8bab Amber Group\n0xe11970f2f3de9d637fb786f2d869f8fea44195ac Amber Group"

/** Макро-календар, час Київ: рядок = "РРРР-ММ-ДД ГГ:ХХ НАЗВА". */
const val MACRO_EVENTS_DEFAULT = "2026-12-09 21:00 FOMC\n2027-01-08 15:30 NFP\n2027-01-13 15:30 CPI\n2027-01-27 21:00 FOMC\n2027-02-05 15:30 NFP\n2027-02-11 15:30 CPI\n2027-03-05 15:30 NFP\n2027-03-10 15:30 CPI\n2027-03-17 20:00 FOMC"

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
        o.put("RPC_KEY", p.getString("rpc_key", "")!!.trim())   // ключ NodeReal — лише в зашифрованих налаштуваннях
        return o.toString()
    }

    fun seed(ctx: Context) {
        val dir = ctx.filesDir
        for (name in SEED_IF_ABSENT) {
            val f = File(dir, name)
            if (!f.exists()) ctx.assets.open("seed/$name").use { i -> f.outputStream().use { i.copyTo(it) } }
        }
        // Список гаманців бірж — конфіг, а не вивчений стан: оновлюється разом із застосунком.
        ctx.assets.open("seed/cex_wallets.json").use { i -> File(dir, "cex_wallets.json").outputStream().use { i.copyTo(it) } }
    }

    /** inst_wallets.json і macro_events.json — з текстових полів налаштувань. */
    fun writeInstAndMacro(ctx: Context) {
        val p = secure(ctx)
        val inst = JSONArray()
        p.getString("inst_wallets", INST_WALLETS_DEFAULT)!!.lines().map { it.trim() }.filter { it.startsWith("0x") }.forEach { line ->
            val parts = line.split(Regex("[\\s,;]+"), limit = 2)
            inst.put(JSONObject().put("address", parts[0]).put("owner", parts.getOrElse(1) { "inst" }.trim()))
        }
        File(ctx.filesDir, "inst_wallets.json").writeText(JSONObject().put("inst_wallets", inst).toString(1))
        val ev = JSONArray()
        p.getString("macro_events", MACRO_EVENTS_DEFAULT)!!.lines().map { it.trim() }.filter { it.isNotEmpty() }.forEach { line ->
            val parts = line.split(Regex("\\s+"), limit = 3)
            if (parts.size >= 3) ev.put(JSONObject().put("time", parts[0] + " " + parts[1]).put("name", parts[2]))
        }
        File(ctx.filesDir, "macro_events.json").writeText(ev.toString(1))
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
        val mom = JSONObject()
            .put("enabled", p.getBoolean("mom_enabled", true))
            .put("trade", p.getBoolean("mom_trade", true))
            .put("usd", num("mom_usd", 15.0)).put("lever", num("mom_lever", 3.0).toInt())
            .put("max_pos", num("mom_max_pos", 2.0).toInt())
            .put("tp_pct", num("mom_tp", 8.0)).put("sl_pct", num("mom_sl", 4.0)).put("eval_h", num("mom_eval_h", 12.0))
        File(dir, "momentum.json").writeText(mom.toString())
        writeInstAndMacro(ctx)
        writeNfp(ctx)
        if (key.isEmpty()) { okx.delete(); return }
        val types = JSONArray()
        SIGNAL_TYPES.filter { p.getBoolean("bx_type_$it", true) }.forEach { types.put(it) }
        if (p.getBoolean("inst_trade", false)) { types.put("INST_IN"); types.put("INST_OUT") }
        okx.writeText(JSONObject()
            .put("key", key)
            .put("secret", p.getString("bx_secret", "")!!.trim())
            .put("demo", p.getBoolean("bx_demo", true))
            .put("enabled", p.getBoolean("bx_enabled", false))
            .put("trade_usd", p.getString("bx_trade_usd", "50")!!.toDoubleOrNull() ?: 50.0)
            .put("lever", p.getString("bx_lever", "3")!!.toIntOrNull() ?: 3)
            .put("max_pos", p.getString("bx_max_pos", "3")!!.toIntOrNull() ?: 3)
            .put("max_spread_pct", p.getString("bx_max_spread", "1.0")!!.toDoubleOrNull() ?: 1.0)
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
