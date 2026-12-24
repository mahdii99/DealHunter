// Talks to the same server as the website (app/main.py): no separate backend for the app.
import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

/// The site's address. Build with --dart-define=API_BASE=https://catchna.com once the domain is bought.
const String apiBase = String.fromEnvironment('API_BASE', defaultValue: 'https://catchna.com');

const _cookieName = 'dh_session';
const _visitorName = 'dh_v';
const _visitorSeen = 'dh_v_seen';
const _visitorDays = 180; // the same as the site's cookie (main.TRACK_JS) and /privacy
const _userAgent = 'Catchna-App/1.0';

class ApiError implements Exception {
  ApiError(this.status, [this.message = '']);
  final int status;
  final String message;

  /// What the shopper reads: the server's own Arabic message when it sends one, otherwise a plain one.
  String get friendly {
    if (message.isNotEmpty && RegExp(r'[؀-ۿ]').hasMatch(message)) return message;
    // the daily search limit always comes with the server's own Arabic words (above); a bare 429 is the server or
    // its host asking for a short pause, also while only browsing brands or deals (mahdy 2026-12-14)
    if (status == 429) return 'الموقع عليه ضغط دلوقتي، جرّب تاني كمان شوية.';
    if (status == 401) return 'محتاج تسجّل دخولك الأول.';
    if (status == 0) return 'مفيش اتصال بالنت، اتأكد من النت وجرّب تاني.';
    return 'حصلت مشكلة عندنا، جرّب تاني بعد شوية.';
  }

  @override
  String toString() => 'ApiError($status, $message)';
}

/// One line of /api/chat/stream (NDJSON): status, reply, partial, done, update or error; [seq] is its place in the
/// search. "retry" is the app's own: the connection dropped and it is waiting to pick the search up again.
class StreamEvent {
  StreamEvent(this.type, this.text, this.data, this.status, [this.seq]);
  final String type;
  final String? text;
  final Map<String, dynamic>? data;
  final int? status;
  final int? seq;

  static StreamEvent? parse(String line) {
    line = line.trim();
    if (line.isEmpty) return null;
    try {
      final m = jsonDecode(line);
      if (m is! Map<String, dynamic>) return null;
      final d = m['data'];
      return StreamEvent(m['type']?.toString() ?? '', m['text']?.toString(), d is Map<String, dynamic> ? d : null,
          m['status'] is int ? m['status'] as int : null, m['seq'] is int ? m['seq'] as int : null);
    } catch (_) {
      return null;
    }
  }
}

String newId() {
  final r = Random.secure();
  return List.generate(12, (_) => r.nextInt(256).toRadixString(16).padLeft(2, '0')).join();
}

/// Links and pictures go through our own server, like on the site: /go counts the click and adds the affiliate
/// code, /img serves a copy of the store's picture.
/// Stores whose program forbids a redirect of ours (Amazon Associates) are linked straight with our code and the
/// click is counted with /api/event instead, like the site's directUrl() (app/affiliate.py direct_link).
String goUrl(String url, {int? rank, String q = ''}) {
  final direct = directUrl(url);
  if (direct != null) {
    Api.instance.countClick(url, rank: rank, q: q.isEmpty ? 'app' : q); // (not awaited: never slows the tap)
    return direct;
  }
  final params = {'u': url, 'src': 'app', if (rank != null) 'rank': '$rank', if (q.isNotEmpty) 'q': q};
  return Uri.parse('$apiBase/go').replace(queryParameters: params).toString();
}

/// The affiliate rules from /api/config ("affiliate" and "affiliate_direct"), set once the app starts.
Map<String, dynamic> affiliateRules = {};
List<String> affiliateDirect = [];

void setAffiliate(Map<String, dynamic> cfg) {
  final rules = cfg['affiliate'];
  final direct = cfg['affiliate_direct'];
  affiliateRules = rules is Map<String, dynamic> ? rules : {};
  affiliateDirect = direct is List ? direct.map((d) => d.toString()).toList() : [];
}

