# Мост для страницы: методы вызываются из JavaScript по имени (R8 full mode safe)
-keepattributes *Annotation*
-keep public class app.platformer.android.WebBridge {
    @android.webkit.JavascriptInterface <methods>;
}
