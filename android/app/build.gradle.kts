plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "fr.matgiro.pronote"
    compileSdk = 35

    defaultConfig {
        applicationId = "fr.matgiro.pronote"
        minSdk = 26
        targetSdk = 34
        // Chaque construction GitHub augmente le numéro : le téléphone accepte la mise à jour
        versionCode = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
        versionName = "1.0." + (System.getenv("GITHUB_RUN_NUMBER") ?: "0")
    }

    // Clé fixe incluse dans le projet : toutes les versions ont la même signature (usage personnel)
    signingConfigs {
        create("pronote") {
            storeFile = file("../keystore/pronote.jks")
            storePassword = "pronote-app"
            keyAlias = "pronote"
            keyPassword = "pronote-app"
        }
    }

    buildTypes {
        getByName("debug") { signingConfig = signingConfigs.getByName("pronote") }
        getByName("release") {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("pronote")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }

    lint {
        abortOnError = false
        checkReleaseBuilds = false
    }
}
