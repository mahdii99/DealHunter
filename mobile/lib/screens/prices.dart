// The site's price pages in the app: the price index (/prices: each section's prices today and where they're going,
// by brand and size), every product's checked prices in each store with its price history (/p/<slug>), and the
// buying guides (/guides). Same data as the site (GET /api/prices, /api/products/<slug>, /api/guides/<slug>):
// only prices read on the store page itself.
import 'package:material_ui/material_ui.dart';

import '../api.dart';
import '../format.dart';
import '../theme.dart';
import '../widgets/alerts_bell.dart';
import '../widgets/common.dart';
import '../widgets/offer_card.dart';
import '../widgets/price.dart';
import '../widgets/price_chart.dart';
import '../widgets/sponsored.dart';
import '../shoplist.dart';
import '../compare.dart';
import 'compare.dart';
import 'shoplist.dart';
import 'stores.dart';

/// A product name to search in the chat tab ("دوّر عليه في كل المتاجر"): main.dart switches tabs, the chat sends it.
final ValueNotifier<String?> openSearchWith = ValueNotifier<String?>(null);

const _icons = <String, IconData>{
  'phones': Icons.smartphone_rounded,
  'tvs': Icons.tv_rounded,
  'washers': Icons.local_laundry_service_outlined,
  'fridges': Icons.kitchen_outlined,
  'laptops': Icons.laptop_mac_rounded,
  'acs': Icons.ac_unit_rounded,
  'tablets': Icons.tablet_mac_rounded,
  'headphones': Icons.headphones_rounded,
  'smartwatches': Icons.watch_outlined,
  'airfryers': Icons.outdoor_grill_outlined,
  'cookers': Icons.local_fire_department_outlined,
  'microwaves': Icons.microwave_outlined,
};

List<Map<String, dynamic>> _maps(dynamic v) =>
    (v as List? ?? []).whereType<Map>().map((m) => m.cast<String, dynamic>()).toList();

class PricesScreen extends StatefulWidget {
  const PricesScreen({super.key});

  @override
  State<PricesScreen> createState() => _PricesScreenState();
}

class _PricesScreenState extends State<PricesScreen> {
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
      final d = await Api.instance.prices();
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    return Scaffold(
      appBar: AppBar(title: const Text('الأسعار', style: TextStyle(fontWeight: FontWeight.w800)), actions: const [ThemeButton(), AlertsBell()]),
      body: d == null ? LoadState(error: _error, onRetry: _load) : RefreshIndicator(onRefresh: _load, child: _body(d)),
    );
  }

  Widget _body(Map<String, dynamic> d) {
    final cs = Theme.of(context).colorScheme;
    final sections = _maps(d['sections']);
    final guides = _maps(d['guides']);
    if (sections.isEmpty) {
      return ListView(children: const [
        SizedBox(height: 120),
        LoadState(empty: 'لسه بنجمع الأسعار من صفحات المتاجر. ارجع كمان شوية.'),
      ]);
    }
    return ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
      const SponsoredBox('prices', padding: EdgeInsets.only(bottom: 10)),
      Text('أسعار السوق النهارده', style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800)),
      const SizedBox(height: 4),
      Text('كل سعر هنا قريناه من صفحة المنتج في المتجر نفسه، ومتوسط كل قسم واتجاهه من تاريخ الأسعار.',
          style: TextStyle(color: cs.onSurfaceVariant, height: 1.5, fontSize: 13.5)),
      const SizedBox(height: 16),
      for (final s in sections) ...[_SectionCard(s), const SizedBox(height: 10)],
      Card(
        child: ListTile(
          contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 4),
          leading: CircleAvatar(
              backgroundColor: Brand.of(context).soft, child: Icon(Icons.storefront_rounded, color: Brand.of(context).ink, size: 20)),
          title: const Text('المتاجر وأسعارها', style: TextStyle(fontWeight: FontWeight.w600)),
          subtitle: const Text('عروض كل متجر النهارده، وكان الأرخص في كام منتج'),
          trailing: const Icon(Icons.chevron_left_rounded),
          onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => const StoresScreen())),
        ),
      ),
      Card(
        child: ListTile(
          contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 4),
          leading: CircleAvatar(
              backgroundColor: Brand.of(context).soft, child: Icon(Icons.checklist_rounded, color: Brand.of(context).ink, size: 20)),
          title: const Text('قايمة مشترياتك', style: TextStyle(fontWeight: FontWeight.w600)),
          subtitle: const Text('كذا منتج بأرخص سعر لكل واحد، والإجمالي'),
          trailing: const Icon(Icons.chevron_left_rounded),
          onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => const ShopListScreen())),
        ),
      ),
      if (guides.isNotEmpty) ...[
        const SizedBox(height: 14),
        Text('أدلة الشراء', style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 2),
        Text('إيه اللي يفرق فعلًا قبل ما تدفع، مع أسعار اتأكدنا منها.',
            style: TextStyle(color: cs.onSurfaceVariant, fontSize: 13)),
        const SizedBox(height: 8),
        for (final g in guides)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Card(
              child: ListTile(
                contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 4),
                leading: CircleAvatar(
                    backgroundColor: Brand.of(context).soft,
                    child: Icon(Icons.menu_book_rounded, color: Brand.of(context).ink, size: 20)),
                title: Text(g['title']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w600)),
                subtitle: Text('${countAr(asNum(g['count']) ?? 0, 'منتج')}، من ${money(asNum(g['from']))}'),
                trailing: const Icon(Icons.chevron_left_rounded),
                onTap: () => Navigator.of(context)
                    .push(MaterialPageRoute<void>(builder: (_) => GuideScreen(g['slug'].toString(), g['title'].toString()))),
              ),
            ),
          ),
      ],
      const SponsoredBox('prices', spot: 'bottom', padding: EdgeInsets.only(top: 12)),
    ]);
  }
}

