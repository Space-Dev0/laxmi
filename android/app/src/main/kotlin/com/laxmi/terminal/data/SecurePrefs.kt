package com.laxmi.terminal.data

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import com.laxmi.terminal.BuildConfig
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

class SecurePrefs(context: Context) {
    private val prefs = context.getSharedPreferences("laxmi_terminal_prefs", Context.MODE_PRIVATE)

    var serverUrl: String
        get() = prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL) ?: DEFAULT_SERVER_URL
        set(value) {
            prefs.edit().putString(KEY_SERVER_URL, value.trim().trimEnd('/')).apply()
        }

    var apiToken: String
        get() = decrypt(prefs.getString(KEY_API_TOKEN_ENC, null)) ?: DEFAULT_API_TOKEN
        set(value) {
            val enc = if (value.isBlank()) null else encrypt(value.trim())
            prefs.edit().putString(KEY_API_TOKEN_ENC, enc).apply()
        }

    var lastNotifiedEventId: Long
        get() = prefs.getLong(KEY_LAST_EVENT_ID, 0L)
        set(value) {
            prefs.edit().putLong(KEY_LAST_EVENT_ID, value).apply()
        }

    var sseMonitorEnabled: Boolean
        get() = prefs.getBoolean(KEY_SSE_ENABLED, true)
        set(value) {
            prefs.edit().putBoolean(KEY_SSE_ENABLED, value).apply()
        }

    init {
        // Migrate old unauthenticated LAN default to the deployed Azure HTTPS endpoint once
        val savedUrl = prefs.getString(KEY_SERVER_URL, null)
        if (!prefs.getBoolean(KEY_MIGRATED_AZURE, false)) {
            if ((savedUrl == null || savedUrl == "http://192.168.29.9:8787") && DEFAULT_API_TOKEN.isNotBlank()) {
                serverUrl = DEFAULT_SERVER_URL
                if (prefs.getString(KEY_API_TOKEN_ENC, null).isNullOrBlank()) {
                    apiToken = DEFAULT_API_TOKEN
                }
            }
            prefs.edit().putBoolean(KEY_MIGRATED_AZURE, true).apply()
        }
    }

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        gen.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build(),
        )
        return gen.generateKey()
    }

    private fun encrypt(plain: String): String {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        val ct = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
        val packed = ByteArray(iv.size + ct.size)
        System.arraycopy(iv, 0, packed, 0, iv.size)
        System.arraycopy(ct, 0, packed, iv.size, ct.size)
        return Base64.encodeToString(packed, Base64.NO_WRAP)
    }

    private fun decrypt(encoded: String?): String? {
        if (encoded.isNullOrBlank()) return null
        return try {
            val packed = Base64.decode(encoded, Base64.NO_WRAP)
            val iv = packed.copyOfRange(0, 12)
            val ct = packed.copyOfRange(12, packed.size)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), GCMParameterSpec(128, iv))
            String(cipher.doFinal(ct), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val KEY_ALIAS = "laxmi_token_aes_key"
        private const val KEY_SERVER_URL = "server_url"
        private const val KEY_API_TOKEN_ENC = "api_token_enc"
        private const val KEY_LAST_EVENT_ID = "last_event_id"
        private const val KEY_SSE_ENABLED = "sse_monitor_enabled"
        private const val KEY_MIGRATED_AZURE = "migrated_azure_v1"
        val DEFAULT_SERVER_URL: String = BuildConfig.DEFAULT_SERVER_URL
        val DEFAULT_API_TOKEN: String = BuildConfig.DEFAULT_API_TOKEN
    }
}
