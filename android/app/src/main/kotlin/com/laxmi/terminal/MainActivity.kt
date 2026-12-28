package com.laxmi.terminal

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CandlestickChart
import androidx.compose.material.icons.filled.Dashboard
import androidx.compose.material.icons.filled.NotificationsActive
import androidx.compose.material.icons.filled.PowerSettingsNew
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Tune
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.laxmi.terminal.service.LaxmiSseService
import com.laxmi.terminal.service.NotificationHelper
import com.laxmi.terminal.ui.AppTab
import com.laxmi.terminal.ui.LaxmiViewModel
import com.laxmi.terminal.ui.screens.AlertsScreen
import com.laxmi.terminal.ui.screens.ChartsScreen
import com.laxmi.terminal.ui.screens.DashboardScreen
import com.laxmi.terminal.ui.screens.StrategyInputsScreen
import com.laxmi.terminal.ui.theme.LaxmiTerminalTheme

class MainActivity : ComponentActivity() {
    private val vm: LaxmiViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        NotificationHelper.ensureChannels(this)
        handleNotificationIntent(intent)

        setContent {
            LaxmiTerminalTheme(darkTheme = true) {
                LaxmiAppShell(vm = vm)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleNotificationIntent(intent)
    }

    private fun handleNotificationIntent(intent: Intent?) {
        val sym = intent?.getStringExtra(NotificationHelper.EXTRA_CHART_SYMBOL)
        if (!sym.isNullOrBlank()) {
            vm.openChartForSymbol(sym)
        }
        if (intent?.getBooleanExtra(NotificationHelper.EXTRA_OPEN_OTP, false) == true) {
            vm.selectTab(AppTab.DASHBOARD)
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun LaxmiAppShell(vm: LaxmiViewModel) {
    val state by vm.ui.collectAsStateWithLifecycle()
    val context = LocalContext.current
    val activity = context as? Activity
    val isLargeFont = LocalDensity.current.fontScale >= 1.35f

    val permLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted && state.sseServiceEnabled) {
            LaxmiSseService.start(context)
        }
    }

    LaunchedEffect(state.sseServiceEnabled) {
        if (state.sseServiceEnabled) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
                ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
            ) {
                permLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            } else {
                LaxmiSseService.start(context)
            }
        }
    }

    var showGlobalOtpDialog by remember { mutableStateOf(false) }
    var otpPromptedForState by remember { mutableStateOf(false) }

    LaunchedEffect(state.health?.brokerAuthState) {
        val authSt = state.health?.brokerAuthState
        if (authSt == "AWAITING_OTP" && !otpPromptedForState) {
            otpPromptedForState = true
            showGlobalOtpDialog = true
        } else if (authSt == "CONNECTED") {
            otpPromptedForState = false
            showGlobalOtpDialog = false
        }
    }

