package com.ndscan.bot

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings as SysSettings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.FileProvider
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.chaquo.python.Python
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import java.io.File

internal val Green = Color(0xFF2ECC71)
internal val Red = Color(0xFFE74C3C)
internal val Amber = Color(0xFFF5B301)

class MainActivity : ComponentActivity() {

    private val notifPerm = registerForActivityResult(ActivityResultContracts.RequestPermission()) {}

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        firstRun()
        if (android.os.Build.VERSION.SDK_INT < 29 && checkSelfPermission(android.Manifest.permission.WRITE_EXTERNAL_STORAGE) != android.content.pm.PackageManager.PERMISSION_GRANTED)
            requestPermissions(arrayOf(android.Manifest.permission.WRITE_EXTERNAL_STORAGE), 7)   // Download/ndscan на Android 8–9
        setContent {
            MaterialTheme(colorScheme = darkColorScheme(primary = Green, background = Color(0xFF0E1116), surface = Color(0xFF161B22))) {
                Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) { if (BuildConfig.FUNDING) FundApp() else AppScreen() }
            }
        }
    }

    /** Перший запуск: дозвіл на сповіщення і виняток з оптимізації батареї. */
    @SuppressLint("BatteryLife")
    private fun firstRun() {
        val rt = Settings.runtime(this)
        if (rt.getBoolean("first_run_done", false)) return
        rt.edit().putBoolean("first_run_done", true).apply()
        if (Build.VERSION.SDK_INT >= 33) notifPerm.launch(Manifest.permission.POST_NOTIFICATIONS)
        if (!isIgnoringBattery(this)) {
            runCatching {
                startActivity(Intent(SysSettings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
            }
        }
    }
}

fun isIgnoringBattery(ctx: android.content.Context) =
    ctx.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(ctx.packageName)

private val TABS = listOf("Головна", "Лог", "Сигнали", "Звіт", "Налаштування", "Телефон")

@Composable
fun AppScreen() {
    var tab by rememberSaveable { mutableIntStateOf(0) }
    Column(Modifier.fillMaxSize().systemBarsPadding().imePadding()) {
        ScrollableTabRow(selectedTabIndex = tab, edgePadding = 8.dp) {
            TABS.forEachIndexed { i, t -> Tab(selected = tab == i, onClick = { tab = i }, text = { Text(t) }) }
        }
        Box(Modifier.fillMaxSize()) {
            when (tab) {
                0 -> HomeScreen()
                1 -> LogScreen()
                2 -> SignalsScreen()
                3 -> ReportScreen()
                4 -> SettingsScreen()
                5 -> PhoneScreen()
            }
        }
    }
}

// ------------------------- Головна -------------------------

@Composable
fun HomeScreen() {
    val ctx = LocalContext.current
    val s by BotState.status.collectAsStateWithLifecycle()
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    var enabled by remember { mutableStateOf(Settings.isEnabled(ctx)) }
    var battery by remember { mutableStateOf(isIgnoringBattery(ctx)) }
    LaunchedEffect(Unit) {
        while (true) { now = System.currentTimeMillis(); enabled = Settings.isEnabled(ctx); battery = isIgnoringBattery(ctx); delay(1000) }
    }
    val active = s.state != "stopped"
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Button(
            onClick = {
                if (enabled) BotService.stop(ctx) else BotService.start(ctx)
                enabled = !enabled
            },
            modifier = Modifier.fillMaxWidth().height(96.dp),
            shape = RoundedCornerShape(20.dp),
            colors = ButtonDefaults.buttonColors(containerColor = if (enabled) Red else Green),
        ) { Text(if (enabled) "СТОП" else "СТАРТ", fontSize = 32.sp, fontWeight = FontWeight.Bold) }

        ModeCard()

        val color = when (s.state) { "running" -> Green; "stopped" -> Color.Gray; else -> Amber }
        Card { Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(stateLabel(s.state).replaceFirstChar { it.uppercase() }, color = color, fontSize = 22.sp, fontWeight = FontWeight.Bold)
            Row2("Аптайм", if (active && s.started > 0) duration(now - s.started) else "—")
            Row2("Останній блок", s.block?.toString() ?: "—")
            Row2("Відставання", s.lag?.let { "$it блоків" } ?: "—")
            Row2("Останній цикл", if (s.loopTs > 0) "${(now - s.loopTs) / 1000} с тому" else "—")
            Row2("У слежці", s.watch.toString())
            Row2("Депозитів", s.deposits.toString())
            Row2("Сигналів за 6г", s.signals6h.toString())
            Row2("BingX", Settings.okxMode(ctx) + if (s.trades > 0) " · угод ${s.trades}" else "")
        } }

        Card { Column(Modifier.fillMaxWidth().padding(16.dp)) {
            Row2("Виняток з оптимізації батареї", if (battery) "✅ надано" else "❌ ні")
            if (!battery) Text("Без винятку Android може приспати бота. Вкладка «Телефон» → «Батарея».",
                color = Amber, fontSize = 13.sp, modifier = Modifier.padding(top = 6.dp))
        } }
    }
}