/// Where a group's prices are going ("اشتري ولا استنى"), with its own icon: never colour alone.
class _Advice extends StatelessWidget {
  const _Advice(this.a, {this.compact = false});
  final Map<String, dynamic> a;
  final bool compact;

  @override
  Widget build(BuildContext context) {
    final kind = a['kind'];
    final b = Brand.of(context);
    final (IconData icon, String label, Color fg, Color bg) = switch (kind) {
      'buy' => (Icons.shopping_cart_checkout_rounded, 'وقت كويس تشتري', b.ink, b.soft),
      'wait' => (Icons.trending_down_rounded, 'الأسعار نازلة', b.deal, b.dealSoft),
      _ => (Icons.trending_flat_rounded, 'الأسعار ثابتة', Theme.of(context).colorScheme.onSurfaceVariant,
          Theme.of(context).colorScheme.surfaceContainerHighest),
    };
    if (compact) {
      return Container(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
        decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(20)),
        child: Row(mainAxisSize: MainAxisSize.min, children: [
          Icon(icon, size: 14, color: fg),
          const SizedBox(width: 4),
          Text(label, style: TextStyle(fontSize: 11.5, color: fg, fontWeight: FontWeight.w600)),
        ]),
      );
    }
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(14)),
      child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Icon(icon, color: fg, size: 20),
        const SizedBox(width: 10),
        Expanded(child: Text(a['text']?.toString() ?? '', style: TextStyle(color: fg, height: 1.5, fontWeight: FontWeight.w500))),
      ]),
    );
  }
}

class _SectionCard extends StatelessWidget {
  const _SectionCard(this.s);
  final Map<String, dynamic> s;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final advice = s['advice'];
    return Card(
      child: InkWell(
        onTap: () => openGroup(context, s['path'].toString(), s['label'].toString()),
        child: Padding(
          padding: const EdgeInsets.all(14),
          child: Row(children: [
            Container(
              width: 48,
              height: 48,
              decoration: BoxDecoration(color: Brand.of(context).soft, borderRadius: BorderRadius.circular(14)),
              child: Icon(_icons[s['section']] ?? Icons.category_outlined, color: Brand.of(context).ink),
            ),
            const SizedBox(width: 12),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(s['label']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w700, fontSize: 16)),
                const SizedBox(height: 2),
                Text('${countAr(asNum(s['count']) ?? 0, 'منتج')}، من ${money(asNum(s['low']))}',
                    style: TextStyle(color: cs.onSurfaceVariant, fontSize: 13)),
                Text('متوسط السعر ${money(asNum(s['avg']))}', style: TextStyle(color: cs.onSurfaceVariant, fontSize: 13)),
                if (advice is Map) ...[const SizedBox(height: 6), _Advice(advice.cast<String, dynamic>(), compact: true)],
              ]),
            ),
            const Icon(Icons.chevron_left_rounded),
          ]),
        ),
      ),
    );
  }
}