    Scaffold(
        modifier = Modifier.fillMaxSize(),
        topBar = {
            TopAppBar(
                title = {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Image(
                            painter = painterResource(id = R.drawable.ic_laxmi_logo),
                            contentDescription = "Laxmi Logo",
                            modifier = Modifier.size(26.dp),
                        )
                        Spacer(Modifier.width(10.dp))
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                "Laxmi",
                                style = MaterialTheme.typography.titleMedium,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                            )
                            Text(
                                text = state.health?.brokerAuthState ?: state.serverUrl,
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                            )
                        }
                    }
                },
                actions = {
                    if (state.health?.brokerAuthState == "AWAITING_OTP") {
                        TextButton(onClick = { showGlobalOtpDialog = true }) {
                            Text("OTP", color = Color(0xFFF59E0B), maxLines = 1, softWrap = false)
                        }
                    }
                    IconButton(onClick = { vm.refreshAll() }) {
                        Icon(Icons.Default.Refresh, contentDescription = "Refresh")
                    }
                    if (isLargeFont) {
                        IconButton(
                            onClick = {
                                vm.disconnectAndClose(context) {
                                    activity?.finishAndRemoveTask()
                                }
                            },
                        ) {
                            Icon(
                                Icons.Default.PowerSettingsNew,
                                contentDescription = "Disconnect",
                                tint = Color(0xFFEF4444),
                            )
                        }
                    } else {
                        TextButton(
                            onClick = {
                                vm.disconnectAndClose(context) {
                                    activity?.finishAndRemoveTask()
                                }
                            },
                        ) {
                            Icon(
                                Icons.Default.PowerSettingsNew,
                                contentDescription = "Disconnect",
                                tint = Color(0xFFEF4444),
                                modifier = Modifier.size(18.dp),
                            )
                            Spacer(Modifier.width(4.dp))
                            Text(
                                "Disconnect",
                                color = Color(0xFFEF4444),
                                maxLines = 1,
                                softWrap = false,
                            )
                        }
                    }
                },
            )
        },
        bottomBar = {
            NavigationBar {
                AppTab.entries.forEach { tab ->
                    val icon = when (tab) {
                        AppTab.DASHBOARD -> Icons.Default.Dashboard
                        AppTab.CHARTS -> Icons.Default.CandlestickChart
                        AppTab.INPUTS -> Icons.Default.Tune
                        AppTab.ALERTS -> Icons.Default.NotificationsActive
                    }
                    NavigationBarItem(
                        selected = state.activeTab == tab,
                        onClick = { vm.selectTab(tab) },
                        icon = { Icon(icon, contentDescription = tab.label) },
                        label = {
                            Text(
                                text = tab.label,
                                maxLines = 1,
                                softWrap = false,
                                overflow = TextOverflow.Ellipsis,
                            )
                        },
                    )
                }
            }
        },
    ) { innerPadding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding),
        ) {
            val banner = state.errorBanner ?: state.statusBanner
            if (!banner.isNullOrBlank()) {
                val isErr = state.errorBanner != null
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(if (isErr) Color(0x33EF4444) else Color(0x3310B981))
                        .padding(horizontal = 12.dp, vertical = 6.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(
                        text = banner,
                        color = if (isErr) Color(0xFFFCA5A5) else Color(0xFF6EE7B7),
                        style = MaterialTheme.typography.bodySmall,
                        modifier = Modifier.weight(1f),
                    )
                    TextButton(onClick = { vm.clearBanners() }) {
                        Text("Dismiss", maxLines = 1, softWrap = false)
                    }
                }
            }

            when (state.activeTab) {
                AppTab.DASHBOARD -> DashboardScreen(state = state, vm = vm, modifier = Modifier.weight(1f))
                AppTab.CHARTS -> ChartsScreen(state = state, vm = vm, modifier = Modifier.weight(1f))
                AppTab.INPUTS -> StrategyInputsScreen(state = state, vm = vm, modifier = Modifier.weight(1f))
                AppTab.ALERTS -> AlertsScreen(state = state, vm = vm, modifier = Modifier.weight(1f))
            }
        }
    }

    if (showGlobalOtpDialog) {
        var otpCode by remember { mutableStateOf("") }
        AlertDialog(
            onDismissRequest = { showGlobalOtpDialog = false },
            title = { Text("mStock OTP Verification") },
            text = {
                Column(
                    modifier = Modifier.verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Text(
                        state.health?.brokerAuthError ?: "Verify your daily mStock OTP to connect live quotes & orders.",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    OutlinedButton(onClick = { vm.requestOtp() }, modifier = Modifier.fillMaxWidth()) {
                        Text("1. Send OTP to Mobile")
                    }
                    Text(
                        "2. Enter OTP / TOTP",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    OutlinedTextField(
                        value = otpCode,
                        onValueChange = { otpCode = it.trim() },
                        placeholder = { Text("6-digit OTP") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        showGlobalOtpDialog = false
                        vm.verifyOtp(otpCode)
                    },
                    enabled = otpCode.isNotBlank() && !state.isBusy,
                ) { Text("Verify OTP") }
            },
            dismissButton = {
                TextButton(onClick = { showGlobalOtpDialog = false }) { Text("Later") }
            },
        )
    }
}