/** Перемикач стратегій: зберігається і діє одразу, без перезапуску бота. */
@Composable
private fun ModeCard() {
    val ctx = LocalContext.current
    var mode by remember { mutableStateOf(Settings.mode(ctx)) }
    var market by remember { mutableStateOf(Settings.byMarket(ctx)) }
    var dry by remember { mutableStateOf(Settings.fundingDry(ctx)) }
    var snap by remember { mutableStateOf(Settings.snapTest(ctx)) }
    var confirmSnap by remember { mutableStateOf(false) }
    var confirm by remember { mutableStateOf(false) }
    Card { Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("Стратегія", fontSize = 18.sp, fontWeight = FontWeight.Bold)
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            for ((m, label) in listOf("AUTO" to "Авто", "NDSCAN" to "ndscan", "FUNDING" to "Funding")) {
                val on = mode == m
                Button(onClick = { Settings.setMode(ctx, m); mode = m }, modifier = Modifier.weight(1f),
                    contentPadding = PaddingValues(4.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = if (on) Green else Color(0xFF30363D), contentColor = if (on) Color.Black else Color.White),
                ) { Text(label, fontSize = 14.sp, maxLines = 1) }
            }
        }
        Text(when (mode) {
            "AUTO" -> "ndscan входить, лише коли монета вже йде в бік сигналу; у консолідації чекає. Funding торгує перед нарахуваннями."
            "FUNDING" -> "Лише шорт перед негативним фандингом. Нових угод ndscan немає, відкриті супроводжуються."
            else -> "Лише ndscan, як раніше. Funding не торгує."
        }, color = Color(0xFF9AA4B2), fontSize = 13.sp)
        if (mode == "AUTO") Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("ndscan за ринком: росте — лонг, стоїть або падає — шорт", Modifier.weight(1f))
            Switch(checked = market, onCheckedChange = { Settings.setByMarket(ctx, it); market = it })
        }
        if (mode != "NDSCAN") Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text(if (dry) "Funding: без реальних угод" else "⚠️ Funding: реальні угоди", Modifier.weight(1f), color = if (dry) Amber else Red)
            Switch(checked = !dry, onCheckedChange = { if (it) confirm = true else { Settings.setFundingDry(ctx, true); dry = true } })
        }
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text((if (snap) "⚠️ " else "") + "Тест: шорт у мить нарахування (реальні ~5 USDT)", Modifier.weight(1f), color = if (snap) Red else Color.Unspecified)
            Switch(checked = snap, onCheckedChange = { if (it) confirmSnap = true else { Settings.setSnapTest(ctx, false); snap = false } })
        }
    } }
    if (confirmSnap) AlertDialog(
        onDismissRequest = { confirmSnap = false },
        title = { Text("Тест на реальні гроші?") },
        text = { Text("До 10 коротких шортів по ~5 USDT (близько 1 USDT маржі), не більше одного на годину, стоп 5%. Потрібен реальний рахунок, не демо. Потім тест зупиниться сам.") },
        confirmButton = { TextButton(onClick = { Settings.setSnapTest(ctx, true); snap = true; confirmSnap = false }) { Text("Так, запустити", color = Red) } },
        dismissButton = { TextButton(onClick = { confirmSnap = false }) { Text("Скасувати") } },
    )
    if (confirm) AlertDialog(
        onDismissRequest = { confirm = false },
        title = { Text("Funding на реальні гроші?") },
        text = { Text("Бот сам відкриватиме шорти перед нарахуванням фандингу на рахунку з ключами BingX. Розмір угоди — у налаштуваннях.") },
        confirmButton = { TextButton(onClick = { Settings.setFundingDry(ctx, false); dry = false; confirm = false }) { Text("Так, реальні угоди", color = Red) } },
        dismissButton = { TextButton(onClick = { confirm = false }) { Text("Скасувати") } },
    )
}

