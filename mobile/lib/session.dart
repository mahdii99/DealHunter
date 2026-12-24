// The signed-in shopper (same account as on the site), what they follow and their unseen alerts.
import 'dart:convert';
import 'dart:io' show Platform;
import 'dart:math';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:google_sign_in/google_sign_in.dart';
import 'package:url_launcher/url_launcher.dart';

import 'api.dart';
import 'notify.dart';

class Session extends ChangeNotifier {
  Session._();
  static final Session instance = Session._();

  Map<String, dynamic>? user;
  int unseen = 0;
  bool signInOn = false; // the server has Google sign-in configured
  final Map<String, int> watched = {}; // product url -> watch id

  bool get signedIn => user != null;

  Future<void> start() async {
    await Api.instance.load();
    Api.instance.countVisit(); // (not awaited: never slows the start)
    try {
      final cfg = await Api.instance.config();
      _webClientId = cfg['google_client_id'] as String?;
      setAffiliate(cfg);
      signInOn = (_webClientId ?? '').isNotEmpty;
    } catch (_) {}
    await refresh();
  }

  Future<void> refresh() async {
    if (!Api.instance.hasSession) {
      notifyListeners();
      return;
    }
    try {
      final d = await Api.instance.me();
      user = d['user'] as Map<String, dynamic>?;
      unseen = (d['unseen'] as num?)?.toInt() ?? 0;
      if (user != null) {
        await loadWatches();
        PhoneAlerts.startBackground().catchError((_) {});
      }
    } catch (_) {}
    notifyListeners();
  }

  /// While the app is open: the unseen count on the bell, and a notification with sound for a new alert.
  Future<void> checkAlerts() async {
    if (!signedIn) return;
    try {
      final d = await Api.instance.notifications();
      unseen = (d['unseen'] as num?)?.toInt() ?? unseen;
      await PhoneAlerts.showNew(d['notifications'] as List? ?? const []);
      notifyListeners();
    } catch (_) {}
  }

  /// The interests tiles were never shown to this account (picked or skipped): the app asks once.
  bool get needsInterests => user != null && (user!['prefs'] as Map?)?['interests_asked'] != true;

  /// Saves preferences (interests, how often deals are sent) like the site's settings.
  Future<void> savePrefs(Map<String, dynamic> prefs) async {
    final d = await Api.instance.patch('/api/me', {'prefs': prefs});
    final u = d is Map ? d['user'] : null;
    if (u is Map) user = u.cast<String, dynamic>();
    notifyListeners();
  }

  Future<void> loadWatches() async {
    try {
      final list = await Api.instance.watches();
      watched
        ..clear()
        ..addEntries(list.whereType<Map>().map((w) => MapEntry(w['url'].toString(), (w['id'] as num).toInt())));
    } catch (_) {}
    notifyListeners();
  }

  String? _webClientId;
  bool _googleReady = false;
  bool waitingBrowser = false;
  int _attempt = 0;

  /// Google sign-in in the phone's browser on our site's own page (/app/login), like the site's Google button: the
  /// app keeps a secret, the page only gets its SHA-256, and the app collects the session with the secret.
  /// (Android's built-in Google sheet refused the app with a correct setup: "[16] Account reauth failed".)
  /// Android: Google's own account sheet first, like most apps. When Google refuses it for a reason other than the
  /// shopper closing it (seen: "[16] Account reauth failed" with a correct setup, a known Google-side problem),
  /// the browser page opens by itself. iPhone: the browser page (Apple's own Google sheet needs an iOS client).
  Future<String?> signIn() async {
    if (!signInOn) return 'تسجيل الدخول مش شغال دلوقتي.';
    if (!kIsWeb && Platform.isAndroid) {
      try {
        if (!_googleReady) {
          await GoogleSignIn.instance.initialize(serverClientId: _webClientId);
          _googleReady = true;
        }
        final token = (await GoogleSignIn.instance.authenticate()).authentication.idToken;
        if (token != null) {
          await _signedIn(await Api.instance.googleSignIn(token));
          return null;
        }
      } on GoogleSignInException catch (e) {
        final why = (e.description ?? '').toLowerCase();
        if (e.code == GoogleSignInExceptionCode.canceled && why.contains('by the user')) return null;
      } on ApiError catch (e) {
        if (e.status == 0) return e.friendly;
      } catch (_) {}
    }
    return _browserSignIn();
  }