void openGroup(BuildContext context, String path, String label) =>
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => PriceGroupScreen(path, label)));

void openProduct(BuildContext context, String slug, String name) =>
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => ProductScreen(slug, name)));

/// One section of the index, or one brand or size in it: the summary, the advice and the products cheapest first.
class PriceGroupScreen extends StatefulWidget {
  const PriceGroupScreen(this.path, this.label, {super.key});
  final String path, label;

  @override
  State<PriceGroupScreen> createState() => _PriceGroupScreenState();
}

class _PriceGroupScreenState extends State<PriceGroupScreen> {
  Map<String, dynamic>? _d;
  String? _error;
  late String _path = widget.path;
  RangeValues? _range; // the price band the shopper picked (null: every price)
  final Map<String, String> _specs = {}; // the spec filters picked: filter key -> option

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final d = await Api.instance.priceGroup(_path);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  void _go(String path) {
    if (path == _path) return;
    setState(() {
      _path = path;
      _d = null;
      _range = null;
      _specs.clear();
    });
    _load();
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    return Scaffold(
      appBar: AppBar(title: Text('أسعار ${d?['label'] ?? widget.label}'), actions: const [ThemeButton()]),
      body: d == null ? LoadState(error: _error, onRetry: _load) : RefreshIndicator(onRefresh: _load, child: _body(d)),
    );
  }

  Widget _body(Map<String, dynamic> d) {
    final cs = Theme.of(context).colorScheme;
    final all = _maps(d['items']);
    final lo = (asNum(d['low']) ?? 0).floorToDouble(), hi = (asNum(d['high']) ?? 0).ceilToDouble();
    // a refresh can move the section's lowest and highest price: the picked band stays inside them
    final range = RangeValues((_range?.start ?? lo).clamp(lo, hi).toDouble(), (_range?.end ?? hi).clamp(lo, hi).toDouble());
    final filters = _maps(d['filters']);
    // a refresh can drop an option: only the picks still offered count
    final picked = {
      for (final f in filters)
        if (_maps(f['options']).any((o) => o['v'] == _specs[f['key']])) f['key'].toString(): _specs[f['key']]!
    };
    final items = all.where((i) {
      final price = asNum(i['price']) ?? 0;
      final tags = (i['tags'] as List?) ?? const [];
      return (_range == null || (price >= range.start && price <= range.end)) && picked.values.every(tags.contains);
    }).toList();
    final ch = (d['children'] as Map?)?.cast<String, dynamic>() ?? {};
    final section = d['section']?.toString() ?? '';
    final brands = _maps(ch['brand']), sizes = _maps(ch['size']);
    Widget chips(String title, List<Map<String, dynamic>> list) => list.isEmpty
        ? const SizedBox.shrink()
        : Padding(
            padding: const EdgeInsets.only(top: 12),
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(title, style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant, fontWeight: FontWeight.w600)),
              const SizedBox(height: 6),
              SizedBox(
                height: 40,
                child: ListView(scrollDirection: Axis.horizontal, children: [
                  Padding(
                    padding: const EdgeInsetsDirectional.only(end: 6),
                    child: ChoiceChip(label: const Text('الكل'), selected: _path == section, onSelected: (_) => _go(section)),
                  ),
                  for (final g in list)
                    Padding(
                      padding: const EdgeInsetsDirectional.only(end: 6),
                      child: ChoiceChip(
                        label: Text('${(g['label'] ?? '').toString().replaceFirst('${d['section_label'] ?? ''} ', '')} (${arNum(asNum(g['count']) ?? 0)})'),
                        selected: _path == g['path'],
                        onSelected: (_) => _go(g['path'].toString()),
                      ),
                    ),
                ]),
              ),
            ]),
          );
    return ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
      const SponsoredBox('prices', padding: EdgeInsets.only(bottom: 10)),
      Row(children: [
        _Tile('أقل سعر', money(asNum(d['low']))),
        const SizedBox(width: 8),
        _Tile('متوسط السعر', money(asNum(d['avg']))),
        const SizedBox(width: 8),
        _Tile('أعلى سعر', money(asNum(d['high']))),
      ]),
      const SizedBox(height: 6),
      Text('${countAr(asNum(d['count']) ?? 0, 'منتج')} في ${countAr(asNum(d['stores']) ?? 0, 'متجر')}، كل الأسعار من صفحة المتجر',
          style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
      if (d['advice'] is Map) ...[const SizedBox(height: 12), _Advice((d['advice'] as Map).cast<String, dynamic>())],
      chips('البراند', brands),
      chips('المقاس', sizes),
      if (all.length > 2 && hi > lo) ...[
        const SizedBox(height: 12),
        Text('السعر من ${money(range.start)} لـ ${money(range.end)}',
            style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant, fontWeight: FontWeight.w600)),
        RangeSlider(
          values: range,
          min: lo,
          max: hi,
          divisions: 40,
          labels: RangeLabels(money(range.start), money(range.end)),
          onChanged: (v) => setState(() => _range = v),
        ),
      ],
      if (filters.isNotEmpty) ...[
        const SizedBox(height: 8),
        Text('المواصفات', style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant, fontWeight: FontWeight.w600)),
        const SizedBox(height: 6),
        Wrap(spacing: 8, runSpacing: 8, children: [
          for (final f in filters)
            DropdownMenu<String>(
              key: ValueKey('$_path/${f['key']}'),
              width: 168,
              label: Text(f['label']?.toString() ?? ''),
              initialSelection: picked[f['key']] ?? '',
              requestFocusOnTap: false,
              textStyle: const TextStyle(fontSize: 13.5),
              dropdownMenuEntries: [
                const DropdownMenuEntry(value: '', label: 'الكل'),
                for (final o in _maps(f['options']))
                  DropdownMenuEntry(value: o['v'].toString(), label: '${o['label']} (${arNum(asNum(o['n']) ?? 0)})'),
              ],
              onSelected: (v) => setState(() =>
                  (v ?? '').isEmpty ? _specs.remove(f['key']) : _specs[f['key'].toString()] = v!),
            ),
        ]),
        if (picked.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 6),
            child: Text('الفلتر بيسيب المنتجات اللي المتجر كاتب مواصفتها بس.',
                style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
          ),
      ],
      if (items.isEmpty) const Padding(padding: EdgeInsets.only(top: 12), child: Text('مفيش منتج بالاختيارات دي. جرّب توسّعها شوية.')),
      const SizedBox(height: 14),
      for (final i in items) ...[ProductRow(i), const SizedBox(height: 8)],
      const SponsoredBox('prices', spot: 'bottom', padding: EdgeInsets.only(top: 12)),
    ]);
  }
}

