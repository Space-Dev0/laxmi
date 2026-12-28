package com.laxmi.terminal.ui

import android.app.Application
import android.content.Context
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.laxmi.terminal.data.LaxmiApiClient
import com.laxmi.terminal.data.SecurePrefs
import com.laxmi.terminal.model.BotEvent
import com.laxmi.terminal.model.ChartBundle
import com.laxmi.terminal.model.EditableConfig
import com.laxmi.terminal.model.LaxmiHealth
import com.laxmi.terminal.service.LaxmiSseService
import com.laxmi.terminal.ui.chart.IndicatorVisibility
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

enum class AppTab(val label: String) {
    DASHBOARD("Home"),
    CHARTS("Charts"),
    INPUTS("Config"),
    ALERTS("Alerts"),
}

data class LaxmiUiState(
    val serverUrl: String = SecurePrefs.DEFAULT_SERVER_URL,
    val apiToken: String = "",
    val sseServiceEnabled: Boolean = true,
    val activeTab: AppTab = AppTab.DASHBOARD,
    val isConnected: Boolean = false,
    val isBusy: Boolean = false,
    val statusBanner: String? = null,
    val errorBanner: String? = null,
    val health: LaxmiHealth? = null,
    val config: EditableConfig? = null,
    val selectedChartSymbol: String = "NIFTY",
    val selectedTimeframe: String = "5m",
    val chartBundle: ChartBundle? = null,
    val indicatorVisibility: IndicatorVisibility = IndicatorVisibility(),
    val recentEvents: List<BotEvent> = emptyList(),
)

class LaxmiViewModel(application: Application) : AndroidViewModel(application) {
    private val prefs = SecurePrefs(application)
    private val api = LaxmiApiClient()

    private val _ui = MutableStateFlow(
        LaxmiUiState(
            serverUrl = prefs.serverUrl,
            apiToken = prefs.apiToken,
            sseServiceEnabled = prefs.sseMonitorEnabled,
        ),
    )
    val ui: StateFlow<LaxmiUiState> = _ui.asStateFlow()

    private var pollJob: Job? = null

    init {
        startBackgroundSync()
    }

    fun selectTab(tab: AppTab) {
        _ui.update { it.copy(activeTab = tab) }
        if (tab == AppTab.CHARTS) {
            refreshChart()
        } else if (tab == AppTab.INPUTS && _ui.value.config == null) {
            refreshConfig()
        }
    }

    fun openChartForSymbol(symbol: String) {
        val clean = symbol.trim().uppercase().ifBlank { "NIFTY" }
        _ui.update { it.copy(selectedChartSymbol = clean, activeTab = AppTab.CHARTS) }
        refreshChart()
    }

    fun selectTimeframe(tf: String) {
        _ui.update { it.copy(selectedTimeframe = tf) }
        refreshChart()
    }

    fun updateIndicatorVisibility(transform: (IndicatorVisibility) -> IndicatorVisibility) {
        _ui.update { it.copy(indicatorVisibility = transform(it.indicatorVisibility)) }
    }

    fun saveConnectionSettings(url: String, token: String, enableSseService: Boolean) {
        val cleanUrl = url.trim().trimEnd('/')
        prefs.serverUrl = cleanUrl
        prefs.apiToken = token.trim()
        prefs.sseMonitorEnabled = enableSseService
        _ui.update {
            it.copy(
                serverUrl = prefs.serverUrl,
                apiToken = prefs.apiToken,
                sseServiceEnabled = enableSseService,
                statusBanner = "Connection settings saved.",
                errorBanner = null,
            )
        }
        if (enableSseService) {
            LaxmiSseService.start(getApplication())
        } else {
            LaxmiSseService.stop(getApplication())
        }
        refreshAll()
    }

    fun clearBanners() {
        _ui.update { it.copy(statusBanner = null, errorBanner = null) }
    }

    private fun startBackgroundSync() {
        pollJob?.cancel()
        pollJob = viewModelScope.launch {
            while (isActive) {
                refreshHealthAndEvents()
                if (_ui.value.activeTab == AppTab.CHARTS) {
                    refreshChartInternal()
                }
                delay(4_000L)
            }
        }
    }

    fun refreshAll() {
        viewModelScope.launch {
            refreshHealthAndEvents()
            refreshConfigInternal()
            refreshChartInternal()
        }
    }

    private suspend fun refreshHealthAndEvents() {
        val url = _ui.value.serverUrl
        val tok = _ui.value.apiToken
        if (url.isBlank()) return
        api.getHealth(url, tok)
            .onSuccess { h ->
                _ui.update { state ->
                    val availableSyms = buildChartSymbolList(h)
                    val curSym = if (state.selectedChartSymbol in availableSyms) state.selectedChartSymbol else availableSyms.first()
                    state.copy(
                        isConnected = true,
                        health = h,
                        selectedChartSymbol = curSym,
                        errorBanner = null,
                    )
                }
            }
            .onFailure { err ->
                _ui.update { it.copy(isConnected = false, errorBanner = err.message ?: "Connection failed") }
            }

        api.getEventsSince(url, tok, 0L).onSuccess { evRes ->
            _ui.update { it.copy(recentEvents = evRes.events.sortedByDescending { e -> e.id ?: 0L }) }
        }
    }

    fun refreshChart() {
        viewModelScope.launch { refreshChartInternal() }
    }

