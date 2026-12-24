// Products side by side (the site's /compare): cheapest checked price and store, price range, stores, whether
// today's price is low or high for the product, and the specs its stores write.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../compare.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/common.dart';
import '../widgets/price.dart';
import 'prices.dart' show ProductScreen;

class CompareScreen extends StatefulWidget {
  const CompareScreen(this.slugs, {super.key});
  final List<String> slugs;

  @override
  State<CompareScreen> createState() => _CompareScreenState();
}

class _CompareScreenState extends State<CompareScreen> {
  Map<String, dynamic>? _d;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final d = await Api.instance.compare(widget.slugs);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    return Scaffold(
      appBar: AppBar(title: const Text('قارن المنتجات'), actions: const [ThemeButton()]),
      body: d == null ? LoadState(error: _error, onRetry: _load) : _body(d),
    );
  }

  Widget _body(Map<String, dynamic> d) {
    final cs = Theme.of(context).colorScheme;
    final items = (d['items'] as List? ?? []).whereType<Map>().map((m) => Map<String, dynamic>.from(m)).toList();
    final labels = Map<String, dynamic>.from(d['labels'] as Map? ?? {});
    if (items.length < 2) {
      return const Center(
          child: Padding(
              padding: EdgeInsets.all(24),
              child: Text('اختار منتجين أو أكتر: افتح أي منتج ودوس "قارن".', textAlign: TextAlign.center)));
    }
    String spec(Map<String, dynamic> i, String k) => (i['specs'] as Map?)?[k]?.toString() ?? '—';
    final keys = labels.keys.where((k) => items.any((i) => (i['specs'] as Map?)?.containsKey(k) ?? false)).toList();
    final rows = <(String, Widget Function(Map<String, dynamic>))>[
      ('أرخص سعر', (i) => PriceText(asNum(i['price']),
          style: TextStyle(fontWeight: FontWeight.w800, fontSize: 16, color: i['cheapest'] == true ? Brand.of(context).ok : cs.primary))),
      ('في', (i) => Text(i['store_name']?.toString() ?? '')),
      ('أغلى سعر', (i) => Text(money(asNum(i['high'])))),
      ('المتاجر', (i) => Text(countAr(asNum(i['stores']) ?? 0, 'متجر'))),
      ('السعر النهارده', (i) => Text((i['market'] as Map?)?['text']?.toString() ?? 'لسه بنجمع تاريخ السعر',
          style: const TextStyle(fontSize: 12.5, height: 1.4))),
      ('البراند', (i) => Text((i['brand']?.toString() ?? '').isEmpty ? '—' : i['brand'].toString())),
      for (final k in keys) (labels[k].toString(), (i) => Text(spec(i, k))),
    ];
    const w = 150.0;
    return ListView(padding: const EdgeInsets.all(12), children: [
      SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
            const SizedBox(width: 96),
            for (final i in items)
              SizedBox(
                width: w,
                child: InkWell(
                  onTap: () => Navigator.of(context).push(MaterialPageRoute(
                      builder: (_) => ProductScreen(i['slug'].toString(), i['name']?.toString() ?? ''))),
                  child: Padding(
                    padding: const EdgeInsets.all(6),
                    child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      ClipRRect(
                          borderRadius: BorderRadius.circular(10),
                          child: Container(color: Colors.white, child: StoreImage(i['image']?.toString(), size: 90))),
                      const SizedBox(height: 6),
                      Text(i['name']?.toString() ?? '',
                          maxLines: 3, overflow: TextOverflow.ellipsis, style: const TextStyle(fontWeight: FontWeight.w700)),
                    ]),
                  ),
                ),
              ),
          ]),
          for (final r in rows) ...[
            Divider(height: 1, color: cs.outlineVariant),
            Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
              SizedBox(width: 96, child: Padding(padding: const EdgeInsets.all(6), child: Text(r.$1, style: TextStyle(color: cs.onSurfaceVariant)))),
              for (final i in items) SizedBox(width: w, child: Padding(padding: const EdgeInsets.all(6), child: r.$2(i))),
            ]),
          ],
        ]),
      ),
      const SizedBox(height: 12),
      Text('كل سعر هنا اتأكدنا منه في صفحة المتجر في آخر ساعات، والمواصفات من اسم المنتج في المتجر.',
          style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant, height: 1.5)),
      const SizedBox(height: 8),
      OutlinedButton(
        onPressed: () async {
          for (final s in [...CompareList.instance.value]) {
            await CompareList.instance.toggle(s);
          }
          if (mounted) Navigator.of(context).pop();
        },
        child: const Text('فضّي المقارنة'),
      ),
    ]);
  }
}
