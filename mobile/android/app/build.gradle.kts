plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
}

// Defaults derive from canonical repo-root version.json so direct Gradle
// builds stamp the current release instead of stale hardcoded values.
// Release workflows still override via ZAYA_VERSION_CODE/NAME env vars.
val canonicalVersionFile = rootProject.file("../../version.json")
val canonicalVersionText = if (canonicalVersionFile.exists()) canonicalVersionFile.readText() else ""
val canonicalVersionName = Regex("\"version\"\\s*:\\s*\"([^\"]+)\"").find(canonicalVersionText)?.groupValues?.get(1) ?: "0.5.1"
val canonicalVersionCode = Regex("\"build\"\\s*:\\s*(\\d+)").find(canonicalVersionText)?.groupValues?.get(1) ?: "10008"

android {
    namespace = "com.zaya.companion"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.zaya.companion"
        minSdk = 26
        targetSdk = 36
        versionCode = providers.environmentVariable("ZAYA_VERSION_CODE").orElse(canonicalVersionCode).get().toInt()
        versionName = providers.environmentVariable("ZAYA_VERSION_NAME").orElse(canonicalVersionName).get()
    }

    sourceSets {
        // The owner's character art lives in mobile/android/assets so it can be
        // dropped in without touching the app module. Missing files fall back to
        // the bundled crop of the desktop assets.
        getByName("main").assets.srcDirs("src/main/assets", "assets")
    }

    val releaseStorePath = providers.environmentVariable("ZAYA_SIGNING_STORE").orNull
    if (!releaseStorePath.isNullOrBlank()) {
        signingConfigs {
            create("updates") {
                val store = file(releaseStorePath)
                if (!store.isFile) {
                    throw GradleException("ZAYA_SIGNING_STORE must point to an existing keystore file")
                }
                storeFile = store
                storePassword = providers.environmentVariable("ZAYA_STORE_PASSWORD").orElse("android").get()
                keyAlias = providers.environmentVariable("ZAYA_KEY_ALIAS").orElse("androiddebugkey").get()
                keyPassword = providers.environmentVariable("ZAYA_KEY_PASSWORD").orElse("android").get()
            }
        }
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.findByName("updates")
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
        }
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    packaging {
        resources.excludes += setOf("/META-INF/{AL2.0,LGPL2.1}", "/META-INF/versions/9/OSGI-INF/MANIFEST.MF")
    }
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

dependencies {
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    implementation(libs.androidx.lifecycle.runtime.compose)
    implementation(libs.androidx.lifecycle.process)
    implementation(libs.androidx.datastore.preferences)
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.graphics)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.compose.material3)
    implementation(libs.androidx.compose.material.icons.core)
    implementation(libs.okhttp)
    implementation(libs.kotlinx.coroutines.android)

    debugImplementation(libs.androidx.compose.ui.tooling)
    testImplementation(libs.junit)
    testImplementation(libs.json)
    testImplementation(libs.kotlinx.coroutines.test)

}
