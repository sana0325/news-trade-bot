plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
    id("com.chaquo.python")
}

// -Pbot=funding — окремий застосунок «Funding» (лише стратегія FUNDING); без параметра — ndscan, як і було.
val fundingBot = project.findProperty("bot") == "funding"

android {
    namespace = "com.ndscan.bot"
    compileSdk = 35

    defaultConfig {
        // Сталий applicationId і ключ — оновлення ставляться поверх без втрати даних.
        applicationId = if (fundingBot) "com.ndscan.funding" else "com.ndscan.bot"
        manifestPlaceholders["appLabel"] = if (fundingBot) "Funding" else "ndscan"
        manifestPlaceholders["appIcon"] = if (fundingBot) "@drawable/ic_fund" else "@drawable/ic_bot"
        buildConfigField("boolean", "FUNDING", "$fundingBot")
        buildConfigField("String", "BOT", if (fundingBot) "\"Funding\"" else "\"ndscan\"")
        buildConfigField("String", "STORE_DIR", if (fundingBot) "\"fundbot\"" else "\"ndscan\"")
        minSdk = 26
        targetSdk = 35
        versionCode = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
        versionName = "1.0.${System.getenv("GITHUB_RUN_NUMBER") ?: "0"}"
        // -PemuTest: збірка під x86_64 лише для тесту на емуляторі в CI (реліз — ARM, як і було)
        ndk { abiFilters += if (project.hasProperty("emuTest")) listOf("x86_64") else listOf("arm64-v8a", "armeabi-v7a") }
    }

    signingConfigs {
        getByName("debug") {
            storeFile = file("debug.keystore")
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
    }

    buildTypes {
        debug { signingConfig = signingConfigs.getByName("debug") }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    buildFeatures { compose = true; buildConfig = true }
}

chaquopy {
    defaultConfig {
        version = "3.11"
        buildPython("python3.11")
        pip { install("requests"); install("websocket-client==1.8.0"); install("tzdata") }
    }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.10.01")
    implementation(composeBom)
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.material:material-icons-core")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("androidx.work:work-runtime-ktx:2.9.1")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
}
