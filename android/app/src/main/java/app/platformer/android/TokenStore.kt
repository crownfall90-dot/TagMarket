package app.platformer.android

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Токен устройства, зашифрованный ключом из Android Keystore (AES-GCM).
 * Ключ не покидает защищённое хранилище телефона, в настройках лежит только шифртекст.
 */
class TokenStore(context: Context) {
    private val prefs = context.getSharedPreferences("platformer", Context.MODE_PRIVATE)

    var token: String?
        get() = prefs.getString(KEY_TOKEN, null)?.let { decrypt(it) }
        set(value) {
            prefs.edit().apply {
                if (value == null) remove(KEY_TOKEN) else putString(KEY_TOKEN, encrypt(value))
            }.apply()
        }

    /** Health Connect уже спрашивали — второй раз сами не пристаём. */
    var askedHealth: Boolean
        get() = prefs.getBoolean(KEY_ASKED, false)
        set(value) = prefs.edit().putBoolean(KEY_ASKED, value).apply()

    private fun key(recreate: Boolean = false): SecretKey = synchronized(KEY_LOCK) {
        val store = KeyStore.getInstance(KEYSTORE).apply { load(null) }
        if (recreate) {
            runCatching { store.deleteEntry(ALIAS) }
        } else {
            runCatching { store.getKey(ALIAS, null) as? SecretKey }.getOrNull()?.let { return it }
            runCatching { store.deleteEntry(ALIAS) }
        }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE)
        generator.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
        )
        return generator.generateKey()
    }

    private fun encrypt(plain: String): String {
        val bytes = plain.toByteArray(Charsets.UTF_8)
        val data = try {
            val cipher = Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.ENCRYPT_MODE, key()) }
            cipher.iv + cipher.doFinal(bytes)
        } catch (_: Exception) {
            // Ключ в Android Keystore повреждён или отозван — пересоздаём один раз
            val cipher = Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.ENCRYPT_MODE, key(recreate = true)) }
            cipher.iv + cipher.doFinal(bytes)
        }
        return Base64.encodeToString(data, Base64.NO_WRAP)
    }

    private fun decrypt(stored: String): String? = try {
        val data = Base64.decode(stored, Base64.NO_WRAP)
        if (data.size <= IV_SIZE) throw IllegalArgumentException("short ciphertext")
        val cipher = Cipher.getInstance(TRANSFORMATION).apply {
            init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, data, 0, IV_SIZE))
        }
        String(cipher.doFinal(data, IV_SIZE, data.size - IV_SIZE), Charsets.UTF_8)
    } catch (_: Exception) {
        prefs.edit().remove(KEY_TOKEN).apply()
        null        // ключ сброшен (новый телефон, очистка) — войдём заново
    }

    private companion object {
        val KEY_LOCK = Any()
        const val KEYSTORE = "AndroidKeyStore"
        const val ALIAS = "platformer-device-token"
        const val TRANSFORMATION = "AES/GCM/NoPadding"
        const val IV_SIZE = 12
        const val KEY_TOKEN = "device_token"
        const val KEY_ASKED = "asked_health"
    }
}