class _Tile extends StatelessWidget {
  const _Tile(this.label, this.value);
  final String label, value;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Expanded(
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
        decoration: BoxDecoration(
            color: cs.surfaceContainer, borderRadius: BorderRadius.circular(14), border: Border.all(color: cs.outlineVariant)),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text(label, style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant)),
          const SizedBox(height: 2),
          FittedBox(
              fit: BoxFit.scaleDown,
              alignment: AlignmentDirectional.centerStart,
              child: Text(value, style: const TextStyle(fontWeight: FontWeight.w800, fontSize: 16))),
        ]),
      ),
    );
  }
}

/// A product of the index: its cheapest checked price, the store, how many stores, and where its price went.
class ProductRow extends StatelessWidget {
  const ProductRow(this.i, {super.key});
  final Map<String, dynamic> i;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final change = asNum(i['change']);
    final stores = asNum(i['stores'])?.toInt() ?? 1;
    return Card(
      child: InkWell(
        onTap: () => openProduct(context, i['slug'].toString(), i['name'].toString()),
        child: Padding(
          padding: const EdgeInsets.all(10),
          child: Row(children: [
            ClipRRect(
                borderRadius: BorderRadius.circular(10),
                child: Container(color: Colors.white, child: StoreImage(i['image']?.toString(), size: 72))),
            const SizedBox(width: 12),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(i['name']?.toString() ?? '',
                    maxLines: 2, overflow: TextOverflow.ellipsis, style: const TextStyle(fontWeight: FontWeight.w600, height: 1.35)),
                if ((i['line']?.toString() ?? '').isNotEmpty)
                  Text(i['line'].toString(), style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
                const SizedBox(height: 4),
                Row(children: [
                  PriceText(asNum(i['price']), style: TextStyle(fontWeight: FontWeight.w800, fontSize: 16, color: cs.primary)),
                  if (change != null && change.abs() >= .01) ...[
                    const SizedBox(width: 8),
                    Icon(change < 0 ? Icons.arrow_downward_rounded : Icons.arrow_upward_rounded,
                        size: 14, color: change < 0 ? Brand.of(context).ok : Brand.of(context).deal),
                    Text(pct((change * 100).abs()),
                        style: TextStyle(fontSize: 12, color: change < 0 ? Brand.of(context).ok : Brand.of(context).deal)),
                  ],
                ]),
                Text(
                    stores > 1
                        ? 'أرخص سعر في ${i['store_name'] ?? i['store']}، من ${countAr(stores, 'متجر')}'
                        : 'في ${i['store_name'] ?? i['store']}',
                    style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
              ]),
            ),
            const Icon(Icons.chevron_left_rounded),
          ]),
        ),
      ),
    );
  }
}