  Future<void> _signedIn(Map<String, dynamic> d) async {
    user = d['user'] as Map<String, dynamic>?;
    unseen = (d['unseen'] as num?)?.toInt() ?? 0;
    if (user != null && user!['market'] == null) {
      // the site asks the region at sign-up; the app searches Egypt (the only live market) unless changed there
      try {
        await Api.instance.patch('/api/me', {'market': 'EG'});
        user = {...user!, 'market': 'EG'};
      } catch (_) {}
    }
    await loadWatches();
    notifyListeners();
    // price-drop notifications on the phone: the system asks once, then the background check starts
    PhoneAlerts.ask().then((_) => PhoneAlerts.startBackground()).catchError((_) {});
  }

  Future<String?> _browserSignIn() async {
    final attempt = ++_attempt;
    final rnd = Random.secure();
    final verifier = base64Url.encode(List.generate(48, (_) => rnd.nextInt(256))).replaceAll('=', '');
    final challenge = base64Url.encode(sha256.convert(utf8.encode(verifier)).bytes).replaceAll('=', '');
    final page = Uri.parse('$apiBase/app/login').replace(queryParameters: {'challenge': challenge, 'app': 'catchna'});
    final opened = await launchUrl(page, mode: LaunchMode.inAppBrowserView);
    if (!opened) return 'مقدرناش نفتح صفحة تسجيل الدخول.';
    waitingBrowser = true;
    notifyListeners();
    try {
      final until = DateTime.now().add(const Duration(minutes: 10));
      while (DateTime.now().isBefore(until) && attempt == _attempt && waitingBrowser) {
        await Future<void>.delayed(const Duration(seconds: 2));
        Map<String, dynamic>? d;
        try {
          d = await Api.instance.appToken(verifier);
        } on ApiError catch (e) {
          if (e.status != 0) return e.friendly;
          continue; // no network for a moment: keep waiting
        }
        if (d == null) continue; // still on Google's page
        try {
          await closeInAppWebView();
        } catch (_) {}
        await _signedIn(d);
        return null;
      }
      return attempt == _attempt && waitingBrowser ? 'خلص وقت تسجيل الدخول، جرّب تاني.' : null;
    } finally {
      if (attempt == _attempt) waitingBrowser = false;
      notifyListeners();
    }
  }

  void cancelSignIn() {
    waitingBrowser = false;
    _attempt++;
    notifyListeners();
  }

  Future<void> signOut() async {
    await Api.instance.signOut();
    try {
      if (_googleReady) await GoogleSignIn.instance.signOut();
    } catch (_) {}
    user = null;
    unseen = 0;
    watched.clear();
    PhoneAlerts.stopBackground().catchError((_) {});
    notifyListeners();
  }

  /// "تابع السعر": returns an error to show, or null.
  Future<String?> toggleFollow(Map<String, dynamic> offer) async {
    final url = offer['url']?.toString() ?? '';
    try {
      if (watched.containsKey(url)) {
        await Api.instance.unfollow(watched[url]!);
        watched.remove(url);
      } else {
        await Api.instance.follow(offer);
        await loadWatches();
        PhoneAlerts.ask().then((_) => PhoneAlerts.startBackground()).catchError((_) {}); // so the drop rings
      }
      notifyListeners();
      return null;
    } on ApiError catch (e) {
      return e.friendly;
    }
  }

  void seen() {
    unseen = 0;
    notifyListeners();
  }
}
