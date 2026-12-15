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
import android.webkit.JavascriptInterface
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout

/**
 * Affiche les discussions Pronote résumées par pronote-manager (sur le CasaOS) dans une WebView,
 * comme l'appli Rameur. Rien n'est stocké sur le téléphone à part l'adresse du serveur.
 */
class MainActivity : Activity() {

    private lateinit var web: WebView
    private val prefs by lazy { getSharedPreferences("pronote", MODE_PRIVATE) }
    private var serverDialogOpen = false

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.statusBarColor = Color.parseColor("#F5F6F8")
        window.navigationBarColor = Color.parseColor("#F5F6F8")
        @Suppress("DEPRECATION")
        window.decorView.systemUiVisibility =
            View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR

        web = WebView(this)
        web.setBackgroundColor(Color.parseColor("#F5F6F8"))
        setContentView(web)

        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
        }

        web.addJavascriptInterface(Bridge(), "PronoteNative")

        web.webViewClient = object : WebViewClient() {
            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) runOnUiThread {
                    askServer("Le serveur ne répond pas à cette adresse (${error.description}).")
                }
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                if (url.host == Uri.parse(serverUrl()).host) return false
                // Les autres sites s'ouvrent dans le navigateur : la page reste en place
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, url).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); true
                } catch (_: Exception) { false }
            }
        }

        if (prefs.getString("server", null) == null) askServer(null) else web.loadUrl(startUrl())
    }

    // Au retour dans l'appli, on recharge pour voir les nouveaux messages
    override fun onRestart() {
        super.onRestart()
        if (prefs.contains("server")) web.reload()
    }

    // Retour : page précédente, sinon on met l'appli en arrière-plan sans la fermer
    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
    }

    private fun serverUrl(): String = prefs.getString("server", DEFAULT_SERVER) ?: DEFAULT_SERVER

    private fun startUrl(): String = serverUrl() + "/discussions"

    // Pont pour la page ⚙ Réglages : bouton « Changer l'adresse du serveur »
    inner class Bridge {
        @JavascriptInterface fun changeServer() = runOnUiThread { askServer(null) }
        @JavascriptInterface fun serverUrl(): String = this@MainActivity.serverUrl()
    }

    private fun askServer(message: String?) {
        if (serverDialogOpen) return
        serverDialogOpen = true
        val input = EditText(this).apply {
            setText(serverUrl())
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
        }
        val frame = FrameLayout(this).apply {
            val p = (20 * resources.displayMetrics.density).toInt()
            setPadding(p, p / 2, p, 0)
            addView(input)
        }
        AlertDialog.Builder(this)
            .setTitle("Adresse de Pronote sur le CasaOS")
            .setMessage(message ?: "Exemple : http://192.168.1.27:8085")
            .setView(frame)
            .setCancelable(prefs.contains("server"))
            .setOnDismissListener { serverDialogOpen = false }
            .setPositiveButton("OK") { _, _ ->
                var url = input.text.toString().trim().trimEnd('/')
                if (!url.startsWith("http")) url = "http://$url"
                if (url.endsWith("/discussions")) url = url.removeSuffix("/discussions")
                prefs.edit().putString("server", url).apply()
                web.loadUrl(startUrl())
            }
            .setNeutralButton("Réessayer") { _, _ -> web.loadUrl(startUrl()) }
            .show()
    }

    companion object {
        private const val DEFAULT_SERVER = "http://192.168.1.27:8085"
    }
}
