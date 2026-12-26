package com.ndscan.bot

import android.widget.Toast
import androidx.compose.foundation.layout.*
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
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.chaquo.python.Python
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext

/** Екрани окремого застосунку «Funding» (збірка -Pbot=funding). */
@Composable
fun FundApp() {
    var tab by rememberSaveable { mutableIntStateOf(0) }
    Column(Modifier.fillMaxSize().systemBarsPadding().imePadding()) {
        ScrollableTabRow(selectedTabIndex = tab, edgePadding = 8.dp) {
            listOf("Головна", "Угоди", "Лог", "Налаштування", "Телефон").forEachIndexed { i, t ->
                Tab(selected = tab == i, onClick = { tab = i }, text = { Text(t) })
            }
        }
        Box(Modifier.fillMaxSize()) {
            when (tab) { 0 -> FundHome(); 1 -> FundTrades(); 2 -> LogScreen(); 3 -> FundSettings(); 4 -> PhoneScreen() }
        }
    }
}

private val Muted = Color(0xFF9AA4B2)

@Composable
private fun FundHome() {
    val ctx = LocalContext.current
    val s by BotState.status.collectAsStateWithLifecycle()
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    var enabled by remember { mutableStateOf(Settings.isEnabled(ctx)) }
    var battery by remember { mutableStateOf(isIgnoringBattery(ctx)) }
    var mode by remember { mutableStateOf(Settings.botMode(ctx)) }
    var confirm by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) {
        while (true) { now = System.currentTimeMillis(); enabled = Settings.isEnabled(ctx); battery = isIgnoringBattery(ctx); delay(1000) }
    }
    fun setMode(m: String) {
        val err = Settings.setBotMode(ctx, m)
        if (err != null) Toast.makeText(ctx, err, Toast.LENGTH_LONG).show()
        mode = Settings.botMode(ctx)
    }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Button(
            onClick = { if (enabled) BotService.stop(ctx) else BotService.start(ctx); enabled = !enabled },
            modifier = Modifier.fillMaxWidth().height(96.dp), shape = RoundedCornerShape(20.dp),
            colors = ButtonDefaults.buttonColors(containerColor = if (enabled) Red else Green),
        ) { Text(if (enabled) "СТОП" else "СТАРТ", fontSize = 32.sp, fontWeight = FontWeight.Bold) }

        Card { Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("Як торгувати", fontSize = 18.sp, fontWeight = FontWeight.Bold)
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for ((m, label) in listOf("DRY" to "Без угод", "DEMO" to "Демо", "LIVE" to "Реал")) {
                    val on = mode == m
                    Button(onClick = { if (m == "LIVE" && !on) confirm = true else setMode(m) }, modifier = Modifier.weight(1f),
                        contentPadding = PaddingValues(4.dp),
                        colors = ButtonDefaults.buttonColors(containerColor = if (!on) Color(0xFF30363D) else if (m == "LIVE") Red else Green,
                            contentColor = if (on && m != "LIVE") Color.Black else Color.White),
                    ) { Text(label, fontSize = 14.sp, maxLines = 1) }
                }
            }
            Text(when (mode) {
                "DRY" -> "Бот рахує угоди за цінами біржі, але ордерів не ставить. Ключі не потрібні."
                "DEMO" -> "Ордери йдуть на демо-рахунок BingX."
                else -> "⚠️ Ордери на справжні гроші."
            }, color = if (mode == "LIVE") Red else Muted, fontSize = 13.sp)
        } }

        Card { Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            val color = when (s.state) { "running" -> Green; "stopped" -> Color.Gray; else -> Amber }
            Text(stateLabel(s.state).replaceFirstChar { it.uppercase() }, color = color, fontSize = 22.sp, fontWeight = FontWeight.Bold)
            Row2("Аптайм", if (s.state != "stopped" && s.started > 0) duration(now - s.started) else "—")
            Row2("Останній цикл", if (s.loopTs > 0) "${maxOf(0L, now - s.loopTs) / 1000} с тому" else "—")
            Row2("До найближчої цілої години", (3600 - now / 1000 % 3600).let { "${it / 60} хв ${it % 60} с" })
            Row2("Відкритих угод", s.trades.toString())
            Text("Перед кожною цілою годиною бот шукає монету із сильним негативним фандингом. Підхожа трапляється не щодня.",
                color = Muted, fontSize = 13.sp)
        } }

        if (!battery) Card { Text("Без винятку з оптимізації батареї Android може приспати бота, і він пропустить вхід або вихід. Вкладка «Телефон» → «Батарея».",
            Modifier.padding(16.dp), color = Amber, fontSize = 13.sp) }
    }
    if (confirm) AlertDialog(
        onDismissRequest = { confirm = false },
        title = { Text("Торгувати на реальні гроші?") },
        text = { Text("Бот сам відкриватиме шорти на рахунку BingX. Розмір угоди, плече і стоп — у «Налаштуваннях».") },
        confirmButton = { TextButton(onClick = { confirm = false; setMode("LIVE") }) { Text("Так, реальні угоди", color = Red) } },
        dismissButton = { TextButton(onClick = { confirm = false }) { Text("Скасувати") } },
    )
}

