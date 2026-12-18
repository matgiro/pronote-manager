package fr.matgiro.pronote

import android.app.Activity
import android.app.AlertDialog
import android.app.DownloadManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.Settings
import android.widget.Toast
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Vérifie s'il existe un APK plus récent dans la release « apk » du dépôt GitHub
 * (fichier version.json publié par GitHub Actions avec le numéro de build), puis le
 * télécharge et lance l'installation. Vérification au démarrage (au plus toutes les 6 h)
 * ou à la demande depuis ⚙ Réglages.
 */
class Updater(private val activity: Activity) {

    companion object {
        private const val BASE = "https://github.com/matgiro/pronote-manager/releases/download/apk/"
        private const val EVERY_MS = 6 * 3600 * 1000L
        private const val APK_MIME = "application/vnd.android.package-archive"
    }

    private val prefs = activity.getSharedPreferences("pronote", Context.MODE_PRIVATE)
    private var dialogOpen = false

    fun currentVersion(): Long {
        val info = activity.packageManager.getPackageInfo(activity.packageName, 0)
        @Suppress("DEPRECATION")
        return if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else info.versionCode.toLong()
    }

    /** manual = true : dit aussi « déjà à jour » ou l'erreur. */
    fun check(manual: Boolean) {
        val now = System.currentTimeMillis()
        if (!manual && now - prefs.getLong("update_checked", 0) < EVERY_MS) return
        Thread {
            try {
                val conn = URL(BASE + "version.json").openConnection() as HttpURLConnection
                conn.connectTimeout = 8000
                conn.readTimeout = 8000
                conn.instanceFollowRedirects = true
                val text = conn.inputStream.bufferedReader().use { it.readText() }
                val json = JSONObject(text)
                val latest = json.optLong("versionCode", 0)
                prefs.edit().putLong("update_checked", now).apply()
                val skipped = prefs.getLong("update_skipped", 0)
                activity.runOnUiThread {
                    when {
                        latest > currentVersion() && (manual || latest != skipped) -> propose(latest, json.optString("notes", ""))
                        manual -> toast("L'appli est à jour (build ${currentVersion()}).")
                    }
                }
            } catch (e: Exception) {
                if (manual) activity.runOnUiThread { toast("Vérification impossible : ${e.message}") }
            }
        }.start()
    }

    private fun propose(latest: Long, notes: String) {
        if (dialogOpen || activity.isFinishing) return
        dialogOpen = true
        val msg = "La version ${latest} est disponible (tu as la ${currentVersion()})." +
            (if (notes.isNotBlank()) "\n\n$notes" else "")
        AlertDialog.Builder(activity)
            .setTitle("Mise à jour de Pronote")
            .setMessage(msg)
            .setPositiveButton("Mettre à jour") { _, _ -> download(latest) }
            .setNegativeButton("Plus tard", null)
            .setNeutralButton("Ignorer cette version") { _, _ -> prefs.edit().putLong("update_skipped", latest).apply() }
            .setOnDismissListener { dialogOpen = false }
            .show()
    }

    private fun download(latest: Long) {
        try {
            val dm = activity.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            val req = DownloadManager.Request(Uri.parse(BASE + "Pronote.apk"))
                .setTitle("Pronote (version $latest)")
                .setMimeType(APK_MIME)
                .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                .setDestinationInExternalFilesDir(activity, Environment.DIRECTORY_DOWNLOADS, "Pronote-$latest.apk")
            val id = dm.enqueue(req)
            val receiver = object : BroadcastReceiver() {
                override fun onReceive(context: Context, intent: Intent) {
                    if (intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1) != id) return
                    activity.unregisterReceiver(this)
                    val uri = dm.getUriForDownloadedFile(id)
                    if (uri == null) { toast("Téléchargement échoué."); openInBrowser(); return }
                    install(uri)
                }
            }
            val filter = IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE)
            if (Build.VERSION.SDK_INT >= 33) activity.registerReceiver(receiver, filter, Context.RECEIVER_EXPORTED)
            else activity.registerReceiver(receiver, filter)
            toast("Téléchargement de la mise à jour…")
        } catch (e: Exception) {
            openInBrowser()
        }
    }

    private fun install(uri: Uri) {
        if (Build.VERSION.SDK_INT >= 26 && !activity.packageManager.canRequestPackageInstalls()) {
            toast("Autorise « Pronote » à installer des applis, puis reviens : l'installation reprendra.")
            prefs.edit().putString("pending_apk", uri.toString()).apply()
            activity.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + activity.packageName)))
            return
        }
        prefs.edit().remove("pending_apk").apply()
        val intent = Intent(Intent.ACTION_VIEW).setDataAndType(uri, APK_MIME)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        try { activity.startActivity(intent) } catch (e: Exception) { openInBrowser() }
    }

    /** Au retour des réglages « installer des applis inconnues ». */
    fun resumePendingInstall() {
        val pending = prefs.getString("pending_apk", null) ?: return
        if (Build.VERSION.SDK_INT >= 26 && activity.packageManager.canRequestPackageInstalls()) install(Uri.parse(pending))
    }

    private fun openInBrowser() {
        try { activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(BASE + "Pronote.apk"))) } catch (_: Exception) {}
    }

    private fun toast(text: String) = Toast.makeText(activity, text, Toast.LENGTH_LONG).show()
}