/// One product's checked price in every store, each with its price history (the site's /p/{slug}).
class ProductScreen extends StatefulWidget {
  const ProductScreen(this.slug, this.name, {super.key});
  final String slug, name;

  @override
  State<ProductScreen> createState() => _ProductScreenState();
}

class _ProductScreenState extends State<ProductScreen> {
  Map<String, dynamic>? _d;
  String _colour = ''; // the colour the shopper picked ('': every colour)
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() => _error = null);
    try {
      final d = await Api.instance.product(widget.slug);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    return Scaffold(
      appBar: AppBar(title: const Text('سعره في المتاجر'), actions: const [ThemeButton()]),
      body: d == null ? LoadState(error: _error, onRetry: _load) : RefreshIndicator(onRefresh: _load, child: _body(d)),
    );
  }

  Widget _body(Map<String, dynamic> d) {
    final cs = Theme.of(context).colorScheme;
    final offers = _maps(d['offers']);
    final colours = _maps(d['colours']);
    // a refresh can drop the picked colour: then every offer shows
    final colour = colours.any((c) => c['key'] == _colour) ? _colour : '';
    final shown = colour.isEmpty ? offers : offers.where((o) => o['colour'] == colour).toList();
    final twin = d['twin'] is Map ? Map<String, dynamic>.from(d['twin'] as Map) : null;
    final used = d['used'] == true;
    final name = d['name']?.toString() ?? widget.name;
    final stores = offers.map((o) => o['store_name']).toSet().length;
    return ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
      const SponsoredBox('product', padding: EdgeInsets.only(bottom: 10)),
      Text('سعر $name في مصر', style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800, height: 1.35)),
      const SizedBox(height: 6),
      Text(
          offers.isEmpty
              ? 'مفيش سعر اتأكدنا منه دلوقتي للمنتج ده. بنراجع الأسعار من صفحات المتاجر كل ساعتين.'
              : 'أرخص سعر اتأكدنا منه: ${money(asNum(offers.first['price']))} في ${offers.first['store_name']}'
                  '${offers.length > 1 ? '، من ${countAr(offers.length, 'عرض')} في ${countAr(stores, 'متجر')}.' : '.'}',
          style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
      if (_maps(d['sizes']).isNotEmpty) ...[
        const SizedBox(height: 12),
        Wrap(spacing: 8, runSpacing: 8, children: [
          for (final z in _maps(d['sizes']))
            ChoiceChip(
              label: Text('${z['label']} · ${money(asNum(z['price']))}'),
              selected: z['slug'] == d['slug'],
              onSelected: (_) {
                if (z['slug'] == d['slug']) return;
                Navigator.of(context).pushReplacement(MaterialPageRoute<void>(
                    builder: (_) => ProductScreen(z['slug'].toString(), z['name']?.toString() ?? '')));
              },
            ),
        ]),
      ],
      if (d['market'] is Map) ...[const SizedBox(height: 12), _MarketBox(Map<String, dynamic>.from(d['market'] as Map))],
      if (used) ...[
        const SizedBox(height: 10),
        Text('مستعمل أو متجدد: اتأكد من حالته وضمانه في صفحة المتجر قبل ما تشتري.',
            style: TextStyle(color: cs.onSurfaceVariant, height: 1.5)),
      ],
      if (twin != null)
        Align(
          alignment: AlignmentDirectional.centerStart,
          child: TextButton(
            onPressed: () => openProduct(context, twin['slug'].toString(), name),
            child: Text('${used ? 'الجديد' : 'المستعمل منه'} من ${money(asNum(twin['price']))}'),
          ),
        ),
      if (colours.isNotEmpty) ...[
        const SizedBox(height: 12),
        Wrap(spacing: 8, runSpacing: 8, children: [
          ChoiceChip(
              label: const Text('كل الألوان'), selected: colour.isEmpty, onSelected: (_) => setState(() => _colour = '')),
          for (final c in colours)
            ChoiceChip(
              label: Text('${c['label']} · ${money(asNum(c['price']))}'),
              selected: colour == c['key'],
              onSelected: (_) => setState(() => _colour = c['key'].toString()),
            ),
        ]),
      ],
      const SizedBox(height: 14),
      for (final o in shown) ...[
        _OfferBox(o, key: ValueKey(o['url']), best: identical(o, offers.first) && offers.length > 1),
        const SizedBox(height: 10),
      ],
      if (offers.isNotEmpty)
        Text('فتحنا صفحة كل عرض في المتجر وقرينا السعر منها. الأسعار بتتغير، فبص على السعر في صفحة المتجر قبل ما تطلب.',
            style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant, height: 1.5)),
      if (_maps(d['specs']).length > 1) ...[
        const SizedBox(height: 16),
        Text('المواصفات', style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800)),
        const SizedBox(height: 6),
        Card(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
            child: Column(children: [
              for (final s in _maps(d['specs']))
                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 7),
                  child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    SizedBox(
                        width: 120, child: Text(s['label']?.toString() ?? '', style: TextStyle(color: cs.onSurfaceVariant))),
                    Expanded(child: Text(s['value']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w600))),
                  ]),
                ),
            ]),
          ),
        ),
        const SizedBox(height: 4),
        Text('زي ما المتاجر كاتباها. بص عليها في صفحة المتجر قبل ما تطلب.',
            style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
      ],
      if (_maps(d['cheaper']).isNotEmpty) ...[
        const SizedBox(height: 16),
        Text('بدايل أرخص', style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800)),
        for (final i in _maps(d['cheaper']))
          Card(
            child: ListTile(
              title: Text(i['name']?.toString() ?? '', maxLines: 2, overflow: TextOverflow.ellipsis),
              subtitle: Text('في ${i['store_name'] ?? ''}'),
              trailing: Row(mainAxisSize: MainAxisSize.min, children: [
                PriceText(asNum(i['price']), style: TextStyle(fontWeight: FontWeight.w800, color: cs.primary)),
                IconButton(
                  tooltip: 'قارنه بالمنتج ده',
                  icon: const Icon(Icons.compare_arrows_rounded),
                  onPressed: () => Navigator.of(context).push(MaterialPageRoute(
                      builder: (_) => CompareScreen([widget.slug, i['slug'].toString()]))),
                ),
              ]),
              onTap: () => Navigator.of(context).push(MaterialPageRoute(
                  builder: (_) => ProductScreen(i['slug'].toString(), i['name']?.toString() ?? ''))),
            ),
          ),
      ],
      for (final g in _maps(d['index'])) ...[
        const SizedBox(height: 8),
        Card(
          child: ListTile(
            leading: const Icon(Icons.insights_rounded),
            title: Text('قارن بأسعار ${g['label']}'),
            subtitle: Text('${countAr(asNum(g['count']) ?? 0, 'منتج')}، المتوسط ${money(asNum(g['avg']))}'),
            trailing: const Icon(Icons.chevron_left_rounded),
            onTap: () => openGroup(context, g['path'].toString(), g['label'].toString()),
          ),
        ),
      ],
      if (offers.isNotEmpty) ...[
        const SizedBox(height: 10),
        ValueListenableBuilder<List<String>>(
          valueListenable: ShopList.instance,
          builder: (context, list, _) {
            final on = list.contains(widget.slug);
            return OutlinedButton.icon(
              onPressed: () => ShopList.instance.toggle(widget.slug),
              icon: Icon(on ? Icons.playlist_add_check_rounded : Icons.playlist_add_rounded),
              label: Text(on ? 'في قايمة مشترياتك' : 'ضيف لقايمة مشترياتك'),
              style: OutlinedButton.styleFrom(minimumSize: const Size.fromHeight(46)),
            );
          },
        ),
        const SizedBox(height: 8),
        ValueListenableBuilder<List<String>>(
          valueListenable: CompareList.instance,
          builder: (context, list, _) {
            final on = list.contains(widget.slug);
            return Row(children: [
              Expanded(
                child: OutlinedButton.icon(
                  onPressed: () => CompareList.instance.toggle(widget.slug),
                  icon: Icon(on ? Icons.check_rounded : Icons.compare_arrows_rounded),
                  label: Text(on ? 'في المقارنة (${list.length})' : 'قارن'),
                  style: OutlinedButton.styleFrom(minimumSize: const Size.fromHeight(46)),
                ),
              ),
              if (list.length >= 2) ...[
                const SizedBox(width: 8),
                FilledButton.tonal(
                  onPressed: () => Navigator.of(context)
                      .push(MaterialPageRoute(builder: (_) => CompareScreen(List<String>.from(list)))),
                  style: FilledButton.styleFrom(minimumSize: const Size(0, 46)),
                  child: const Text('شوف المقارنة'),
                ),
              ],
            ]);
          },
        ),
      ],
      const SizedBox(height: 16),
      FilledButton.icon(
        onPressed: () {
          openSearchWith.value = name;
          Navigator.of(context).popUntil((r) => r.isFirst);
        },
        icon: const Icon(Icons.travel_explore_rounded),
        label: const Text('دوّر عليه في كل المتاجر دلوقتي'),
        style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(50)),
      ),
      const SponsoredBox('product', spot: 'bottom', padding: EdgeInsets.only(top: 12)),
    ]);
  }
}