/// The store link with our code when its store must be opened straight (no /go), else null.
String? directUrl(String url) {
  final u = Uri.tryParse(url);
  if (u == null || !(u.scheme == 'https' || u.scheme == 'http') || u.host.isEmpty) return null;
  var host = u.host.toLowerCase();
  if (host.startsWith('www.')) host = host.substring(4);
  final match = affiliateRules.keys.where((d) => host == d || host.endsWith('.$d')).toList();
  if (match.isEmpty) return null;
  final d = match.reduce((a, b) => b.length > a.length ? b : a); // the most specific domain wins, as on the server
  final rule = affiliateRules[d];
  if (!affiliateDirect.contains(d) || rule is! Map || rule['params'] is! Map) return null;
  final params = Map<String, String>.from(u.queryParameters);
  (rule['params'] as Map).forEach((k, v) => params[k.toString()] = v.toString());
  return u.replace(queryParameters: params).toString();
}

String imgUrl(String url) => Uri.parse('$apiBase/img').replace(queryParameters: {'u': url}).toString();

class Api {
  Api._();
  static final Api instance = Api._();

  final http.Client _client = http.Client();
  String? _session;
  // the same visitor number the site keeps in a cookie (main.VISITOR_COOKIE): one phone is one visitor on /admin
  String _visitor = '';

  Future<void> load() async {
    final prefs = await SharedPreferences.getInstance();
    _session = prefs.getString(_cookieName);
    _visitor = prefs.getString(_visitorName) ?? '';
    // like the site's cookie: the number lasts 180 days from the last time the app was opened, then a new one
    final now = DateTime.now().millisecondsSinceEpoch;
    final last = prefs.getInt(_visitorSeen) ?? 0;
    if (_visitor.isEmpty || (last > 0 && now - last > _visitorDays * 86400000)) {
      _visitor = newId().substring(0, 16);
      await prefs.setString(_visitorName, _visitor);
    }
    await prefs.setInt(_visitorSeen, now);
  }

  /// The app was opened: counted on /admin like a page of the site (nothing personal: the visitor number only).
  Future<void> countVisit() async {
    try {
      await post('/api/event', {'kind': 'visit', 'page': 'app', 'mobile': true, 'tz': DateTime.now().timeZoneName});
    } catch (_) {}
  }

  bool get hasSession => _session != null;

  String get _cookies => [
        if (_visitor.isNotEmpty) '$_visitorName=$_visitor',
        if (_session != null) '$_cookieName=$_session',
      ].join('; ');

  Map<String, String> _headers({bool json = false}) => {
        'User-Agent': _userAgent,
        'Accept': 'application/json',
        if (json) 'Content-Type': 'application/json',
        if (_cookies.isNotEmpty) 'Cookie': _cookies,
      };

  Future<void> _keepSession(http.BaseResponse r) async {
    final raw = r.headers['set-cookie'];
    if (raw == null) return;
    final m = RegExp('$_cookieName=([^;,\\s]*)').firstMatch(raw);
    if (m == null) return;
    final prefs = await SharedPreferences.getInstance();
    final v = m.group(1)!;
    if (v.isEmpty || v == '""') {
      _session = null;
      await prefs.remove(_cookieName);
    } else {
      _session = v;
      await prefs.setString(_cookieName, v);
    }
  }

