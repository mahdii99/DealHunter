// The signed-in shopper (same account as on the site), what they follow and their unseen alerts.
import 'dart:convert';
import 'dart:math';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:url_launcher/url_launcher.dart';

import 'api.dart';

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
    try {
      final cfg = await Api.instance.config();
      signInOn = ((cfg['google_client_id'] as String?) ?? '').isNotEmpty;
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
      if (user != null) await loadWatches();
    } catch (_) {}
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

  bool waitingBrowser = false;
  int _attempt = 0;

  /// Google sign-in in the phone's browser on our site's own page (/app/login), like the site's Google button: the
  /// app keeps a secret, the page only gets its SHA-256, and the app collects the session with the secret.
  /// (Android's built-in Google sheet refused the app with a correct setup: "[16] Account reauth failed".)
  Future<String?> signIn() async {
    if (!signInOn) return 'تسجيل الدخول مش شغال دلوقتي.';
    final attempt = ++_attempt;
    final rnd = Random.secure();
    final verifier = base64Url.encode(List.generate(48, (_) => rnd.nextInt(256))).replaceAll('=', '');
    final challenge = base64Url.encode(sha256.convert(utf8.encode(verifier)).bytes).replaceAll('=', '');
    final page = Uri.parse('$apiBase/app/login').replace(queryParameters: {'challenge': challenge});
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
        user = d['user'] as Map<String, dynamic>?;
        unseen = (d['unseen'] as num?)?.toInt() ?? 0;
        if (user != null && user!['market'] == null) {
          // the site asks the region at sign-up; the app searches Egypt (the only live market) unless changed there
          try {
            await Api.instance.patch('/api/me', {'market': 'EG'});
            user = {...user!, 'market': 'EG'};
          } catch (_) {}
        }
        try {
          await closeInAppWebView();
        } catch (_) {}
        await loadWatches();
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
    user = null;
    unseen = 0;
    watched.clear();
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