@Composable
internal fun Row2(k: String, v: String) {
    Row(Modifier.fillMaxWidth()) {
        Text(k, Modifier.weight(1f), color = Color(0xFF9AA4B2))
        Text(v, fontWeight = FontWeight.Medium)
    }
}

internal fun duration(ms: Long): String {
    val m = ms / 60_000
    return if (m >= 60 * 24) "${m / 1440} д ${m % 1440 / 60} г" else "${m / 60} г ${m % 60} хв"
}

// ------------------------- Лог -------------------------

@Composable
fun LogScreen() {
    val ctx = LocalContext.current
    val lines by BotState.log.collectAsStateWithLifecycle()
    val storageError by BotState.storageError.collectAsStateWithLifecycle()
    val list = rememberLazyListState()
    LaunchedEffect(lines.size) { if (lines.isNotEmpty()) list.scrollToItem(lines.size - 1) }
    Column(Modifier.fillMaxSize()) {
        Row(Modifier.fillMaxWidth().padding(8.dp), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
            Text("Останні ${lines.size} рядків", color = Color.Gray, fontSize = 13.sp)
            Button(onClick = { shareLog(ctx) }) { Text("Поділитися логами") }
        }
        storageError?.let { err ->
            Row(Modifier.fillMaxWidth().padding(horizontal = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("⚠️ $err", Modifier.weight(1f), color = Color(0xFFE57373), fontSize = 12.sp)
                TextButton(onClick = { BotState.dismissStorageError() }) { Text("OK") }
            }
        }
        if (lines.isEmpty()) Text("Лог з’явиться після старту бота. Повний лог — кнопка «Поділитися».",
            Modifier.padding(16.dp), color = Color.Gray)
        LazyColumn(state = list, modifier = Modifier.fillMaxSize().padding(horizontal = 8.dp)) {
            items(lines) { Text(it, fontFamily = FontFamily.Monospace, fontSize = 11.sp, lineHeight = 14.sp) }
        }
    }
}

private fun shareLog(ctx: android.content.Context) {
    // Постійні файли з Download/ndscan: журнали CSV і ndscan_log.txt
    val uris = ArrayList(listOf("trades.csv", "funding_ticks.csv", "funding_path.csv", "funding_journal.csv", "funding_snap.csv", PublicStore.LOG).mapNotNull { PublicStore.uriFor(it) })
    if (uris.isNotEmpty()) {
        ctx.startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND_MULTIPLE).apply {
            type = "text/*"; putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris); addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }, "Поділитися логами"))
        return
    }
    val dir = ctx.filesDir
    val parts = listOf("log.txt.2", "log.txt.1", "log.txt").map { File(dir, it) }.filter { it.exists() }
    if (parts.isEmpty()) return
    val out = File(ctx.cacheDir, "ndscan-log.txt").also { f -> f.writeText(""); parts.forEach { f.appendBytes(it.readBytes()) } }
    val shareDir = File(dir, "share").apply { mkdirs() }
    val f = File(shareDir, "ndscan-log.txt"); out.copyTo(f, overwrite = true)
    val uri = FileProvider.getUriForFile(ctx, "${ctx.packageName}.files", f)
    ctx.startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).apply {
        type = "text/plain"; putExtra(Intent.EXTRA_STREAM, uri); addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    }, "Поділитися логом"))
}

// ------------------------- Сигнали -------------------------

data class SignalRow(val id: String, val time: String, val type: String, val symbol: String, val dir: String,
                     val usd: String, val outcome: String, val result: String)

fun parseCsvLine(line: String): List<String> {
    val out = ArrayList<String>(); val sb = StringBuilder(); var q = false; var i = 0
    while (i < line.length) {
        val c = line[i]
        when {
            q && c == '"' && i + 1 < line.length && line[i + 1] == '"' -> { sb.append('"'); i++ }
            c == '"' -> q = !q
            c == ',' && !q -> { out.add(sb.toString()); sb.clear() }
            else -> sb.append(c)
        }
        i++
    }
    out.add(sb.toString()); return out
}