  Future<void> clearSession() async {
    _session = null;
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_cookieName);
  }

  Future<dynamic> _send(String method, String path, {Object? body}) async {
    final req = http.Request(method, Uri.parse('$apiBase$path'));
    req.headers.addAll(_headers(json: body != null));
    if (body != null) req.body = jsonEncode(body);
    http.Response r;
    try {
      // the free server sleeps after 15 idle minutes and takes up to a minute to wake
      r = await http.Response.fromStream(await _client.send(req).timeout(const Duration(seconds: 90)));
    } on TimeoutException {
      throw ApiError(0);
    } catch (_) {
      throw ApiError(0);
    }
    await _keepSession(r);
    final text = utf8.decode(r.bodyBytes);
    if (r.statusCode >= 400) {
      var msg = '';
      try {
        final d = jsonDecode(text);
        if (d is Map && d['detail'] is String) msg = d['detail'] as String;
      } catch (_) {}
      if (r.statusCode == 401) await clearSession();
      throw ApiError(r.statusCode, msg);
    }
    return text.isEmpty ? null : jsonDecode(text);
  }

  Future<Map<String, dynamic>> get(String path) async => (await _send('GET', path)) as Map<String, dynamic>;
  Future<dynamic> post(String path, [Object? body]) => _send('POST', path, body: body ?? {});
  Future<dynamic> put(String path, Object body) => _send('PUT', path, body: body);
  Future<dynamic> patch(String path, Object body) => _send('PATCH', path, body: body);
  Future<dynamic> delete(String path) => _send('DELETE', path);

  /// A chat turn, as /api/chat/stream sends it: one event per line until "done" (and "update" when the first answer
  /// was the checked offers so far, with the search still going on).
  Stream<StreamEvent> chatStream(Map<String, dynamic> turn) => _ndjson('/api/chat/stream', turn);

  /// "دوّر في متاجر أكتر" under an answer with few offers: status lines, then "done" with the new offers.
  Stream<StreamEvent> moreStores(String request) =>
      _ndjson('/api/more/stream', {'request': request, 'run_id': newId()});

  /// Seconds without a connection before a search is given up (the server stops one nobody follows at 180).
  static const _reconnectMax = Duration(seconds: 170);

  /// The lines of one streamed search. When the connection drops (signal lost, the app sent to the background) the
  /// search goes on on the server: this asks again with the same run_id for the next line it needs, so the answer
  /// continues from where it stopped instead of starting over or breaking (mahdy 2026-12-19). Meanwhile it sends
  /// "retry" lines for the screen.
  Stream<StreamEvent> _ndjson(String path, Map<String, dynamic> turn) async* {
    final resumable = (turn['run_id'] ?? '').toString().isNotEmpty;
    var seq = 0, wait = 1500, idle = 0;
    DateTime? lost;
    final body = jsonEncode(turn);
    while (true) {
      var got = 0;
      StreamEvent failure;
      try {
        final req = http.Request('POST', Uri.parse('$apiBase$path${seq > 0 ? '?after=$seq' : ''}'));
        req.headers.addAll(_headers(json: true));
        req.body = body;
        final r = await _client.send(req).timeout(const Duration(seconds: 90));
        await _keepSession(r);
        if (r.statusCode >= 400) {
          final text = await r.stream.bytesToString();
          var msg = '';
          try {
            final d = jsonDecode(text);
            if (d is Map && d['detail'] is String) msg = d['detail'] as String;
          } catch (_) {}
          failure = StreamEvent('error', msg, _local('http', 'HTTP ${r.statusCode}'), r.statusCode);
          // what the server meant (the daily limit, a bad message) is the answer; a restarting server is not
          if (r.statusCode < 500 || !resumable) {
            yield failure;
            return;
          }
        } else {
          if (r.headers['x-run'] == 'new') seq = 0;  // the server lost the search meanwhile (it restarted): a new one
          final lines = r.stream.transform(utf8.decoder).transform(const LineSplitter());
          await for (final line in lines.timeout(const Duration(minutes: 4))) {
            final e = StreamEvent.parse(line);
            if (e == null) continue;
            if (e.seq != null) {
              if (e.seq! < seq) continue;
              seq = e.seq! + 1;
            }
            got++;
            lost = null;
            wait = 1500;
            idle = 0;
            yield e;
            // the server's last line: an error, the whole answer, or the update after the first answer
            if (e.type == 'error' || e.type == 'update' || (e.type == 'done' && e.data?['pending'] != true)) return;
          }
          failure = StreamEvent('error', null, _local('no_answer', 'stream ended'), 0);
          if (got == 0 && ++idle > 2) {  // it ended with nothing more to send
            yield failure;
            return;
          }
        }
      } catch (e) {
        failure = StreamEvent('error', null, _local('network', e), 0);
      }
      lost ??= DateTime.now();
      if (!resumable || DateTime.now().difference(lost) > _reconnectMax) {
        yield failure;
        return;
      }
      yield StreamEvent('retry', null, null, null);
      await Future.delayed(Duration(milliseconds: wait));
      wait = min(wait * 2, 8000);
    }
  }

  /// The app dropped this search (a new chat): the server stops it now instead of waiting for it to be picked up.
  Future<void> stopRun(String runId) async {
    try {
      await _send('POST', '/api/chat/stop', body: {'run_id': runId});
    } catch (_) {}
  }

  /// An error seen here, not sent by the server ("local"): the app reports it with [reportError].
  static Map<String, dynamic> _local(String kind, Object error) =>
      {'local': kind, 'error': error.toString().length > 300 ? error.toString().substring(0, 300) : error.toString()};

  /// An error the shopper saw that the server couldn't see itself (the connection dropped, the host answered while
  /// the server restarted, no answer came), for the owner's /admin page. Only the request and the step on screen
  /// are sent. Never throws.
  Future<void> reportError(String where, String kind,
      {int? status, String step = '', String request = '', String error = ''}) async {
    String cut(String s, int n) => s.length > n ? s.substring(0, n) : s;
    try {
      await _send('POST', '/api/chat/error', body: {
        'where': where,
        'kind': kind,
        'status': status == 0 ? null : status,
        'step': cut(step, 300),
        'request': cut(request, 600),
        'error': cut(error, 300),
      });
    } catch (_) {}
  }

  // --- accounts (Google sign-in makes the same session cookie as on the site) ---
  Future<Map<String, dynamic>> config() => get('/api/config');

  /// A store link opened straight (directUrl), counted for /admin as /go would have counted it.
  Future<void> countClick(String url, {int? rank, String q = ''}) async {
    var store = Uri.tryParse(url)?.host.toLowerCase() ?? '';
    if (store.startsWith('www.')) store = store.substring(4);
    try {
      await post('/api/event', {'kind': 'click', 'url': url, 'store': store, 'request': q, 'rank': ?rank});
    } catch (_) {}
  }
  Future<Map<String, dynamic>> me() => get('/api/me');
  /// Google's account sheet on Android: its ID token makes the same session as the site's Google button.
  Future<Map<String, dynamic>> googleSignIn(String idToken) async =>
      (await post('/api/auth/google', {'credential': idToken})) as Map<String, dynamic>;

  /// The session once the shopper signed in on /app/login in the browser, or null while they're still there.
  Future<Map<String, dynamic>?> appToken(String verifier) async {
    final d = await post('/api/auth/app-token', {'verifier': verifier});
    return d is Map<String, dynamic> && d['user'] != null ? d : null;
  }
  Future<void> signOut() async {
    try {
      await post('/api/auth/logout');
    } catch (_) {}
    await clearSession();
  }

  Future<List<dynamic>> watches() async => (await get('/api/watches'))['watches'] as List<dynamic>? ?? [];
  Future<void> follow(Map<String, dynamic> offer) => post('/api/watches', {
        'url': offer['url'],
        'title': (offer['title'] ?? '').toString(),
        'store': (offer['store'] ?? '').toString(),
        'image': (offer['image'] ?? '').toString(),
        'price': offer['price'],
        'option': (offer['option'] ?? '').toString(),
      });
  Future<void> unfollow(int id) => delete('/api/watches/$id');

  Future<Map<String, dynamic>> notifications() => get('/api/notifications');
  Future<void> notificationsSeen() => post('/api/notifications/seen');
  /// This phone's Firebase token: price-drop alerts reach it at once, with the app closed (app/push.py).
  Future<void> pushToken(String token, String platform) =>
      post('/api/push/token', {'token': token, 'platform': platform});
  Future<void> dropPushToken(String token) => _send('DELETE', '/api/push/token', body: {'token': token});

  Future<List<dynamic>> chats() async => (await get('/api/chats'))['chats'] as List<dynamic>? ?? [];
  Future<Map<String, dynamic>> chat(String id) => get('/api/chats/$id');
  Future<void> saveChat(String id, String title, Map<String, dynamic> data) =>
      put('/api/chats/$id', {'title': title, 'data': data});
  Future<void> deleteChat(String id) => delete('/api/chats/$id');

  // --- pages that need no account ---
  Future<Map<String, dynamic>> deals() => get('/api/deals');

  /// The home screen's strip: the strongest discounts we confirmed ourselves, stores and sections mixed (empty when the
  /// server has too few). Same card fields as [deals].
  Future<List<Map<String, dynamic>>> topDeals() async {
    final d = await _send('GET', '/api/deals/top');
    final list = d is Map ? d['deals'] : null;
    return list is List
        ? list.whereType<Map>().map((m) => m.cast<String, dynamic>()).where((m) => m['proven'] == true).toList()
        : [];
  }

  /// Search with a photo (a small JPEG): what product it shows, as words to search, and for clothes a look-alike
  /// list of the local brands' products (/brands?look=...).
  /// [look]: the brands tab's photo button, which wants the look-alike list whatever the photo shows.
  Future<Map<String, dynamic>> photo(List<int> jpeg, String words, {bool look = false}) async =>
      (await post('/api/image', {
        'image': 'data:image/jpeg;base64,${base64Encode(jpeg)}',
        'text': words,
        'lang': 'ar',
        if (look) 'look': true,
      })) as Map<String, dynamic>;

  /// The site's /brands page as data: Egyptian local brands' products with the filters picked (empty ones left out).
  Future<Map<String, dynamic>> brands(Map<String, String> filters) {
    final q = {for (final e in filters.entries) if (e.value.isNotEmpty) e.key: e.value};
    return get(q.isEmpty ? '/api/brands' : '/api/brands?${Uri(queryParameters: q).query}');
  }

  /// "ضيف البراند بتاعك": its shop is read by the next run; an Instagram account waits for the owner's okay.
  Future<Map<String, dynamic>> addBrand(String link, String name) async =>
      (await post('/api/brands/submit', {'link': link, 'name': name})) as Map<String, dynamic>;
  Future<List<dynamic>> coupons() async => (await get('/api/coupons'))['coupons'] as List<dynamic>? ?? [];
  /// Request ideas from what's trending now (the server makes them twice a day); [] = keep the built-in ones.
  Future<List<String>> suggestions() async {
    final d = await _send('GET', '/api/suggestions');
    if (d is Map && d['ar'] is List && (d['ar'] as List).length >= 3) {
      return (d['ar'] as List).map((e) => e.toString()).toList();
    }
    return [];
  }

  // ---- the site's price pages (/p, /prices, /guides), as JSON for the app's own screens ----
  Future<Map<String, dynamic>> prices() => get('/api/prices');
  Future<Map<String, dynamic>> priceGroup(String path) => get('/api/prices/$path');
  Future<Map<String, dynamic>> product(String slug) => get('/api/products/$slug');
  Future<Map<String, dynamic>> guide(String slug) => get('/api/guides/$slug');
  Future<Map<String, dynamic>> stores() => get('/api/stores');
  Future<Map<String, dynamic>> store(String slug) => get('/api/stores/$slug');
  Future<Map<String, dynamic>> sponsored(String place) => get('/api/sponsored?place=$place');
  Future<Map<String, dynamic>> compare(List<String> slugs) =>
      get('/api/compare?s=${Uri.encodeQueryComponent(slugs.join(','))}');
  Future<Map<String, dynamic>> shopList(List<String> slugs) =>
      get('/api/list?s=${Uri.encodeQueryComponent(slugs.join(','))}');

  /// One store page's saved prices (the site's "تاريخ السعر" under a result): points, svg, verdict.
  Future<Map<String, dynamic>> history(String url, {num? price, num? old}) {
    final q = Uri(queryParameters: {
      'url': url,
      if (price != null) 'price': '$price',
      if (old != null && price != null && old > price) 'old': '$old',
    }).query;
    return get('/api/history?$q');
  }

  /// The shopper wrote while their search runs: the server adds it to that search, answers it, or says it's new.
  Future<Map<String, dynamic>> steer(Map<String, dynamic> turn) async =>
      (await post('/api/chat/steer', turn)) as Map<String, dynamic>;

  /// "النتيجة دي غلط": saved for review, like the site's report button.
  Future<void> report(String reason, Map<String, dynamic> offer, String request) => post('/api/report', {
        'reason': reason,
        'request': request,
        'url': offer['url'] ?? '',
        'store': offer['store'] ?? '',
        'title': (offer['title'] ?? '').toString().length > 300 ? (offer['title'] as String).substring(0, 300) : offer['title'] ?? '',
        'price': offer['price'],
      });

  /// The complaints & suggestions box (the site's feedback sheet and /contact page).
  Future<void> feedback(String kind, String message, String contact) =>
      post('/api/feedback', {'kind': kind, 'message': message, 'contact': contact, 'lang': 'ar'});
}