/// Today's cheapest price against this product's usual one (low / usual / high), like Google Shopping's price insights.
class _MarketBox extends StatelessWidget {
  const _MarketBox(this.m);
  final Map<String, dynamic> m;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final kind = m['kind']?.toString() ?? 'usual';
    final good = kind == 'lowest' || kind == 'low';
    final color = good ? Brand.of(context).ok : (kind == 'high' ? Colors.orange : cs.outline);
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(borderRadius: BorderRadius.circular(14), border: Border.all(color: color, width: 1.4)),
      child: Row(children: [
        Icon(good ? Icons.trending_down_rounded : (kind == 'high' ? Icons.trending_up_rounded : Icons.trending_flat_rounded),
            color: color),
        const SizedBox(width: 10),
        Expanded(child: Text(m['text']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w700, height: 1.45))),
      ]),
    );
  }
}

class _OfferBox extends StatefulWidget {
  const _OfferBox(this.o, {super.key, this.best = false});
  final Map<String, dynamic> o;
  final bool best;

  @override
  State<_OfferBox> createState() => _OfferBoxState();
}

class _OfferBoxState extends State<_OfferBox> {
  bool _chart = false;

  @override
  Widget build(BuildContext context) {
    final o = widget.o;
    final cs = Theme.of(context).colorScheme;
    final price = asNum(o['price']), old = asNum(o['old_price']);
    final url = o['url']?.toString() ?? '';
    final hist = _maps(o['history']);
    return Card(
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(16),
        side: BorderSide(color: widget.best ? cs.primary : cs.outlineVariant, width: widget.best ? 1.6 : 1),
      ),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
            ClipRRect(
                borderRadius: BorderRadius.circular(10),
                child: Container(color: Colors.white, child: StoreImage(o['image']?.toString(), size: 76))),
            const SizedBox(width: 12),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Row(children: [
                  Flexible(child: Text(o['store_name']?.toString() ?? '', style: const TextStyle(fontWeight: FontWeight.w700))),
                  if (widget.best) ...[const SizedBox(width: 6), const Badge2('أرخص سعر', kind: BadgeKind.ok)],
                ]),
                Text(o['title']?.toString() ?? '',
                    maxLines: 2, overflow: TextOverflow.ellipsis, style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant)),
                const SizedBox(height: 4),
                Wrap(crossAxisAlignment: WrapCrossAlignment.end, spacing: 8, children: [
                  PriceText(price, style: TextStyle(fontSize: 18, fontWeight: FontWeight.w800, color: cs.primary)),
                  if (old != null && price != null && old > price)
                    Text(money(old),
                        style: TextStyle(decoration: TextDecoration.lineThrough, color: cs.onSurfaceVariant, fontSize: 13)),
                ]),
                Row(children: [
                  Icon(Icons.check_circle_outline_rounded, size: 14, color: Brand.of(context).ok),
                  const SizedBox(width: 4),
                  Flexible(
                    child: Text('السعر ده ظهر في صفحة المتجر ${ago(asNum(o['checked_at']))}',
                        style: TextStyle(fontSize: 12, color: Brand.of(context).ok)),
                  ),
                ]),
              ]),
            ),
          ]),
          if ((o['delivery']?.toString() ?? '').isNotEmpty) ...[
            const SizedBox(height: 6),
            Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Icon(Icons.local_shipping_outlined, size: 16, color: Theme.of(context).colorScheme.onSurfaceVariant),
              const SizedBox(width: 6),
              Expanded(
                child: Text(o['delivery'].toString(),
                    style: TextStyle(fontSize: 12.5, height: 1.45, color: Theme.of(context).colorScheme.onSurfaceVariant)),
              ),
            ]),
          ],
          if (o['verdict'] is Map) ...[const SizedBox(height: 8), VerdictLine((o['verdict'] as Map).cast<String, dynamic>())],
          const SizedBox(height: 10),
          Row(children: [
            Expanded(
              child: FilledButton.icon(
                onPressed: url.startsWith('http') ? () => openLink(context, goUrl(url, q: 'p')) : null,
                icon: const Icon(Icons.open_in_new_rounded, size: 18),
                label: Text('افتح في ${o['store_name']}', maxLines: 1, overflow: TextOverflow.ellipsis),
              ),
            ),
            const SizedBox(width: 8),
            FollowButton(offer: o),
          ]),
          TextButton.icon(
            onPressed: () => setState(() => _chart = !_chart),
            icon: Icon(_chart ? Icons.expand_less_rounded : Icons.show_chart_rounded, size: 18),
            label: Text(_chart ? 'اخفي تاريخ السعر' : 'تاريخ السعر'),
          ),
          AnimatedSize(
            duration: const Duration(milliseconds: 200),
            curve: Curves.easeOut,
            child: _chart ? PriceChart(points: hist, now: price) : const SizedBox(width: double.infinity),
          ),
        ]),
      ),
    );
  }
}