fun readSignals(file: File): List<SignalRow> {
    if (!file.exists()) return emptyList()
    val lines = file.readLines(Charsets.UTF_8).filter { it.isNotBlank() }
    if (lines.isEmpty()) return emptyList()
    val h = parseCsvLine(lines[0].removePrefix("﻿")).withIndex().associate { it.value to it.index }
    val byId = LinkedHashMap<String, SignalRow>()
    for (l in lines.drop(1)) {
        val c = parseCsvLine(l)
        fun g(k: String) = h[k]?.let { c.getOrNull(it) } ?: ""
        val id = g("id")
        val r = SignalRow(id, g("time_utc"), g("type"), g("symbol"), g("dir"), g("usd"), g("outcome"), g("result_pct"))
        val prev = byId[id]
        // Рядок результату дописується пізніше — він важливіший за початковий.
        if (prev == null || r.outcome.isNotEmpty()) byId[id] = r
    }
    return byId.values.sortedByDescending { it.time }
}

@Composable
fun SignalsScreen() {
    val ctx = LocalContext.current
    var rows by remember { mutableStateOf<List<SignalRow>>(emptyList()) }
    LaunchedEffect(Unit) {
        while (true) { rows = withContext(Dispatchers.IO) { readSignals(File(ctx.filesDir, "signals.csv")) }; delay(30_000) }
    }
    val hs = rememberScrollState()
    Column(Modifier.fillMaxSize().horizontalScroll(hs)) {
        SignalLine("Час (UTC)", "Тип", "Монета", "Напрям", "$", "Результат", header = true)
        LazyColumn(Modifier.fillMaxHeight()) {
            items(rows, key = { it.id }) { r ->
                val res = if (r.outcome.isEmpty()) "відкрито" else "${r.outcome} ${r.result}%"
                SignalLine(r.time.drop(5).dropLast(3), r.type, r.symbol, r.dir, r.usd, res,
                    resColor = when (r.outcome) { "TARGET" -> Green; "STOP" -> Red; "" -> Color.Gray; else -> Amber })
            }
        }
    }
}

@Composable
private fun SignalLine(t: String, type: String, sym: String, dir: String, usd: String, res: String,
                       header: Boolean = false, resColor: Color = Color.Unspecified) {
    val w = if (header) FontWeight.Bold else FontWeight.Normal
    val dirColor = when (dir) { "LONG" -> Green; "SHORT" -> Red; else -> Color.Unspecified }
    Row(Modifier.padding(horizontal = 8.dp, vertical = 5.dp)) {
        Text(t, Modifier.width(96.dp), fontSize = 12.sp, fontWeight = w)
        Text(type, Modifier.width(92.dp), fontSize = 12.sp, fontWeight = w)
        Text(sym, Modifier.width(84.dp), fontSize = 12.sp, fontWeight = w)
        Text(dir, Modifier.width(56.dp), fontSize = 12.sp, fontWeight = w, color = if (header) Color.Unspecified else dirColor)
        Text(usd, Modifier.width(72.dp), fontSize = 12.sp, fontWeight = w)
        Text(res, Modifier.width(110.dp), fontSize = 12.sp, fontWeight = w, color = if (header) Color.Unspecified else resColor)
    }
}

// ------------------------- Звіт -------------------------

@Composable
fun ReportScreen() {
    val ctx = LocalContext.current
    var text by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var refresh by remember { mutableIntStateOf(0) }
    LaunchedEffect(refresh) {
        busy = true
        text = withContext(Dispatchers.IO) {
            runCatching {
                Settings.seed(ctx)
                Python.getInstance().getModule("runner")
                    .callAttr("report", ctx.filesDir.absolutePath, Settings.envJson(ctx)).toString()
            }.getOrElse { "Помилка: $it" }
        }
        busy = false
    }
    Column(Modifier.fillMaxSize().padding(8.dp)) {
        Button(onClick = { refresh++ }, enabled = !busy) { Text(if (busy) "Рахую…" else "Оновити звіт") }
        Text(text, Modifier.fillMaxSize().verticalScroll(rememberScrollState()).horizontalScroll(rememberScrollState()).padding(top = 8.dp),
            fontFamily = FontFamily.Monospace, fontSize = 11.sp)
    }
}

// ------------------------- Налаштування -------------------------

