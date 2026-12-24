// The shopper's list in the app (the site's /list): each product at its cheapest checked store, the total, and the
// stores that sell everything on it. The list is on the phone (shoplist.dart); prices from GET /api/list.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../shoplist.dart';
import '../theme.dart';
import '../widgets/common.dart';
import '../widgets/price.dart';
import 'prices.dart';

List<Map<String, dynamic>> _maps(dynamic v) =>
    (v as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();

class ShopListScreen extends StatefulWidget {
  const ShopListScreen({super.key});

  @override
  State<ShopListScreen> createState() => _ShopListScreenState();
}

class _ShopListScreenState extends State<ShopListScreen> {
  Map<String, dynamic>? _d;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    if (ShopList.instance.value.isEmpty) {
      setState(() => _d = const {'items': [], 'missing': []});
      return;
    }
    try {
      final d = await Api.instance.shopList(ShopList.instance.value);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  Future<void> _remove(String slug) async {
    await ShopList.instance.toggle(slug);
    _load();
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    final cs = Theme.of(context).colorScheme;
    final items = _maps(d?['items']);
    final missing = _maps(d?['missing']);
    final needed = asNum(d?['stores_needed'])?.toInt() ?? 0;
    return Scaffold(
      appBar: AppBar(title: const Text('قايمة مشترياتك'), actions: const [ThemeButton()]),
      body: d == null
          ? LoadState(error: _error, onRetry: _load)
          : RefreshIndicator(
              onRefresh: _load,
              child: ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
                if (items.isEmpty && missing.isEmpty)
                  const LoadState(empty: 'قايمتك فاضية. افتح أي منتج من الأسعار ودوس "ضيف لقايمة مشترياتك".'),
                for (final i in items)
                  Card(
                    child: ListTile(
                      leading: ClipRRect(
                          borderRadius: BorderRadius.circular(8),
                          child: Container(color: Colors.white, child: StoreImage(i['image']?.toString(), size: 52))),
                      title: Text(i['name']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
                      subtitle: Text('${money(asNum((i['best'] as Map)['price']))} في ${(i['best'] as Map)['store_name']}'),
                      onTap: () => openProduct(context, i['slug'].toString(), i['name']?.toString() ?? ''),
                      trailing: IconButton(
                          tooltip: 'شيله من القايمة',
                          icon: const Icon(Icons.close_rounded),
                          onPressed: () => _remove(i['slug'].toString())),
                    ),
                  ),
                for (final m in missing)
                  Card(
                    child: ListTile(
                      title: Text((m['name'] ?? '').toString().isEmpty ? m['slug'].toString() : m['name'].toString()),
                      subtitle: const Text('مفيش سعر متأكد منه دلوقتي'),
                      trailing: IconButton(
                          tooltip: 'شيله من القايمة',
                          icon: const Icon(Icons.close_rounded),
                          onPressed: () => _remove(m['slug'].toString())),
                    ),
                  ),
                if (items.isNotEmpty) ...[
                  const SizedBox(height: 8),
                  Container(
                    padding: const EdgeInsets.all(14),
                    decoration: BoxDecoration(color: Brand.of(context).soft, borderRadius: BorderRadius.circular(14)),
                    child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      Text('الإجمالي بأرخص سعر لكل منتج', style: TextStyle(color: Brand.of(context).ink)),
                      PriceText(asNum(d['total']),
                          style: TextStyle(fontWeight: FontWeight.w800, fontSize: 20, color: Brand.of(context).ink)),
                      Text(needed == 1 ? 'من متجر واحد' : needed == 2 ? 'من متجرين' : 'من $needed متاجر',
                          style: TextStyle(color: cs.onSurfaceVariant)),
                      for (final s in _maps(d['one_store'])) Text('كله من ${s['store_name']}: ${money(asNum(s['total']))}'),
                    ]),
                  ),
                ],
                const SizedBox(height: 10),
                Text('كل سعر هنا اتأكدنا منه في صفحة المتجر في آخر ساعات، والأسعار بتتغير. القايمة محفوظة على موبايلك بس.',
                    style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant, height: 1.5)),
              ]),
            ),
    );
  }
}
