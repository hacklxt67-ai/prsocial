package com.prsocial.bot;

import android.Manifest;
import android.app.Activity;
import android.app.ActivityManager;
import android.app.AlertDialog;
import android.app.Dialog;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.Window;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.JsPromptResult;
import android.webkit.JsResult;
import android.webkit.WebBackForwardList;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.net.HttpURLConnection;
import java.net.URL;
import org.json.JSONObject;

public class MainActivity extends Activity {
    private static final String STARTUP_ASSET_URL = "file:///android_asset/startup.html";
    private final Handler handler = new Handler(Looper.getMainLooper());
    private WebView webView;
    private TextView loading;
    private Dialog prSocialDialog;
    private WebView prSocialWebView;
    private Runnable prSocialPollTask;
    private BroadcastReceiver exitReceiver;
    private boolean exitReceiverRegistered = false;
    private boolean pageLoaded = false;
    private boolean startupLoaded = false;
    private boolean liteMode = false;
    private int attempts = 0;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(Color.rgb(3, 8, 28));
        getWindow().setNavigationBarColor(Color.rgb(3, 8, 28));
        ActivityManager manager = (ActivityManager) getSystemService(ACTIVITY_SERVICE);
        liteMode = Build.VERSION.SDK_INT <= 29 || (manager != null && manager.isLowRamDevice());

        Intent service = new Intent(this, BotServerService.class);
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(service); else startService(service);