    private suspend fun refreshChartInternal() {
        val st = _ui.value
        if (st.serverUrl.isBlank()) return
        api.getChartBundle(st.serverUrl, st.apiToken, st.selectedChartSymbol, st.selectedTimeframe)
            .onSuccess { bundle ->
                _ui.update { it.copy(chartBundle = bundle) }
            }
            .onFailure { err ->
                _ui.update { it.copy(errorBanner = "Chart load failed: ${err.message}") }
            }
    }

    fun refreshConfig() {
        viewModelScope.launch { refreshConfigInternal() }
    }

    private suspend fun refreshConfigInternal() {
        val st = _ui.value
        if (st.serverUrl.isBlank()) return
        api.getConfig(st.serverUrl, st.apiToken).onSuccess { cfg ->
            _ui.update { it.copy(config = cfg) }
        }
    }

    fun toggleStrategy(sid: String, enable: Boolean) = runBusy {
        val target = sid.removePrefix("S").removePrefix("s")
        api.toggleStrategy(_ui.value.serverUrl, _ui.value.apiToken, target, enable)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err ->
                _ui.update { it.copy(errorBanner = err.message) }
            }
    }

    fun scanNow() = runBusy {
        api.runScan(_ui.value.serverUrl, _ui.value.apiToken)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun scanS3Now() = runBusy {
        api.runS3Scan(_ui.value.serverUrl, _ui.value.apiToken)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun disconnectAndClose(context: Context, onClosed: () -> Unit = {}) {
        pollJob?.cancel()
        pollJob = null
        LaxmiSseService.disconnect(context)
        api.closeConnections()
        _ui.update {
            it.copy(
                isConnected = false,
                isBusy = false,
                sseServiceEnabled = false,
                statusBanner = "Disconnected.",
                errorBanner = null,
            )
        }
        onClosed()
    }

    fun setPaused(paused: Boolean) = runBusy {
        api.setPaused(_ui.value.serverUrl, _ui.value.apiToken, paused)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun setPaperMode(paper: Boolean) = runBusy {
        api.setPaperMode(_ui.value.serverUrl, _ui.value.apiToken, paper)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun launchStrategyInput(command: String, symbol: String, lots: Int?) = runBusy {
        val sym = symbol.trim().uppercase()
        if (sym.isBlank()) {
            _ui.update { it.copy(errorBanner = "Enter an F&O scrip symbol (e.g. ABB, HAL, RELIANCE).") }
            return@runBusy
        }
        api.launchStrategyEntry(_ui.value.serverUrl, _ui.value.apiToken, command, sym, lots)
            .onSuccess { res ->
                _ui.update {
                    it.copy(
                        health = res.health ?: it.health,
                        selectedChartSymbol = sym,
                        statusBanner = res.message,
                        errorBanner = null,
                    )
                }
                refreshHealthAndEvents()
                refreshChartInternal()
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun closePosition(posId: String) = runBusy {
        api.closePosition(_ui.value.serverUrl, _ui.value.apiToken, posId)
            .onSuccess { res ->
                _ui.update { it.copy(statusBanner = res.message, errorBanner = null) }
                refreshHealthAndEvents()
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun exitAll() = runBusy {
        api.exitAll(_ui.value.serverUrl, _ui.value.apiToken)
            .onSuccess { res ->
                _ui.update { it.copy(health = res.health ?: it.health, statusBanner = res.message, errorBanner = null) }
                refreshHealthAndEvents()
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun saveStrategyConfig(updated: EditableConfig) = runBusy {
        api.updateConfig(_ui.value.serverUrl, _ui.value.apiToken, updated)
            .onSuccess { res ->
                _ui.update {
                    it.copy(
                        config = res.config ?: updated,
                        health = res.health ?: it.health,
                        statusBanner = res.message,
                        errorBanner = null,
                    )
                }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun requestOtp() = runBusy {
        api.requestOtp(_ui.value.serverUrl, _ui.value.apiToken)
            .onSuccess { res ->
                _ui.update { it.copy(statusBanner = res.message, errorBanner = null) }
                refreshHealthAndEvents()
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun verifyOtp(code: String, isTotp: Boolean = false) = runBusy {
        api.verifyOtp(_ui.value.serverUrl, _ui.value.apiToken, code, mode = if (isTotp) "totp" else "otp")
            .onSuccess { res ->
                _ui.update { it.copy(statusBanner = res.message, errorBanner = null) }
                refreshHealthAndEvents()
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    fun updateChartinkCookie(cookie: String) = runBusy {
        api.updateChartinkCookie(_ui.value.serverUrl, _ui.value.apiToken, cookie)
            .onSuccess { res ->
                _ui.update { it.copy(statusBanner = res.message, errorBanner = null) }
            }
            .onFailure { err -> _ui.update { it.copy(errorBanner = err.message) } }
    }

    private fun runBusy(block: suspend () -> Unit) {
        viewModelScope.launch {
            _ui.update { it.copy(isBusy = true) }
            try {
                block()
            } finally {
                _ui.update { it.copy(isBusy = false) }
            }
        }
    }

    companion object {
        fun buildChartSymbolList(health: LaxmiHealth?): List<String> {
            val out = linkedSetOf("NIFTY")
            health?.runningSymbols?.forEach { if (it.isNotBlank()) out.add(it.uppercase()) }
            health?.positions?.forEach { if (it.symbol.isNotBlank()) out.add(it.symbol.uppercase()) }
            health?.s1LastScanCandidates?.take(5)?.forEach { if (it.isNotBlank()) out.add(it.uppercase()) }
            return out.toList()
        }
    }
}
