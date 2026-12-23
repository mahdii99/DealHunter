// The shopper's compare list ("قارن"), kept on the phone like the site keeps it in the browser (localStorage
// dh-cmp): at most 4 product page slugs, shown side by side by GET /api/compare.
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

class CompareList extends ValueNotifier<List<String>> {
  CompareList._() : super(const []);
  static final instance = CompareList._();
  static const _key = 'compare_list';
  static const max = 4;

  Future<void> load() async {
    try {
      value = (await SharedPreferences.getInstance()).getStringList(_key) ?? const [];
    } catch (_) {
      value = const [];
    }
  }

  bool has(String slug) => value.contains(slug);

  Future<void> toggle(String slug) async {
    final on = !has(slug);
    final next = [...value.where((s) => s != slug), if (on) slug];
    value = next.length > max ? next.sublist(next.length - max) : next;
    try {
      await (await SharedPreferences.getInstance()).setStringList(_key, value);
    } catch (_) {}
  }
}
