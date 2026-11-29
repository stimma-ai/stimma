plugins { id("com.android.application") }

android {
    namespace = "ai.stimma.mobile"
    compileSdk = 36
    defaultConfig {
        applicationId = "ai.stimma.mobile"
        minSdk = 28
        targetSdk = 36
        versionCode = 1
        versionName = "0.1.0"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
    buildTypes {
        debug { applicationIdSuffix = ".debug" }
        release { isMinifyEnabled = false }
    }
    buildFeatures { buildConfig = true }
    sourceSets.getByName("androidTest").kotlin.srcDir("src/test/java")
    // The proxy failure table, shared with the UI tests.
    sourceSets.getByName("test").resources.srcDir("../../contract")
    sourceSets.getByName("androidTest").resources.srcDir("../../contract")
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("androidx.activity:activity-ktx:1.12.4")
    implementation("androidx.webkit:webkit:1.15.0")
    implementation("androidx.browser:browser:1.9.0")
    implementation("androidx.lifecycle:lifecycle-viewmodel-ktx:2.10.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20251224")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    testImplementation("com.squareup.okhttp3:okhttp-tls:4.12.0")
    androidTestImplementation("androidx.test:runner:1.7.0")
    androidTestImplementation("androidx.test.ext:junit:1.3.0")
    androidTestImplementation("androidx.test:core-ktx:1.7.0")
    androidTestImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    androidTestImplementation("com.squareup.okhttp3:okhttp-tls:4.12.0")
}

// Instrumented tests install over the debug app and uninstall it afterwards,
// so they refuse to run anywhere but one named emulator.
tasks.matching { it.name.startsWith("connected") && it.name.endsWith("AndroidTest") }.configureEach {
    doFirst {
        val serial = System.getenv("ANDROID_SERIAL").orEmpty()
        if (!serial.startsWith("emulator-")) {
            throw GradleException("UI tests run only on an emulator: set ANDROID_SERIAL=emulator-NNNN, or use `stimma mobile android test-ui`.")
        }
    }
}