/// A buying guide: the advice, then the checked products in its band.
class GuideScreen extends StatefulWidget {
  const GuideScreen(this.slug, this.title, {super.key});
  final String slug, title;

  @override
  State<GuideScreen> createState() => _GuideScreenState();
}

class _GuideScreenState extends State<GuideScreen> {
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
      final d = await Api.instance.guide(widget.slug);
      if (mounted) setState(() => _d = d);
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.friendly);
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(title: const Text('دليل الشراء'), actions: const [ThemeButton()]),
      body: d == null
          ? LoadState(error: _error, onRetry: _load)
          : ListView(padding: const EdgeInsets.fromLTRB(16, 12, 16, 24), children: [
              const SponsoredBox('guides', padding: EdgeInsets.only(bottom: 10)),
              Text(d['title']?.toString() ?? widget.title,
                  style: Theme.of(context).textTheme.titleLarge?.copyWith(fontWeight: FontWeight.w800, height: 1.35)),
              const SizedBox(height: 8),
              Text(d['intro']?.toString() ?? '', style: TextStyle(height: 1.6, color: cs.onSurfaceVariant)),
              const SizedBox(height: 14),
              for (final p in _maps(d['points']))
                Padding(
                  padding: const EdgeInsets.only(bottom: 10),
                  child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    Padding(
                      padding: const EdgeInsets.only(top: 2),
                      child: Icon(Icons.check_circle_rounded, size: 18, color: Brand.of(context).ok),
                    ),
                    const SizedBox(width: 10),
                    Expanded(
                      child: Text.rich(TextSpan(children: [
                        TextSpan(text: '${p['title']}: ', style: const TextStyle(fontWeight: FontWeight.w700)),
                        TextSpan(text: p['text']?.toString() ?? ''),
                      ]), style: const TextStyle(height: 1.6)),
                    ),
                  ]),
                ),
              const SizedBox(height: 8),
              Text('أسعار اتأكدنا منها النهارده', style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w800)),
              const SizedBox(height: 8),
              if (_maps(d['items']).isEmpty)
                Text('مفيش منتجات كفاية في الفئة دي دلوقتي.', style: TextStyle(color: cs.onSurfaceVariant)),
              for (final i in _maps(d['items'])) ...[ProductRow(i), const SizedBox(height: 8)],
              const SponsoredBox('guides', spot: 'bottom', padding: EdgeInsets.only(top: 12)),
            ]),
    );
  }
}
