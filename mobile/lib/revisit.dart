// A shopper coming back to the same product: what changed since THEIR last visit, like the site's markRevisit
// (static/index.html). Kept on the phone only (nothing sent to us). Only prices checked on the store's page
// (checked_at) are kept and compared. A look an hour or more after the last one is another visit; "prev" is the
// price at the visit before this one, so the line stays the same while the answer is redrawn in the same visit.
import 'dart:convert';

import 'package:shared_preferences/shared_preferences.dart';

import 'format.dart';

class Revisit {
  Revisit._();
  static final instance = Revisit._();
  static const _seenKey = 'revisit_seen', _askedKey = 'revisit_asked';
  static const visitGap = 3600, seenMax = 400, askedMax = 60; // seconds, entries

  Map<String, dynamic> _seen = {}, _asked = {};

  Future<void> load() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      _seen = (jsonDecode(prefs.getString(_seenKey) ?? '{}') as Map).cast<String, dynamic>();
      _asked = (jsonDecode(prefs.getString(_askedKey) ?? '{}') as Map).cast<String, dynamic>();
    } catch (_) {
      _seen = {};
      _asked = {};
    }
  }

  static String askKey(String s) => s
      .toLowerCase()
      .replaceAllMapped(RegExp('[٠-٩]'), (m) => '${m[0]!.codeUnitAt(0) - 1632}')
      .replaceAll(RegExp('[أإآ]'), 'ا')
      .replaceAll('ة', 'ه')
      .replaceAll('ى', 'ي')
      .replaceAll(RegExp('[\u064B-\u0652ـ]'), '')
      .replaceAll(RegExp(r'[^\p{L}\p{N}]+', unicode: true), ' ')
      .trim();

  /// map[key] = {v, at, prev?}; returns the entry from an earlier visit, if any.
  static Map<String, dynamic>? remember(Map<String, dynamic> map, String key, num value, int now, int max) {
    final e = map.remove(key);
    Map<String, dynamic>? prev;
    if (e is Map) {
      prev = now - (e['at'] as num) >= visitGap
          ? {'v': e['v'], 'at': e['at']}
          : (e['prev'] as Map?)?.cast<String, dynamic>();
    }
    map[key] = {'v': value, 'at': now, 'prev': ?prev}; // newest last
    while (map.length > max) {
      map.remove(map.keys.first);
    }
    return prev;
  }

  /// Adds 'since' (the price at the shopper's last visit) to each offer seen before, and 'revisit' to the answer.
  Map<String, dynamic> mark(Map<String, dynamic> d, {int? now}) {
    final results = d['results'];
    if ((d['action'] ?? 'search') != 'search' || results is! List || results.isEmpty) return d;
    final at = now ?? DateTime.now().millisecondsSinceEpoch ~/ 1000;
    var again = false;
    final out = <dynamic>[];
    for (final r in results) {
      if (r is! Map) {
        out.add(r);
        continue;
      }
      final p = r.cast<String, dynamic>();
      final price = asNum(p['price']) ?? 0;
      final url = p['url']?.toString() ?? '';
      if (url.isEmpty || p['checked_at'] == null || price <= 0) {
        out.add(p);
        continue;
      }
      final opt = (p['option'] ?? '').toString();
      final prev = remember(_seen, opt.isEmpty ? url : '$url#$opt', price, at, seenMax);
      if (prev != null) again = true;
      out.add(prev == null ? p : {...p, 'since': {'price': prev['v'], 'at': prev['at']}});
    }
    final k = askKey((d['request'] ?? d['query'] ?? '').toString());
    if (k.isNotEmpty && remember(_asked, k, 1, at, askedMax) != null) again = true;
    SharedPreferences.getInstance().then((prefs) {
      prefs.setString(_seenKey, jsonEncode(_seen));
      prefs.setString(_askedKey, jsonEncode(_asked));
    }).catchError((_) {});
    return {...d, 'results': out, if (again) 'revisit': true};
  }

  /// "نزل 500 ج من آخر زيارة ليك" under an offer seen at an earlier visit, or null.
  static String? line(Map<String, dynamic> p) {
    final s = p['since'];
    if (s is! Map) return null;
    final was = asNum(s['price']), now = asNum(p['price']);
    if (was == null || now == null || was <= 0) return null;
    final diff = (now - was).round(), when = ago(asNum(s['at']));
    if (diff.abs() < 1) return 'نفس سعره في آخر زيارة ليك ($when)';
    return diff < 0
        ? 'نزل ${money(-diff)} من آخر زيارة ليك (كان ${money(was)}، $when)'
        : 'زاد ${money(diff)} من آخر زيارة ليك (كان ${money(was)}، $when)';
  }

  /// The cheapest offer of what was asked for, as its index in the results, or -1.
  static int cheapestExact(List<Map<String, dynamic>> all) {
    var best = -1;
    for (var i = 0; i < all.length; i++) {
      final p = asNum(all[i]['price']) ?? 0;
      if (all[i]['alternative'] == true || p <= 0) continue;
      if (best < 0 || p < (asNum(all[best]['price']) ?? 0)) best = i;
    }
    return best;
  }

  /// The back-again box's text: "دوّرت على ده قبل كده..." with how the cheapest offer's price moved since.
  static String boxText(Map<String, dynamic> p) {
    final s = p['since'];
    var change = '';
    if (s is Map) {
      final diff = ((asNum(p['price']) ?? 0) - (asNum(s['price']) ?? 0)).round();
      change = diff.abs() < 1
          ? ' سعره زي آخر زيارة ليك.'
          : diff < 0
              ? ' نزل ${money(-diff)} من آخر زيارة ليك.'
              : ' زاد ${money(diff)} من آخر زيارة ليك.';
    }
    return 'دوّرت على ده قبل كده.$change بدل ما ترجع تشيّك كل شوية، تابع أرخص عرض وهنبلّغك أول ما سعره ينزل.';
  }
}