@Composable
fun SettingsScreen() {
    val ctx = LocalContext.current
    val p = remember { Settings.secure(ctx) }
    var saved by remember { mutableStateOf(false) }
    val fields = remember { mutableStateMapOf<String, String>() }
    val flags = remember { mutableStateMapOf<String, Boolean>() }
    fun str(k: String, def: String = "") = fields.getOrPut(k) { p.getString(k, def) ?: def }
    fun flag(k: String, def: Boolean) = flags.getOrPut(k) { p.getBoolean(k, def) }
    var confirmReal by remember { mutableStateOf(false) }

    @Composable
    fun Field(k: String, label: String, def: String = "", secret: Boolean = false, number: Boolean = false, lines: Int = 1) {
        OutlinedTextField(
            value = str(k, def), onValueChange = { fields[k] = it; saved = false }, label = { Text(label) },
            singleLine = lines == 1, minLines = lines, modifier = Modifier.fillMaxWidth(),
            visualTransformation = if (secret) PasswordVisualTransformation() else androidx.compose.ui.text.input.VisualTransformation.None,
            keyboardOptions = KeyboardOptions(keyboardType = if (number) KeyboardType.Decimal else KeyboardType.Text),
        )
    }

    @Composable
    fun ToggleRow(k: String, label: String, def: Boolean, onChange: (Boolean) -> Unit = { flags[k] = it; saved = false }) {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text(label, Modifier.weight(1f)); Switch(checked = flag(k, def), onCheckedChange = onChange)
        }
    }

    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Section("Telegram")
        Field("tg_token", "Токен бота", secret = true)
        Field("tg_chat", "Chat ID")

        Section("BingX")
        Field("bx_key", "API key", secret = true)
        Field("bx_secret", "Secret", secret = true)
        ToggleRow("bx_enabled", "Автоторгівля увімкнена", false)
        ToggleRow("bx_demo", "Демо-рахунок (VST)", true) { demo ->
            if (demo) { flags["bx_demo"] = true; saved = false } else confirmReal = true
        }
        if (!flag("bx_demo", true)) Text("⚠️ РЕАЛ: угоди відкриватимуться на справжні гроші", color = Red, fontWeight = FontWeight.Bold)
        ToggleRow("bx_auto_ladder", "Розгін «драбинкою» (маржа від балансу)", true)
        if (flag("bx_auto_ladder", true)) {
            Field("bx_margin_pct", "Частка бази на угоду (0.45 = 45%)", "0.45", number = true)
            Field("bx_ladder_steps", "Сходинки балансу, $", DEFAULT_LADDER)
            Field("bx_step_down_dd", "Відкат при просадці, %", "20", number = true)
            Text("Маржа = сходинка × частка, обсяг = маржа × плече. Якщо баланс недоступний — розмір угоди нижче.",
                color = Color.Gray, fontSize = 12.sp)
        }
        Field("bx_trade_usd", if (flag("bx_auto_ladder", true)) "Розмір угоди, $ (запасний)" else "Розмір угоди, $", "50", number = true)
        Field("bx_lever", "Плече", "3", number = true)
        Field("bx_max_pos", "Макс. одночасних позицій", "3", number = true)
        Field("bx_max_spread", "Макс. спред, %", "1.0", number = true)
        ToggleRow("bx_pattern", "Вхід лише зі свічковим патерном (тільки в режимі ndscan)", true)
        Text("Вимкнено — бот входить за кожним сигналом, а патерн лише записує в trades.csv.",
            color = Color.Gray, fontSize = 12.sp)
        Text("Які сигнали торгувати:")
        SIGNAL_TYPES.forEach { ToggleRow("bx_type_$it", it, true) }

        Section("NFP Gold (XAUT на виході Non-Farm Payrolls)")
        ToggleRow("nfp_on", "Стратегія увімкнена", true)
        ToggleRow("nfp_dry_run", "Dry-run (без реальних ордерів)", true)
        ToggleRow("nfp_ladder", "Обсяг драбинкою (як у ndscan)", true)
        if (flag("nfp_ladder", true)) {
            Field("nfp_margin_pct", "Маржа, частка бази драбинки (0.45 = 45%)", "0.45", number = true)
            Field("nfp_ladder_steps", "Сходинки балансу, $", DEFAULT_LADDER)
            Field("nfp_ladder_dd", "Відкат при просадці, %", "20", number = true)
        } else {
            Field("nfp_risk_pct", "Ризик на угоду, % балансу", "3.0", number = true)
            Field("nfp_risk_oz", "Ризик на 1 oz, $ (стоп + проковзування)", "27", number = true)
        }
        Field("nfp_max_qty", "Макс. обсяг, XAUT", "2", number = true)
        Field("nfp_leverage", "Плече", "20", number = true)
        Field("nfp_threshold", "Поріг руху, $", "3.0", number = true)
        Field("nfp_sl_usd", "Аварійний стоп, $", "25", number = true)
        Field("nfp_dates", "Дати NFP (через кому)", NFP_DATES_DEFAULT)
        OutlinedButton(onClick = {
            Settings.requestNfpTest(ctx)
            android.widget.Toast.makeText(ctx, "Тест NFP: «реліз» через 60 с після того, як бот це побачить (бот має бути запущений). Дивіться Лог.", android.widget.Toast.LENGTH_LONG).show()
        }, modifier = Modifier.fillMaxWidth()) { Text("Тест NFP (dry-run, реліз через 60 с)") }

        Section("FUNDING (шорт перед негативним фандингом)")
        ToggleRow("fd_record", "Запис цін біля нарахування (без угод)", true)
        Text("Коли FUNDING торгує і чи на реальні гроші — перемикач на головному екрані.", color = Color.Gray, fontSize = 12.sp)
        Field("fd_notional", "Розмір угоди, USDT (з плечем)", "100", number = true)
        Field("fd_leverage", "Плече", "5", number = true)
        Field("fd2_threshold", "Поріг фандингу, % (0.3 = -0.3% і нижче)", "0.3", number = true)
        Field("fd2_interval", "Нарахування не частіше ніж раз на, год", "4", number = true)
        Field("fd2_turnover", "Мін. оборот, USDT за хвилину", "5000", number = true)
        Field("fd2_enter_sec", "Вхід за N секунд до нарахування", "300", number = true)
        Field("fd2_exit_sec", "Вихід через N секунд після", "180", number = true)
        Field("fd2_stop", "Захисний стоп, %", "5", number = true)
        Field("fd_max_n", "Макс. угод на нарахування", "2", number = true)
        var fdStats by remember { mutableStateOf("") }
        OutlinedButton(onClick = {
            fdStats = runCatching {
                Python.getInstance().getModule("runner").callAttr("funding_stats", ctx.filesDir.absolutePath).toString()
            }.getOrElse { "Помилка: $it" }
        }, modifier = Modifier.fillMaxWidth()) { Text("Статистика FUNDING") }
        if (fdStats.isNotEmpty()) Text(fdStats, fontFamily = FontFamily.Monospace, fontSize = 12.sp)

        Section("Сканер (змінні оточення ndscan)")
        ENV_FIELDS.forEach { (k, def) -> Field("env_$k", k, def, number = true) }

        Button(onClick = {
            p.edit().apply {
                fields.forEach { (k, v) -> putString(k, v.trim()) }
                flags.forEach { (k, v) -> putBoolean(k, v) }
            }.commit()
            Settings.writeFunding(ctx)
            Settings.writeNfp(ctx)   // NFP Gold перечитує конфіг щосекунди — без перезапуску бота
            saved = true
        }, modifier = Modifier.fillMaxWidth()) { Text("Зберегти") }
        if (saved) Text("Збережено. Діє після перезапуску бота (Стоп → Старт).", color = Green)
        Text("Ключі зберігаються зашифровано на телефоні; у файли бота записуються лише при старті.",
            color = Color.Gray, fontSize = 12.sp)
        Spacer(Modifier.height(24.dp))
    }

    if (confirmReal) AlertDialog(
        onDismissRequest = { confirmReal = false },
        title = { Text("Перейти на РЕАЛ-рахунок?") },
        text = { Text("Бот відкриватиме угоди на справжні гроші на BingX. Ви впевнені?") },
        confirmButton = { TextButton(onClick = { flags["bx_demo"] = false; saved = false; confirmReal = false }) { Text("Так, РЕАЛ", color = Red) } },
        dismissButton = { TextButton(onClick = { confirmReal = false }) { Text("Скасувати") } },
    )
}

