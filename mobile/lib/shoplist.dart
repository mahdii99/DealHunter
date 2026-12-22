// The shopper's list ("قايمة مشترياتك"), kept on the phone like the site keeps it in the browser (localStorage
// dh-list): product page slugs, at most 40. Priced by GET /api/list: each product at its cheapest checked store.
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

class ShopList extends ValueNotifier<List<String>> {
  ShopList._() : super(const []);
  static final instance = ShopList._();
  static const _key = 'shop_list';
  static const max = 40;

  Future<void> load() async {
    try {
      value = (await SharedPreferences.getInstance()).getStringList(_key) ?? const [];
    } catch (_) {
      value = const [];
    }
  }

  bool has(String slug) => value.contains(slug);

  /// Adds the product, or takes it out when it's there already. Returns true when it's on the list now.
  Future<bool> toggle(String slug) async {
    final on = !has(slug);
    final next = [...value.where((s) => s != slug), if (on) slug];
    value = next.length > max ? next.sublist(next.length - max) : next;
    try {
      await (await SharedPreferences.getInstance()).setStringList(_key, value);
    } catch (_) {}
    return on;
  }
}
