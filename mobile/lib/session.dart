// The signed-in shopper (same account as on the site), what they follow and their unseen alerts.
import 'dart:io' show Platform;

import 'package:flutter/foundation.dart';
import 'package:google_sign_in/google_sign_in.dart';

import 'api.dart';

/// iOS needs its own Google client id (Google Cloud -> Credentials -> iOS client). Android uses the site's web
/// client id as the "server client id", so the token Google gives the app is accepted by /api/auth/google as is.
const String iosClientId = String.fromEnvironment('GOOGLE_IOS_CLIENT_ID');

class Session extends ChangeNotifier {
  Session._();
  static final Session instance = Session._();

  Map<String, dynamic>? user;
  int unseen = 0;
  bool signInOn = false; // the server has Google sign-in configured
  final Map<String, int> watched = {}; // product url -> watch id
  String? _webClientId;
  bool _googleReady = false;

  bool get signedIn => user != null;

  Future<void> start() async {
    await Api.instance.load();
    try {
      final cfg = await Api.instance.config();
      _webClientId = cfg['google_client_id'] as String?;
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

  /// Google's own sign-in sheet, then the server makes the same session as the site's Google button.
  Future<String?> signIn() async {
    if (!signInOn) return 'تسجيل الدخول مش شغال دلوقتي.';
    try {
      if (!_googleReady) {
        await GoogleSignIn.instance.initialize(
          serverClientId: _webClientId,
          clientId: !kIsWeb && Platform.isIOS && iosClientId.isNotEmpty ? iosClientId : null,
        );
        _googleReady = true;
      }
      final account = await GoogleSignIn.instance.authenticate();
      final token = account.authentication.idToken;
      if (token == null) return 'جوجل مرجّعش بيانات الدخول، جرّب تاني.';
      final d = await Api.instance.signIn(token);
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
      return null;
    } on GoogleSignInException catch (e) {
      // Android reports a setup problem (app not known to Google yet) as "canceled" too, so it's never silent
      final why = '(${e.code.name}${(e.description ?? '').isNotEmpty ? ': ${e.description}' : ''})';
      if (e.code == GoogleSignInExceptionCode.canceled) {
        return 'تسجيل الدخول اتقفل من غير ما يكمل. لو مكنتش انت اللي قفلته، ابعتلنا الرسالة دي: $why';
      }
      return 'مقدرناش نسجّل دخولك بجوجل $why';
    } on ApiError catch (e) {
      return e.friendly;
    } catch (e) {
      return 'مقدرناش نسجّل دخولك بجوجل ($e)';
    }
  }

  Future<void> signOut() async {
    await Api.instance.signOut();
    try {
      if (_googleReady) await GoogleSignIn.instance.signOut();
    } catch (_) {}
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
