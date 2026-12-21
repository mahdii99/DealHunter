// Products the shopper saved from the results ("احفظ"), kept on the phone like the site keeps them in the browser
// (localStorage dh-saved): no account needed, the newest first, at most 30.
import 'dart:convert';

import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

class Saved extends ValueNotifier<List<Map<String, dynamic>>> {
  Saved._() : super(const []);
  static final instance = Saved._();
  static const _key = 'saved_products';
  static const max = 30;

  Future<void> load() async {
    try {
      final raw = (await SharedPreferences.getInstance()).getString(_key);
      final list = raw == null ? const [] : jsonDecode(raw) as List;
      value = list.whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();
    } catch (_) {
      value = const [];
    }
  }

  bool has(String? url) => url != null && value.any((s) => s['url'] == url);

  /// Saves the offer, or takes it out when it's saved already. Returns true when it's saved now.
  Future<bool> toggle(Map<String, dynamic> offer) async {
    final url = offer['url']?.toString();
    if (url == null || url.isEmpty) return false;
    final on = !has(url);
    value = on
        ? [
            {
              'url': url,
              'title': offer['title'] ?? '',
              'price': offer['price'],
              'store': offer['store'] ?? '',
              'image': offer['image'] ?? '',
              'saved_at': DateTime.now().millisecondsSinceEpoch ~/ 1000,
            },
            ...value,
          ].take(max).toList()
        : value.where((s) => s['url'] != url).toList();
    (await SharedPreferences.getInstance()).setString(_key, jsonEncode(value));
    return on;
  }
}
