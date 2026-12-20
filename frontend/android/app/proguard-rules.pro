# Add project specific ProGuard rules here.
# You can control the set of applied configuration files using the
# proguardFiles setting in build.gradle.
#
# For more details, see
#   http://developer.android.com/guide/developing/tools/proguard.html

# If your project uses WebView with JS, uncomment the following
# and specify the fully qualified class name to the JavaScript interface
# class:
#-keepclassmembers class fqcn.of.javascript.interface.for.webview {
#   public *;
#}

# Uncomment this to preserve the line number information for
# debugging stack traces.
#-keepattributes SourceFile,LineNumberTable

# If you keep the line number information, uncomment this to
# hide the original source file name.
#-renamesourcefileattribute SourceFile

# ---- Audity release keeps (Capacitor must survive R8) ----
# The whole Capacitor runtime and bridge are reached by reflection and from JavaScript.
-keep class com.getcapacitor.** { *; }
-keep interface com.getcapacitor.** { *; }
-keep class org.apache.cordova.** { *; }
-dontwarn com.getcapacitor.**
-dontwarn org.apache.cordova.**
# Anything the web page can call.
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}
# The app's own activity and package (namespace stays com.finventory.app).
-keep class com.finventory.app.** { *; }
# Plugin annotations and the attributes R8 needs to read them.
-keepattributes *Annotation*, InnerClasses, EnclosingMethod, Signature, Exceptions
# Readable crash stack traces in Play Console (upload mapping.txt with the AAB).
-keepattributes SourceFile,LineNumberTable
-renamesourcefileattribute SourceFile
# androidx WebView support is looked up reflectively.
-keep class androidx.webkit.** { *; }
-dontwarn androidx.webkit.**