        registerExitReceiver();

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.rgb(3, 8, 28));
        setContentView(root);

        // Reuse the startup WebView for the app instead of keeping two GPU-heavy WebViews alive.
        webView = new WebView(this);
        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        webView.setBackgroundColor(Color.rgb(3, 5, 27));
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(false);
        settings.setSupportZoom(false);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");
        webView.setOverScrollMode(WebView.OVER_SCROLL_NEVER);
        webView.setWebChromeClient(createAppWebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return handleNavigation(request.getUrl());
            }
            @Override public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return handleNavigation(Uri.parse(url));
            }
            @Override public void onPageFinished(WebView view, String url) {
                if (STARTUP_ASSET_URL.equals(url)) {
                    startupLoaded = true;
                    if (!pageLoaded) loading.setVisibility(TextView.GONE);
                } else if (url != null && isLocalAppUrl(Uri.parse(url))) {
                    pageLoaded = true;
                    view.clearHistory();
                    CookieManager.getInstance().flush();
                    loading.setVisibility(TextView.GONE);
                }
            }
            @Override public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) showConnectionRetry();
            }
        });
        root.addView(webView, new FrameLayout.LayoutParams(-1, -1));

        loading = new TextView(this);
        loading.setText("Connexion au serveur local...");
        loading.setTextColor(Color.WHITE);
        loading.setTextSize(15);
        loading.setGravity(Gravity.CENTER);
        loading.setPadding(28, 28, 28, 28);
        loading.setBackgroundColor(Color.rgb(3, 8, 28));
        loading.setVisibility(TextView.GONE);
        root.addView(loading, new FrameLayout.LayoutParams(-1, -1));

        webView.loadUrl(STARTUP_ASSET_URL);
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 20);
        }
        handler.post(this::tryLoad);
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (!pageLoaded && webView != null) {
            handler.post(this::tryLoad);
        }
    }

    private void registerExitReceiver() {
        if (exitReceiverRegistered) return;
        exitReceiver = new BroadcastReceiver() {
            @Override public void onReceive(Context context, Intent intent) {
                closePrSocialDialog();
                if (!isFinishing()) {
                    finishAndRemoveTask();
                }
            }
        };
        IntentFilter filter = new IntentFilter(BotServerService.ACTION_APP_EXIT);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(exitReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(exitReceiver, filter);
        }
        exitReceiverRegistered = true;
    }

    private WebChromeClient createAppWebChromeClient() {
        return new WebChromeClient() {
            @Override public android.graphics.Bitmap getDefaultVideoPoster() {
                return android.graphics.Bitmap.createBitmap(1, 1, android.graphics.Bitmap.Config.ARGB_8888);
            }
            @Override public boolean onJsAlert(WebView view, String url, String message, JsResult result) {
                if (isFinishing()) {
                    result.cancel();
                    return true;
                }
                final boolean[] settled = {false};
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("PR.Social Bot")
                        .setMessage(message == null ? "" : message)
                        .setPositiveButton("OK", (d, w) -> {
                            if (!settled[0]) { settled[0] = true; result.confirm(); }
                        })
                        .setOnCancelListener(d -> {
                            if (!settled[0]) { settled[0] = true; result.cancel(); }
                        })
                        .show();
                return true;
            }

            @Override public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
                if (isFinishing()) {
                    result.cancel();
                    return true;
                }
                final boolean[] settled = {false};
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("Confirmation")
                        .setMessage(message == null ? "" : message)
                        .setPositiveButton("Confirmer", (d, w) -> {
                            if (!settled[0]) { settled[0] = true; result.confirm(); }
                        })
                        .setNegativeButton("Annuler", (d, w) -> {
                            if (!settled[0]) { settled[0] = true; result.cancel(); }
                        })
                        .setOnCancelListener(d -> {
                            if (!settled[0]) { settled[0] = true; result.cancel(); }
                        })
                        .show();
                return true;
            }

            @Override public boolean onJsPrompt(WebView view, String url, String message, String defaultValue, JsPromptResult result) {
                if (isFinishing()) {
                    result.cancel();
                    return true;
                }
                final EditText input = new EditText(MainActivity.this);
                if (defaultValue != null) input.setText(defaultValue);
                final boolean[] settled = {false};
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("PR.Social Bot")
                        .setMessage(message == null ? "" : message)
                        .setView(input)
                        .setPositiveButton("OK", (d, w) -> {
                            if (!settled[0]) { settled[0] = true; result.confirm(input.getText().toString()); }
                        })
                        .setNegativeButton("Annuler", (d, w) -> {
                            if (!settled[0]) { settled[0] = true; result.cancel(); }
                        })
                        .setOnCancelListener(d -> {
                            if (!settled[0]) { settled[0] = true; result.cancel(); }
                        })
                        .show();
                return true;
            }
        };
    }

    private boolean isLocalAppUrl(Uri uri) {
        return uri != null && "127.0.0.1".equals(uri.getHost()) && uri.getPort() == 8787;
    }

    private boolean handleNavigation(Uri uri) {
        if (isLocalAppUrl(uri) || STARTUP_ASSET_URL.equals(uri.toString())) return false;
        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(java.util.Locale.ROOT);
        String host = uri.getHost() == null ? "" : uri.getHost().toLowerCase(java.util.Locale.ROOT);
        boolean approved = "https".equals(scheme) && ("wa.me".equals(host) || "www.facebook.com".equals(host) || "facebook.com".equals(host));
        if (approved) {
            try { startActivity(new Intent(Intent.ACTION_VIEW, uri)); } catch (Exception ignored) { }
        }
        return true;
    }

    private void showConnectionRetry() {
        pageLoaded = false;
        if (loading != null) {
            loading.setText("Le serveur local redémarre...");
            loading.setVisibility(TextView.VISIBLE);
        }
        handler.postDelayed(this::tryLoad, 500);
    }

    private void tryLoad() {
        if (isFinishing() || webView == null || pageLoaded) return;
        attempts++;
        new Thread(() -> {
            HttpURLConnection connection = null;
            boolean ready = false;
            try {
                connection = (HttpURLConnection) new URL("http://127.0.0.1:8787/api/auth/state").openConnection();
                connection.setConnectTimeout(250);
                connection.setReadTimeout(250);
                connection.setRequestMethod("GET");
                int status = connection.getResponseCode();
                ready = status >= 200 && status < 500;
            } catch (Exception ignored) {
            } finally { if (connection != null) connection.disconnect(); }
            final boolean serverReady = ready;
            handler.post(() -> {
                if (isFinishing() || webView == null || pageLoaded) return;
                if (serverReady) {
                    pageLoaded = true;
                    if (startupLoaded) {
                        webView.evaluateJavascript("setStartupProgress(100)", null);
                    }
                    String url = "http://127.0.0.1:8787/" + (liteMode ? "?android_lite=1" : "");
                    webView.loadUrl(url);
                    return;
                }
                if (startupLoaded) {
                    int progress = Math.min(95, 12 + (attempts * 3));
                    webView.evaluateJavascript("setStartupProgress(" + progress + ")", null);
                }
                if (attempts >= 40 && loading != null) {
                    loading.setText("Le serveur local tarde à démarrer. Nouvelle tentative automatique...");
                    loading.setVisibility(TextView.VISIBLE);
                }
                handler.postDelayed(this::tryLoad, attempts < 40 ? 180 : 1200);
            });
        }, "prsocial-server-probe").start();
    }

    private boolean canNavigateBackExcludingStartup() {
        if (webView == null || !webView.canGoBack()) return false;
        WebBackForwardList list = webView.copyBackForwardList();
        int idx = list.getCurrentIndex();
        if (idx <= 0) return false;
        String prevUrl = list.getItemAtIndex(idx - 1) != null ? list.getItemAtIndex(idx - 1).getUrl() : "";
        return prevUrl != null && !STARTUP_ASSET_URL.equals(prevUrl);
    }

    @Override public void onBackPressed() {
        if (prSocialDialog != null && prSocialDialog.isShowing()) {
            prSocialDialog.cancel();
            return;
        }
        if (webView != null && pageLoaded) {
            webView.evaluateJavascript(
                    "(function(){try{return window.__handleAndroidBack?window.__handleAndroidBack():'root';}catch(e){return 'root';}})()",
                    value -> {
                        if (isFinishing()) return;
                        if ("\"handled\"".equals(value) || "handled".equals(value)) {
                            return;
                        }
                        if (canNavigateBackExcludingStartup()) {
                            webView.goBack();
                        } else {
                            moveTaskToBack(true);
                        }
                    }
            );
            return;
        }
        moveTaskToBack(true);
    }

    @Override protected void onPause() {
        try { CookieManager.getInstance().flush(); } catch (Exception ignored) { }
        super.onPause();
    }

    @Override protected void onDestroy() {
        if (exitReceiverRegistered && exitReceiver != null) {
            try { unregisterReceiver(exitReceiver); } catch (Exception ignored) { }
            exitReceiverRegistered = false;
        }
        closePrSocialDialog();
        if (webView != null) {
            webView.stopLoading();
            webView.setWebChromeClient(null);
            webView.setWebViewClient(null);
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }

    private class AndroidBridge {
        @JavascriptInterface public void openPrSocialLogin(final String targetProfile) {
            handler.post(() -> {
                if (isFinishing() || webView == null) return;
                String currentUrl = webView.getUrl();
                if (currentUrl == null || !isLocalAppUrl(Uri.parse(currentUrl))) return;
                showPrSocialLoginDialog(targetProfile == null ? "" : targetProfile);
            });
        }
    }

    private static String extractCookieValue(String cookieHeader, String key) {
        if (cookieHeader == null || cookieHeader.isEmpty() || key == null) return "";
        String prefix = key + "=";
        String[] parts = cookieHeader.split(";");
        for (String raw : parts) {
            String item = raw.trim();
            if (item.startsWith(prefix)) {
                return item.substring(prefix.length()).trim();
            }
        }
        return "";
    }

    private static boolean looksLikeJwt(String token) {
        if (token == null) return false;
        String t = token.trim();
        if (t.length() < 20) return false;
        int dots = 0;
        for (int i = 0; i < t.length(); i++) {
            if (t.charAt(i) == '.') dots++;
        }
        return dots == 2;
    }

    private void deliverCaptureEvent(JSONObject payload) {
        handler.post(() -> {
            if (webView == null) return;
            String js = "window.__onAndroidPrSocialCaptured && window.__onAndroidPrSocialCaptured(" + payload.toString() + ");";
            webView.evaluateJavascript(js, null);
        });
    }

    private void deliverCaptureCancelled(String targetProfile, String reason) {
        try {
            JSONObject payload = new JSONObject();
            payload.put("ok", false);
            payload.put("targetProfile", targetProfile == null ? "" : targetProfile);
            payload.put("error", reason == null ? "Connexion PR.Social annulée." : reason);
            deliverCaptureEvent(payload);
        } catch (Exception ignored) { }
    }

    private void closePrSocialDialog() {
        if (prSocialPollTask != null) {
            handler.removeCallbacks(prSocialPollTask);
            prSocialPollTask = null;
        }
        if (prSocialWebView != null) {
            try {
                prSocialWebView.stopLoading();
                prSocialWebView.setWebViewClient(null);
                prSocialWebView.destroy();
            } catch (Exception ignored) { }
            prSocialWebView = null;
        }
        if (prSocialDialog != null) {
            try {
                if (prSocialDialog.isShowing()) prSocialDialog.dismiss();
            } catch (Exception ignored) { }
            prSocialDialog = null;
        }
    }

    private void showPrSocialLoginDialog(final String targetProfile) {
        closePrSocialDialog();

        final Dialog dialog = new Dialog(this, android.R.style.Theme_Black_NoTitleBar_Fullscreen);
        dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
        prSocialDialog = dialog;

        LinearLayout container = new LinearLayout(this);
        container.setOrientation(LinearLayout.VERTICAL);
        container.setBackgroundColor(Color.rgb(5, 9, 30));

        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        topBar.setPadding(24, 18, 24, 18);
        topBar.setBackgroundColor(Color.rgb(10, 16, 50));

        TextView title = new TextView(this);
        title.setText("Connexion PR.Social");
        title.setTextColor(Color.WHITE);
        title.setTextSize(16);
        LinearLayout.LayoutParams titleParams = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        topBar.addView(title, titleParams);

        final boolean[] completed = {false};

        Button closeBtn = new Button(this);
        closeBtn.setText("Fermer");
        closeBtn.setAllCaps(false);
        closeBtn.setTextColor(Color.WHITE);
        closeBtn.setBackgroundColor(Color.rgb(74, 34, 178));
        closeBtn.setOnClickListener(v -> {
            if (!completed[0]) {
                completed[0] = true;
                closePrSocialDialog();
                deliverCaptureCancelled(targetProfile, "Connexion PR.Social fermée par l'utilisateur.");
            }
        });
        topBar.addView(closeBtn);
        container.addView(topBar, new LinearLayout.LayoutParams(-1, LinearLayout.LayoutParams.WRAP_CONTENT));

        TextView hintBar = new TextView(this);
        hintBar.setText("Connectez-vous à votre compte PR.Social ci-dessous : le jeton sera détecté automatiquement.");
        hintBar.setTextColor(Color.rgb(190, 212, 255));
        hintBar.setTextSize(12);
        hintBar.setPadding(24, 10, 24, 12);
        hintBar.setBackgroundColor(Color.rgb(7, 12, 39));
        container.addView(hintBar, new LinearLayout.LayoutParams(-1, LinearLayout.LayoutParams.WRAP_CONTENT));

        final WebView captureView = new WebView(this);
        prSocialWebView = captureView;
        WebSettings cs = captureView.getSettings();
        cs.setJavaScriptEnabled(true);
        cs.setDomStorageEnabled(true);
        cs.setDatabaseEnabled(true);
        cs.setSupportZoom(true);
        cs.setBuiltInZoomControls(true);
        cs.setDisplayZoomControls(false);

        final CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= 21) cm.setAcceptThirdPartyCookies(captureView, true);

        final String previousToken = extractCookieValue(cm.getCookie("https://pr.social"), "token");
        final boolean[] sawFreshSession = {previousToken.isEmpty()};
        final boolean[] clearedWebStorage = {false};

        // Clear only PR.Social's auth cookie so local 127.0.0.1 session stays intact.
        for (String exp : new String[]{
                "token=; Path=/; Max-Age=0",
                "token=; Path=/; Max-Age=0; Secure",
                "token=; Domain=pr.social; Path=/; Max-Age=0",
                "token=; Domain=pr.social; Path=/; Max-Age=0; Secure",
                "token=; Domain=.pr.social; Path=/; Max-Age=0",
                "token=; Domain=.pr.social; Path=/; Max-Age=0; Secure"
        }) {
            cm.setCookie("https://pr.social/", exp);
        }
        cm.flush();

        final Runnable checkCookies = new Runnable() {
            @Override public void run() {
                if (completed[0] || prSocialDialog == null || !dialog.isShowing() || prSocialWebView == null) return;
                try {
                    String rawCookies = cm.getCookie("https://pr.social");
                    String tok = extractCookieValue(rawCookies, "token");
                    if (!looksLikeJwt(tok)) {
                        sawFreshSession[0] = true;
                    } else if (sawFreshSession[0] || !tok.equals(previousToken)) {
                        completed[0] = true;
                        String cf = extractCookieValue(rawCookies, "cf_clearance");
                        String ua = captureView.getSettings().getUserAgentString();
                        cm.flush();
                        closePrSocialDialog();
                        JSONObject payload = new JSONObject();
                        payload.put("ok", true);
                        payload.put("targetProfile", targetProfile);
                        payload.put("token", tok);
                        payload.put("cf_clearance", cf);
                        payload.put("user_agent", ua == null ? "" : ua);
                        deliverCaptureEvent(payload);
                        return;
                    }
                } catch (Exception ignored) { }
                handler.postDelayed(this, 900);
            }
        };
        prSocialPollTask = checkCookies;

        captureView.setWebChromeClient(new WebChromeClient());
        captureView.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                String s = u.getScheme() == null ? "" : u.getScheme().toLowerCase(java.util.Locale.ROOT);
                return !("https".equals(s) || "http".equals(s));
            }
            @Override public boolean shouldOverrideUrlLoading(WebView view, String url) {
                Uri u = Uri.parse(url);
                String s = u.getScheme() == null ? "" : u.getScheme().toLowerCase(java.util.Locale.ROOT);
                return !("https".equals(s) || "http".equals(s));
            }
            @Override public void onPageFinished(WebView view, String url) {
                if (!clearedWebStorage[0] && url != null && url.startsWith("https://pr.social/login")) {
                    clearedWebStorage[0] = true;
                    sawFreshSession[0] = true;
                    view.evaluateJavascript("try{localStorage.clear();sessionStorage.clear();}catch(e){}", null);
                }
                if (!completed[0]) handler.post(checkCookies);
            }
        });

        container.addView(captureView, new LinearLayout.LayoutParams(-1, 0, 1f));
        dialog.setContentView(container);
        dialog.setOnCancelListener(d -> {
            if (!completed[0]) {
                completed[0] = true;
                closePrSocialDialog();
                deliverCaptureCancelled(targetProfile, "Connexion PR.Social annulée.");
            }
        });
        dialog.show();
        handler.postDelayed(() -> {
            if (!completed[0] && prSocialWebView != null) {
                prSocialWebView.loadUrl("https://pr.social/login");
                handler.postDelayed(checkCookies, 1000);
            }
        }, 120);
    }
}
