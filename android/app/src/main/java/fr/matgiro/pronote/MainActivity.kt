package fr.matgiro.pronote

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.view.View
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.TextView
import android.widget.Toast

/**
 * Affiche le tableau de bord pronote-manager (sur le CasaOS) dans une WebView, comme l'appli Rameur.
 * Deux adresses : « Local » (wifi de la maison) et « Tailscale » (à l'extérieur). Si celle du mode
 * choisi ne répond pas, l'appli essaie l'autre une fois. Rien d'autre n'est stocké sur le téléphone.
 */
class MainActivity : Activity() {

    private lateinit var web: WebView
    private val prefs by lazy { getSharedPreferences("pronote", MODE_PRIVATE) }
    private var serverDialogOpen = false
    private var triedOther = false
    private var pageFailed = false
    private val updater by lazy { Updater(this) }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.statusBarColor = Color.parseColor("#2F6FDE")
        window.navigationBarColor = Color.parseColor("#F3F5FB")
        @Suppress("DEPRECATION")
        window.decorView.systemUiVisibility = View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR

        migrate()

        web = WebView(this)
        web.setBackgroundColor(Color.parseColor("#F3F5FB"))
        setContentView(web)

        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
        }

        web.addJavascriptInterface(Bridge(), "PronoteNative")

        web.webViewClient = object : WebViewClient() {
            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) {
                    pageFailed = true
                    runOnUiThread { onServerError(error.description.toString()) }
                }
            }

            override fun onPageStarted(view: WebView, url: String, favicon: android.graphics.Bitmap?) {
                pageFailed = false
            }

            // Page chargée sans erreur : le prochain échec pourra de nouveau essayer l'autre adresse
            override fun onPageFinished(view: WebView, url: String) {
                if (!pageFailed) triedOther = false
                saveProfile(url)
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                val known = listOf(localUrl(), tailscaleUrl()).filter { it.isNotEmpty() }.map { Uri.parse(it).host }
                if (url.host in known) return false
                // Les autres sites s'ouvrent dans le navigateur : la page reste en place
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, url).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); true
                } catch (_: Exception) { false }
            }
        }

        if (localUrl().isEmpty() && tailscaleUrl().isEmpty()) askServer(null) else open()
        updater.check(manual = false)  // nouvelle version de l'APK ? (au plus toutes les 6 h)
    }

    // Au retour dans l'appli, on recharge pour voir les nouveaux messages
    override fun onRestart() {
        super.onRestart()
        if (serverUrl().isNotEmpty()) web.reload()
        updater.resumePendingInstall()
        updater.check(manual = false)
    }

    // Retour : page précédente, sinon on met l'appli en arrière-plan sans la fermer
    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
    }

    // ---------- adresses et mode ----------

    /** Anciennes versions : une seule adresse « server », parfois avec /discussions au bout. */
    private fun migrate() {
        val old = prefs.getString("server", null) ?: return
        if (!prefs.contains("local")) prefs.edit().putString("local", clean(old)).putString("mode", "local").apply()
        prefs.edit().remove("server").apply()
    }

    /** Garde seulement http(s)://hôte:port, sans chemin (l'appli s'ouvre toujours sur le tableau de bord). */
    private fun clean(raw: String): String {
        var url = raw.trim()
        if (url.isEmpty()) return ""
        if (!url.startsWith("http://") && !url.startsWith("https://")) url = "http://$url"
        val uri = Uri.parse(url)
        val host = uri.host ?: return ""
        val port = if (uri.port > 0) ":" + uri.port else ""
        return "${uri.scheme}://$host$port"
    }

    private fun localUrl(): String = prefs.getString("local", "") ?: ""
    private fun tailscaleUrl(): String = prefs.getString("tailscale", "") ?: ""
    private fun mode(): String {
        val m = prefs.getString("mode", "local") ?: "local"
        if (m == "tailscale" && tailscaleUrl().isEmpty()) return "local"
        if (m == "local" && localUrl().isEmpty() && tailscaleUrl().isNotEmpty()) return "tailscale"
        return m
    }

    private fun serverUrl(): String = if (mode() == "tailscale") tailscaleUrl() else localUrl()

    private fun open() {
        restoreProfile()
        web.loadUrl(serverUrl() + "/")
    }

    // Profil choisi au premier lancement (parent ou enfant) : gardé dans l'appli et
    // recopié sur les deux adresses (Local et Tailscale), pour ne pas le redemander.
    private fun saveProfile(url: String) {
        val cookies = CookieManager.getInstance().getCookie(url) ?: return
        val who = cookies.split(";").map { it.trim() }.firstOrNull { it.startsWith("profil=") }?.substringAfter("=")
        if (!who.isNullOrEmpty() && who != prefs.getString("profil", null)) {
            prefs.edit().putString("profil", who).apply()
            restoreProfile()
        }
        CookieManager.getInstance().flush()
    }

    private fun restoreProfile() {
        val who = prefs.getString("profil", null) ?: return
        val cm = CookieManager.getInstance()
        for (u in listOf(localUrl(), tailscaleUrl()).filter { it.isNotEmpty() }) {
            cm.setCookie(u, "profil=$who; Max-Age=315360000; Path=/; SameSite=Lax")
        }
        cm.flush()
    }

    private fun onServerError(description: String) {
        val other = if (mode() == "tailscale") "local" else "tailscale"
        val otherUrl = if (other == "tailscale") tailscaleUrl() else localUrl()
        if (!triedOther && otherUrl.isNotEmpty()) {
            triedOther = true
            prefs.edit().putString("mode", other).apply()
            Toast.makeText(this, "Pas de réponse : essai en mode ${label(other)}…", Toast.LENGTH_SHORT).show()
            open()
            return
        }
        askServer("Le serveur ne répond pas ($description). Vérifie le wifi ou Tailscale, ou les adresses.")
    }

    private fun label(m: String) = if (m == "tailscale") "Tailscale" else "Local"

    // Pont pour les pages : bouton 🏠 Local / 🌐 Tailscale et ⚙ Réglages
    inner class Bridge {
        @JavascriptInterface fun changeServer() = runOnUiThread { askServer(null) }
        @JavascriptInterface fun serverUrl(): String = this@MainActivity.serverUrl()
        @JavascriptInterface fun mode(): String = this@MainActivity.mode()
        @JavascriptInterface fun appVersion(): String = updater.currentVersion().toString()
        @JavascriptInterface fun checkUpdate() = runOnUiThread { updater.check(manual = true) }
    }

    private fun askServer(message: String?) {
        if (serverDialogOpen) return
        serverDialogOpen = true
        val density = resources.displayMetrics.density
        val pad = (20 * density).toInt()

        val group = RadioGroup(this).apply { orientation = RadioGroup.HORIZONTAL }
        val rLocal = RadioButton(this).apply { id = View.generateViewId(); text = "🏠 Local" }
        val rTail = RadioButton(this).apply { id = View.generateViewId(); text = "🌐 Tailscale" }
        group.addView(rLocal)
        group.addView(rTail)
        group.check(if (mode() == "tailscale") rTail.id else rLocal.id)

        fun field(value: String, hint: String) = EditText(this).apply {
            setText(value)
            this.hint = hint
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
        }
        fun caption(text: String) = TextView(this).apply {
            this.text = text
            setPadding(0, pad / 2, 0, 0)
        }
        val local = field(localUrl().ifEmpty { DEFAULT_LOCAL }, DEFAULT_LOCAL)
        val tail = field(tailscaleUrl(), "http://100.x.y.z:8085")

        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
            addView(caption("Mode de connexion"))
            addView(group)
            addView(caption("Adresse locale (wifi de la maison)"))
            addView(local)
            addView(caption("Adresse Tailscale (à l'extérieur), facultatif"))
            addView(tail)
        }

        AlertDialog.Builder(this)
            .setTitle("Connexion au CasaOS")
            .setMessage(message ?: "Si l'adresse du mode choisi ne répond pas, l'appli essaie l'autre.")
            .setView(box)
            .setCancelable(serverUrl().isNotEmpty())
            .setOnDismissListener { serverDialogOpen = false }
            .setPositiveButton("OK") { _, _ ->
                val chosen = if (group.checkedRadioButtonId == rTail.id) "tailscale" else "local"
                prefs.edit()
                    .putString("local", clean(local.text.toString()))
                    .putString("tailscale", clean(tail.text.toString()))
                    .putString("mode", chosen)
                    .apply()
                triedOther = false
                if (serverUrl().isEmpty()) askServer("Indique au moins une adresse.") else open()
            }
            .setNeutralButton("Réessayer") { _, _ -> triedOther = false; open() }
            .show()
    }

    companion object {
        private const val DEFAULT_LOCAL = "http://192.168.1.27:8085"
    }
}