@Composable
internal fun Section(t: String) = Text(t, Modifier.padding(top = 12.dp), color = Green, fontWeight = FontWeight.Bold, fontSize = 18.sp)

// ------------------------- Налаштування телефону -------------------------

@Composable
fun PhoneScreen() {
    val ctx = LocalContext.current
    var battery by remember { mutableStateOf(isIgnoringBattery(ctx)) }
    LaunchedEffect(Unit) { while (true) { battery = isIgnoringBattery(ctx); delay(1000) } }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("Щоб бот працював 24/7, телефон не повинен його присипляти.", fontWeight = FontWeight.Bold)

        Section("1. Батарея")
        Text(if (battery) "✅ Виняток з оптимізації батареї надано" else "❌ Виняток не надано", color = if (battery) Green else Red)
        Text("Дозвольте застосунку працювати у фоні без обмежень («Не оптимізувати» / «Без обмежень»).", fontSize = 13.sp)
        Button(onClick = { PhoneSettings.battery(ctx) }, Modifier.fillMaxWidth()) { Text("Відкрити налаштування батареї") }

        Section("2. Автозапуск")
        Text("На Xiaomi, Huawei, Oppo, Vivo, Samsung є власні «вбивці» фонових застосунків. " +
            "Увімкніть для ${BuildConfig.BOT} «Автозапуск» і вимкніть «Економію енергії» / «Сон для невикористовуваних застосунків».", fontSize = 13.sp)
        Button(onClick = { PhoneSettings.autostart(ctx) }, Modifier.fillMaxWidth()) { Text("Відкрити автозапуск (${Build.MANUFACTURER})") }
        Button(onClick = { PhoneSettings.appDetails(ctx) }, Modifier.fillMaxWidth()) { Text("Сторінка застосунку в налаштуваннях") }

        Section("3. Закріпити в недавніх")
        Text("Відкрийте список недавніх застосунків, натисніть і утримуйте картку ${BuildConfig.BOT} (або значок над нею) " +
            "і виберіть «Закріпити» / «Заблокувати» (значок замка). На Xiaomi — потягніть картку вниз.", fontSize = 13.sp)

        Section("Що ще")
        Text("• Xiaomi/MIUI: Безпека → Батарея → ${BuildConfig.BOT} → «Без обмежень»; Дозволи → Автозапуск → увімкнути.\n" +
            "• Samsung: Налаштування → Акумулятор → Обмеження фонового використання → прибрати ${BuildConfig.BOT} зі «Сплячих»; " +
            "додати до «Ніколи не присипляти».\n" +
            "• Huawei: Акумулятор → Запуск застосунків → ${BuildConfig.BOT} → керувати вручну, увімкнути всі три перемикачі.\n" +
            "• Oppo/Realme/OnePlus: Акумулятор → ${BuildConfig.BOT} → «Дозволити фонову активність», «Автозапуск».\n" +
            "• Не вимикайте сповіщення ${BuildConfig.BOT} — без нього Android зупинить сервіс.", fontSize = 13.sp)
        Spacer(Modifier.height(24.dp))
    }
}