@Composable
private fun FundTrades() {
    val ctx = LocalContext.current
    var text by remember { mutableStateOf("Рахую…") }
    LaunchedEffect(Unit) {
        while (true) {
            text = withContext(Dispatchers.IO) {
                runCatching { Python.getInstance().getModule("fundbot").callAttr("stats", ctx.filesDir.absolutePath).toString() }.getOrElse { "Помилка: $it" }
            }
            delay(15_000)
        }
    }
    Text(text, Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), fontFamily = FontFamily.Monospace, fontSize = 12.sp)
}

@Composable
private fun FundSettings() {
    val ctx = LocalContext.current
    val p = remember { Settings.secure(ctx) }
    val fields = remember { mutableStateMapOf<String, String>() }
    var record by remember { mutableStateOf(p.getBoolean("fd_record", true)) }
    var saved by remember { mutableStateOf(false) }

    @Composable
    fun Field(k: String, label: String, def: String = "", secret: Boolean = false, number: Boolean = false) {
        OutlinedTextField(
            value = fields[k] ?: (p.getString(k, def) ?: def), onValueChange = { fields[k] = it; saved = false }, label = { Text(label) },
            singleLine = true, modifier = Modifier.fillMaxWidth(),
            visualTransformation = if (secret) PasswordVisualTransformation() else VisualTransformation.None,
            keyboardOptions = KeyboardOptions(keyboardType = if (number) KeyboardType.Decimal else if (secret) KeyboardType.Password else KeyboardType.Text),
        )
    }

    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Section("Угода")
        Field("fd_notional", "Розмір угоди, USDT (з плечем)", Settings.FD_NOTIONAL, number = true)
        Field("fd_leverage", "Плече", "5", number = true)
        Field("fd_max_n", "Макс. угод на одне нарахування", Settings.FD_MAX_N, number = true)
        Field("fd2_enter_sec", "Вхід за N секунд до нарахування", "300", number = true)
        Field("fd2_exit_sec", "Вихід через N секунд після", Settings.FD_EXIT, number = true)
        Text("Вихід не ставте менше 90: під час нарахування BingX приблизно хвилину не приймає ордери.", color = Muted, fontSize = 12.sp)
        Field("fd2_stop", "Захисний стоп, %", "5", number = true)

        Section("Відбір монет")
        Field("fd2_threshold", "Поріг фандингу, % (0.3 = -0.3% і нижче)", "0.3", number = true)
        Field("fd2_interval", "Нарахування не частіше ніж раз на, год", "4", number = true)
        Field("fd2_turnover", "Мін. оборот, USDT за хвилину", "5000", number = true)
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("Запис цін біля нарахування (без угод)", Modifier.weight(1f))
            Switch(checked = record, onCheckedChange = { record = it; saved = false })
        }

        Section("BingX")
        Field("bx_key", "API key", secret = true)
        Field("bx_secret", "Secret", secret = true)
        Section("Telegram (необов’язково)")
        Field("tg_token", "Токен бота", secret = true)
        Field("tg_chat", "Chat ID")

        Button(onClick = {
            p.edit().apply { fields.forEach { (k, v) -> putString(k, v.trim()) }; putBoolean("fd_record", record) }.commit()
            Settings.writeFunding(ctx)
            saved = true
        }, modifier = Modifier.fillMaxWidth()) { Text("Зберегти") }
        if (saved) Text("Збережено. Нові ключі й Telegram діють після Стоп → Старт, решта одразу.", color = Green)
        Spacer(Modifier.height(24.dp))
    }
}