object PhoneSettings {
    @SuppressLint("BatteryLife")
    fun battery(ctx: android.content.Context) {
        val tries = listOf(
            Intent(SysSettings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${ctx.packageName}")),
            Intent(SysSettings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS),
        )
        open(ctx, tries)
    }

    fun appDetails(ctx: android.content.Context) =
        open(ctx, listOf(Intent(SysSettings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${ctx.packageName}"))))

    fun autostart(ctx: android.content.Context) {
        fun c(pkg: String, cls: String) = Intent().setClassName(pkg, cls)
        val tries = listOf(
            c("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity"),
            c("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
            c("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"),
            c("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity"),
            c("com.coloros.safecenter", "com.coloros.safecenter.startupapp.StartupAppListActivity"),
            c("com.oppo.safe", "com.oppo.safe.permission.startup.StartupAppListActivity"),
            c("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity"),
            c("com.samsung.android.lool", "com.samsung.android.sm.battery.ui.BatteryActivity"),
            c("com.samsung.android.sm", "com.samsung.android.sm.battery.ui.BatteryActivity"),
            Intent(SysSettings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${ctx.packageName}")),
        )
        open(ctx, tries)
    }

    private fun open(ctx: android.content.Context, tries: List<Intent>) {
        for (i in tries) {
            if (runCatching { ctx.startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }.isSuccess) return
        }
    }
}
